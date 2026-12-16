"""Independent verification of ticket #5「期初：建立出貨盤起始內容」 (spec #1, story 23 and related ones).

Maps to docs/test-plans/ticket-05.md. Service-level tests run on in-memory SQLite via the shared
`repos` fixture; HTTP tests go through TestClient (the smoke seam). Race tests use a migrated
SQLite *file* with one session per thread, so requests really overlap.
"""

import ast
import inspect
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import get_session, make_engine
from app.main import create_app
from app.models import User
from app.repositories import Repositories
from app.repositories.movements import MovementRepo
from app.services import documents, inventory
from app.services.accounts import create_user as create_account
from app.services.catalog import EcRow, bind_gtin, import_items, resolve_scan
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    GtinConflict,
    InvalidInput,
    NotFound,
    ReasonRequired,
)

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"

GTIN = "04719886972191"
GTIN2 = "09876543210982"
CJK = re.compile(r"[一-鿿]")
COMPANIES = ("冠亞暫存倉", "天誠寄存倉")
XSS = '"><img src=x onerror=alert(1)><script>alert(2)</script>'  # for lots, reasons and names
XSS_TRAY = '"><img src=x onerror=alert(1)>'  # at most 50 characters: usable as a tray number
XSS_NO_PARENS = '"><img src=x onerror=alert 1><script>alert 2</script>'  # a "(" would end a bracketed lot


def label(lot, gtin=GTIN, exp=None):
    return f"(01){gtin}(10){lot}" + (f"(17){exp}" if exp else "")


def tray(repos, warehouse, tray_no):
    return {
        (b.item_code, b.lot): b.qty
        for b in inventory.tray_content(repos, warehouse, tray_no)
    }


def loose(repos, warehouse):
    return {
        (b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse, None)
    }


def whole(repos, warehouse):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse)}


def ledger(session):
    """Every movement row as plain tuples, in id order (raw read: this is the audit view)."""
    return [
        tuple(r)
        for r in session.execute(
            text(
                "select id, document_id, item_code, lot, mfg_date, exp_date, qty, from_wh, from_tray,"
                " to_wh, to_tray, reverses_id, created_by from movements order by id"
            )
        )
    ]


@pytest.fixture
def master(repos, user):
    """Two master items, A1 bound to GTIN and A2 bound to GTIN2."""
    import_items(
        repos, [EcRow("A1", "脊椎螺釘", "6.0x50", {}), EcRow("A2", "骨板", "", {})]
    )
    bind_gtin(repos, GTIN, "A1", user)
    bind_gtin(repos, GTIN2, "A2", user)


def new_baseline(repos, user, company="冠亞暫存倉", tray_no="S1"):
    return documents.create_baseline(repos, company, tray_no, user)


def fill(repos, user, scan, company, tray_no, lots, gtin=GTIN, submit=True):
    """A baseline for `tray_no` with one scanned piece per entry of `lots`."""
    doc = new_baseline(repos, user, company, tray_no)
    for lot in lots:
        documents.add_line(repos, doc, scan(lot, gtin=gtin))
    if submit:
        documents.submit_simple(repos, doc, user)
    return doc


def new_inbound(repos, user, supplier="冠亞倉", company=None):
    return documents.create_inbound(repos, supplier, company, user)


def text_rows(page):
    rows = re.findall(r"<tr>(.*?)</tr>", page, re.S)
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r)).strip() for r in rows]


def is_inert(page: str) -> bool:
    return "<img src=x" not in page and "<script>alert" not in page


# =============================================================== numbering BASE-0001


def test_base_numbers_start_at_0001_and_are_independent_of_in_numbers(repos, user):
    numbers = [
        new_inbound(repos, user).number,
        new_baseline(repos, user, tray_no="A").number,
        new_inbound(repos, user).number,
        new_baseline(repos, user, tray_no="B").number,
        new_baseline(repos, user, tray_no="C").number,
        new_inbound(repos, user).number,
    ]
    assert numbers == [
        "IN-0001",
        "BASE-0001",
        "IN-0002",
        "BASE-0002",
        "BASE-0003",
        "IN-0003",
    ]


def test_the_first_baseline_is_base_0001_even_after_many_inbounds(repos, user):
    for _ in range(5):
        new_inbound(repos, user)
    assert new_baseline(repos, user).number == "BASE-0001"


def test_base_numbers_are_four_digits_unique_and_continue_after_submit(
    repos, user, master, scan
):
    numbers = []
    for i in range(12):
        doc = new_baseline(repos, user, COMPANIES[i % 2], f"T{i}")
        documents.add_line(repos, doc, scan("L1"))
        if i % 3 == 0:
            documents.submit_simple(repos, doc, user)
        numbers.append(doc.number)
    assert numbers == [f"BASE-{i:04d}" for i in range(1, 13)]
    assert [d.number for d in documents.list_documents(repos, "baseline")] == numbers[
        ::-1
    ]  # newest first


def test_failed_baseline_creations_burn_no_number(repos, user):
    for bad in ("", "  ", "a\x00b", "S" * 51):
        with pytest.raises(InvalidInput):
            documents.create_baseline(repos, "冠亞暫存倉", bad, user)
    for bad_wh in ("冠亞倉", "林口長庚", "期初", "已使用", "不存在", ""):
        with pytest.raises(InvalidInput):
            documents.create_baseline(repos, bad_wh, "S1", user)
    assert documents.list_documents(repos, "baseline") == []
    assert new_baseline(repos, user).number == "BASE-0001"


def test_a_baseline_records_who_made_it_and_where_it_goes(repos, user):
    doc = new_baseline(repos, user, "天誠寄存倉", " T-7 ")
    assert (
        doc.kind,
        doc.from_wh,
        doc.to_wh,
        doc.tray_no,
        doc.status,
        doc.created_by,
    ) == (
        "baseline",
        "期初",
        "天誠寄存倉",
        "T-7",
        "draft",
        user.id,
    )
    assert doc.submitted_at is None


# =============================================================== movements from 期初 into (company, tray)


def test_submit_moves_every_line_from_opening_into_the_company_warehouse_tray(
    repos, user, master, scan, session
):
    doc = new_baseline(repos, user, "天誠寄存倉", "T9")
    documents.add_line(repos, doc, scan("L1", exp="271231"))
    documents.add_line(repos, doc, scan("L1", exp="271231"))
    line = documents.add_line(repos, doc, scan("L2", gtin=GTIN2))
    documents.set_qty(repos, line, 4)
    assert ledger(session) == []  # drafts write nothing
    documents.submit_simple(repos, doc, user)
    rows = ledger(session)
    assert len(rows) == 3
    for row in rows:
        (
            _id,
            doc_id,
            _item,
            _lot,
            _mfg,
            _exp,
            _qty,
            from_wh,
            from_tray,
            to_wh,
            to_tray,
            reverses,
            by,
        ) = row
        assert (doc_id, from_wh, from_tray, to_wh, to_tray, reverses, by) == (
            doc.id,
            "期初",
            None,
            "天誠寄存倉",
            "T9",
            None,
            user.id,
        )
    assert sorted((r[2], r[3], r[5], r[6]) for r in rows) == [
        ("A1", "L1", "2027-12-31", 1),
        ("A1", "L1", "2027-12-31", 1),
        ("A2", "L2", None, 4),
    ]
    assert tray(repos, "天誠寄存倉", "T9") == {("A1", "L1"): 2, ("A2", "L2"): 4}
    assert whole(repos, "冠亞暫存倉") == {}  # the other company warehouse got nothing


def test_the_movement_keeps_dates_and_lot_less_pieces(repos, user, master, session):
    doc = new_baseline(repos, user)
    documents.add_line(
        repos, doc, resolve_scan(repos, f"(01){GTIN}(11)260204(10)25M145")
    )
    documents.add_line(repos, doc, resolve_scan(repos, f"(01){GTIN}"))
    documents.submit_simple(repos, doc, user)
    got = {
        (b.lot, b.mfg_date, b.exp_date): b.qty
        for b in inventory.tray_content(repos, "冠亞暫存倉", "S1")
    }
    from datetime import date

    assert got == {("25M145", date(2026, 2, 4), None): 1, (None, None, None): 1}
    assert {(r[3], r[4]) for r in ledger(session)} == {
        ("25M145", "2026-02-04"),
        (None, None),
    }


def test_nothing_is_in_the_tray_before_submit_and_after_a_refused_submit(
    repos, user, master, scan, session
):
    empty = new_baseline(repos, user, tray_no="E")
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, empty, user)
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    assert tray(repos, "冠亞暫存倉", "S1") == {} and inventory.trays(repos) == []
    assert ledger(session) == [] and empty.status == "draft"


def test_the_opening_location_is_the_source_and_may_go_negative(
    repos, user, master, scan
):
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1", "L1"])
    assert whole(repos, "期初") == {("A1", "L1"): -2}


def test_later_baselines_never_touch_earlier_movements(
    repos, user, master, scan, session
):
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    snapshot = ledger(session)
    other = new_baseline(repos, user, tray_no="S2")
    line = documents.add_line(repos, other, scan("L2"))
    documents.set_qty(repos, line, 3)
    documents.delete_line(repos, documents.add_line(repos, other, scan("L9")))
    with pytest.raises(AlreadySubmitted):
        documents.set_qty(repos, documents.get_line(repos, snapshot_doc(repos), 1), 9)
    documents.submit_simple(repos, other, user)
    after = ledger(session)
    assert after[: len(snapshot)] == snapshot and len(after) == len(snapshot) + 1


def snapshot_doc(repos):
    return documents.list_documents(repos, "baseline")[-1]  # the first baseline


def test_an_inbound_still_lands_in_loose_stock_and_never_in_a_tray(
    repos, user, master, scan, session
):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    (row,) = ledger(session)
    assert row[7:11] == ("冠亞倉", None, "冠亞暫存倉", None)
    assert doc.tray_no is None and inventory.trays(repos) == []
    assert loose(repos, "冠亞暫存倉") == {("A1", "L1"): 1}


# =============================================================== tray content


def test_tray_content_lists_item_lot_and_quantity_with_names_and_dates(
    repos, user, master, scan
):
    doc = new_baseline(repos, user)
    for lot, gtin in (("L2", GTIN), ("L1", GTIN), ("L1", GTIN), ("L1", GTIN2)):
        documents.add_line(repos, doc, scan(lot, exp="301231", gtin=gtin))
    documents.submit_simple(repos, doc, user)
    rows = inventory.tray_content(repos, "冠亞暫存倉", "S1")
    assert [
        (r.item_code, r.item_name, r.lot, str(r.exp_date), r.qty) for r in rows
    ] == [
        ("A1", "脊椎螺釘", "L1", "2030-12-31", 2),
        ("A1", "脊椎螺釘", "L2", "2030-12-31", 1),
        ("A2", "骨板", "L1", "2030-12-31", 1),
    ]


def test_tray_content_excludes_loose_stock_other_trays_and_other_warehouses(
    repos, user, master, scan
):
    inbound = new_inbound(repos, user)
    for _ in range(3):
        documents.add_line(
            repos, inbound, scan("L1")
        )  # loose: the same item and lot as in the tray
    documents.add_line(repos, inbound, scan("LOOSE"))
    documents.submit_simple(repos, inbound, user)
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1", "L1"])
    fill(repos, user, scan, "冠亞暫存倉", "S2", ["L1", "L7"])
    fill(repos, user, scan, "天誠寄存倉", "S1", ["L1", "L8"])
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 2}
    assert tray(repos, "冠亞暫存倉", "S2") == {("A1", "L1"): 1, ("A1", "L7"): 1}
    assert tray(repos, "天誠寄存倉", "S1") == {("A1", "L1"): 1, ("A1", "L8"): 1}
    assert loose(repos, "冠亞暫存倉") == {
        ("A1", "L1"): 3,
        ("A1", "LOOSE"): 1,
    }  # loose stock is untouched
    assert loose(repos, "天誠寄存倉") == {}
    # the whole warehouse (what the warehouse page shows) is loose stock plus every tray in it
    assert whole(repos, "冠亞暫存倉") == {
        ("A1", "L1"): 3 + 2 + 1,
        ("A1", "L7"): 1,
        ("A1", "LOOSE"): 1,
    }


def test_a_tray_that_was_never_filled_is_empty_not_an_error(repos, user, master, scan):
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    assert inventory.tray_content(repos, "冠亞暫存倉", "從沒用過") == []
    assert inventory.tray_content(repos, "天誠寄存倉", "S1") == []


def test_the_same_item_and_lot_with_different_dates_are_separate_rows(
    repos, user, master, scan
):
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, scan("L1", exp="271231"))
    documents.add_line(repos, doc, scan("L1", exp="281231"))
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert len(inventory.tray_content(repos, "冠亞暫存倉", "S1")) == 3


def test_a_lot_less_piece_is_kept_apart_from_numbered_lots_in_a_tray(
    repos, user, master
):
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, resolve_scan(repos, f"(01){GTIN}"))
    documents.add_line(repos, doc, resolve_scan(repos, label("L1")))
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", None): 1, ("A1", "L1"): 1}


def test_unlisted_items_scanned_into_a_baseline_show_up_as_unregistered_in_the_tray(
    repos, user
):
    doc = new_baseline(repos, user)
    with pytest.raises(ReasonRequired):
        documents.add_line(repos, doc, resolve_scan(repos, label("L1")))
    documents.add_line(repos, doc, resolve_scan(repos, label("L1")), reason="新品")
    documents.submit_simple(repos, doc, user)
    (row,) = inventory.tray_content(repos, "冠亞暫存倉", "S1")
    assert (row.item_code, row.item_name, row.qty) == (f"UNREG-{GTIN}", "未建檔品項", 1)


def test_tray_content_follows_later_movements_and_negative_balances_are_reported(
    repos, user, master, scan
):
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1", "L1", "L1"])
    doc = documents.create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    inventory.post(
        repos,
        document=doc,
        specs=[
            inventory.MoveSpec(
                "A1", "L1", None, None, 5, ("冠亞暫存倉", "S1"), ("林口長庚", "S1")
            )
        ],
        user=user,
    )
    assert tray(repos, "冠亞暫存倉", "S1") == {
        ("A1", "L1"): -2
    }  # nothing blocks, the difference is shown
    assert [(t.warehouse, t.tray_no, t.qty) for t in inventory.trays(repos)] == [
        ("冠亞暫存倉", "S1", -2),
        ("林口長庚", "S1", 5),
    ]


def test_the_tray_content_function_only_serves_company_warehouses_and_sane_tray_numbers(
    repos,
):
    for bad_wh in (
        "冠亞倉",
        "天誠倉",
        "已使用",
        "期初",
        "不存在",
        "",
        "冠\x00亞",
    ):
        with pytest.raises(NotFound):
            inventory.tray_content(repos, bad_wh, "S1")
    for bad_tray in ("", " ", "\t", "a\x00b", "a\nb", "S" * 51):
        with pytest.raises(NotFound):
            inventory.tray_content(repos, "冠亞暫存倉", bad_tray)


# =============================================================== the tray is a tag, not a location


def test_a_tray_is_a_tag_on_a_movement_not_a_warehouse(
    repos, user, master, scan, session
):
    before = [w.code for w in repos.warehouses.list()]
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    fill(repos, user, scan, "天誠寄存倉", "S2", ["L1"])
    assert [w.code for w in repos.warehouses.list()] == before and len(before) == 9
    for row in ledger(session):
        assert row[7] in before and row[9] in before
    assert [w.code for w in inventory.warehouses(repos, "company")] == sorted(COMPANIES)
    for name in ("S1", "S2"):  # a tray number is not a warehouse name
        with pytest.raises(NotFound):
            inventory.company_warehouse_content(repos, name)


def test_trays_with_no_stock_in_them_do_not_exist_as_far_as_the_listing_goes(
    repos, user, master, scan
):
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    doc = documents.create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    inventory.post(
        repos,
        document=doc,
        specs=[
            inventory.MoveSpec(
                "A1", "L1", None, None, 1, ("冠亞暫存倉", "S1"), ("冠亞暫存倉", None)
            )
        ],
        user=user,
    )
    assert (
        inventory.trays(repos) == []
    )  # moved out into loose stock: the tray is empty again
    assert loose(repos, "冠亞暫存倉") == {("A1", "L1"): 1}


# =============================================================== same tray number twice


def test_the_same_tray_number_in_two_warehouses_is_two_separate_trays(
    repos, user, master, scan
):
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    fill(repos, user, scan, "天誠寄存倉", "S1", ["L2", "L2"])
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1}
    assert tray(repos, "天誠寄存倉", "S1") == {("A1", "L2"): 2}
    assert [
        (t.warehouse, t.tray_no, t.qty, t.lots) for t in inventory.trays(repos, "S1")
    ] == [
        ("冠亞暫存倉", "S1", 1, 1),
        ("天誠寄存倉", "S1", 2, 1),
    ]


def test_a_second_baseline_for_the_same_tray_adds_to_it(
    repos, user, master, scan, session
):
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1", "L1"])
    first = ledger(session)
    again = fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1", "L2"])
    assert again.number == "BASE-0002"
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 3, ("A1", "L2"): 1}
    assert ledger(session)[: len(first)] == first
    assert [
        (t.warehouse, t.tray_no, t.qty, t.lots) for t in inventory.trays(repos)
    ] == [("冠亞暫存倉", "S1", 4, 2)]


def test_two_open_baselines_for_one_tray_are_independent_until_submitted(
    repos, user, master, scan
):
    a = fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"], submit=False)
    b = fill(repos, user, scan, "冠亞暫存倉", "S1", ["L2"], submit=False)
    documents.submit_simple(repos, b, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L2"): 1}
    documents.submit_simple(repos, a, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1, ("A1", "L2"): 1}


# =============================================================== tray number validation (service)

BAD_TRAY_NUMBERS = [
    None,
    "",
    " ",
    "\t",
    "\n",
    "\r\n",
    " \t\n ",
    "\u00a0",  # no-break space
    "　　",  # full-width spaces
    "\x00",
    "a\x00b",
    "a\tb",
    "a\nb",
    "a\rb",
    "a\x0bb",
    "a\x1bb",
    "a\x1fb",
    "a\x7fb",
    "a\x85b",
    "a\x9fb",
    "S" * 51,
    "冠" * 51,
    "S" * 5000,
]


@pytest.mark.parametrize("bad", BAD_TRAY_NUMBERS)
def test_bad_tray_numbers_are_refused_and_create_nothing(repos, user, bad):
    with pytest.raises(InvalidInput) as info:
        documents.create_baseline(repos, "冠亞暫存倉", bad, user)
    assert CJK.search(str(info.value))
    assert documents.list_documents(repos, "baseline") == []
    assert new_baseline(repos, user).number == "BASE-0001"


@pytest.mark.parametrize(
    "given, kept",
    [
        ("S1", "S1"),
        ("  S1  ", "S1"),
        ("\u00a0S1　", "S1"),
        ("S" * 50, "S" * 50),
        ("S" * 50 + "   ", "S" * 50),
        ("冠" * 50, "冠" * 50),
        ("A B", "A B"),
        ("A-01", "A-01"),
        ("a/b", "a/b"),
        ("../x", "../x"),
        ("100%", "100%"),
        ("a?b#c&d=e", "a?b#c&d=e"),
        ("<b>", "<b>"),
        ("１２３", "123"),  # NFKC: full-width digits are the same tray as ASCII (coordinator decision)
    ],
)
def test_tray_numbers_are_trimmed_and_otherwise_kept_verbatim(
    repos, user, master, scan, given, kept
):
    doc = new_baseline(repos, user, tray_no=given)
    assert doc.tray_no == kept
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", kept) == {("A1", "L1"): 1}
    assert tray(repos, "冠亞暫存倉", f"  {kept}  ") == {
        ("A1", "L1"): 1
    }  # lookups trim the same way
    assert [t.tray_no for t in inventory.trays(repos, kept)] == [kept]


def test_tray_numbers_that_differ_only_in_inner_spacing_are_different_trays(
    repos, user, master, scan
):
    fill(repos, user, scan, "冠亞暫存倉", "A B", ["L1"])
    fill(repos, user, scan, "冠亞暫存倉", "A  B", ["L2"])
    assert tray(repos, "冠亞暫存倉", "A B") == {("A1", "L1"): 1}
    assert tray(repos, "冠亞暫存倉", "A  B") == {("A1", "L2"): 1}


def test_clean_tray_no_is_a_pure_helper_that_never_touches_the_database():
    assert inventory.clean_tray_no(" S1 ") == "S1"
    for bad in BAD_TRAY_NUMBERS:
        with pytest.raises(InvalidInput):
            inventory.clean_tray_no(bad)


# =============================================================== baseline documents: scan, bind, qty, delete, lock


def test_a_baseline_uses_the_same_scan_rules_as_inbound_one_scan_is_one_piece(
    repos, user, master
):
    doc = new_baseline(repos, user)
    for raw in (
        f"(01){GTIN}(10)L1(30)12",
        "]C1" + f"01{GTIN}10L1\r\n",
        f"(01) {GTIN} (10) L1",
    ):
        documents.add_line(repos, doc, resolve_scan(repos, raw))
    assert [ln.qty for ln in doc.lines] == [
        1,
        1,
        1,
    ]  # a re-scan is another piece, never a "confirm"
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 3}


def test_bind_on_a_baseline_binds_once_and_adds_the_line(repos, user):
    import_items(repos, [EcRow("A1", "脊椎螺釘", "", {}), EcRow("A2", "骨板", "", {})])
    doc = new_baseline(repos, user)
    assert resolve_scan(repos, label("L1")).item is None
    documents.bind_and_add_line(repos, doc, label("L1"), "A1", user)
    assert resolve_scan(repos, label("L2")).item.code == "A1"  # recognised from now on
    documents.add_line(repos, doc, resolve_scan(repos, label("L2")))
    with pytest.raises(GtinConflict):
        documents.bind_and_add_line(
            repos, doc, label("L3"), "A2", user
        )  # this GTIN is A1's
    with pytest.raises(GtinConflict):
        documents.bind_and_add_line(
            repos, doc, label("L3", gtin=GTIN2), "A1", user
        )  # A1 has a GTIN
    assert repos.gtins.get(GTIN2) is None and len(doc.lines) == 2
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1, ("A1", "L2"): 1}


@pytest.mark.parametrize("reason", [None, "", "   ", "\t", "　"])
def test_unlisted_items_need_a_real_reason_on_a_baseline(repos, user, reason):
    doc = new_baseline(repos, user)
    with pytest.raises(ReasonRequired):
        documents.add_line(repos, doc, resolve_scan(repos, label("L1")), reason=reason)
    assert doc.lines == [] and repos.items.get(f"UNREG-{GTIN}") is None


@pytest.mark.parametrize("qty", [1, 2, 99, 1_000_000])
def test_quantity_edit_accepts_positive_whole_numbers_on_a_baseline(
    repos, user, master, scan, qty
):
    doc = new_baseline(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.set_qty(repos, line, qty)
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): qty}


@pytest.mark.parametrize(
    "qty", [0, -1, -100, 1_000_001, 1.5, "3", None, True, False, float("nan")]
)
def test_quantity_edit_refuses_everything_else_and_keeps_the_old_value(
    repos, user, master, scan, qty
):
    doc = new_baseline(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.set_qty(repos, line, 5)
    with pytest.raises(InvalidInput):
        documents.set_qty(repos, line, qty)
    assert line.qty == 5


def test_delete_line_removes_only_that_line_and_the_last_delete_blocks_submit(
    repos, user, master, scan
):
    doc = new_baseline(repos, user)
    keep = documents.add_line(repos, doc, scan("L1"))
    drop = documents.add_line(repos, doc, scan("L2"))
    documents.delete_line(repos, drop)
    assert [ln.id for ln in doc.lines] == [keep.id]
    documents.delete_line(repos, keep)
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, doc, user)
    documents.add_line(repos, doc, scan("L3"))
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L3"): 1}


def test_lines_belong_to_their_own_baseline(repos, user, master, scan):
    a = new_baseline(repos, user, tray_no="A")
    b = new_baseline(repos, user, tray_no="B")
    line = documents.add_line(repos, a, scan("L1"))
    with pytest.raises(NotFound):
        documents.get_line(repos, b, line.id)
    with pytest.raises(NotFound):
        documents.get_line(repos, a, 987654)


def test_a_submitted_baseline_is_locked_for_every_change(
    repos, user, master, scan, session
):
    doc = new_baseline(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    before = ledger(session)
    with pytest.raises(AlreadySubmitted):
        documents.add_line(repos, doc, scan("L2"))
    with pytest.raises(AlreadySubmitted):
        documents.add_line(
            repos,
            doc,
            resolve_scan(repos, label("L9", gtin="00000000000017")),
            reason="新品",
        )
    assert (
        repos.items.get("UNREG-00000000000017") is None
    )  # a refused add creates no placeholder
    with pytest.raises(AlreadySubmitted):
        documents.set_qty(repos, line, 9)
    with pytest.raises(AlreadySubmitted):
        documents.delete_line(repos, line)
    with pytest.raises(AlreadySubmitted):
        documents.bind_and_add_line(
            repos, doc, label("L2", gtin="00000000000024"), "A2", user
        )
    assert repos.gtins.get("00000000000024") is None  # nor a binding
    for _ in range(5):
        with pytest.raises(AlreadySubmitted):
            documents.submit_simple(repos, doc, user)
    assert ledger(session) == before
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1} and len(doc.lines) == 1


def test_submitting_twice_through_two_stale_copies_moves_the_tray_once(tmp_path):
    f = make_filedb(tmp_path)
    with f.maker() as s:
        repos = Repositories(s)
        doc = documents.create_baseline(
            repos, "冠亞暫存倉", "S1", s.get(User, f.user_id)
        )
        documents.add_line(repos, doc, resolve_scan(repos, label("L1")))
        doc_id = doc.id
    with f.maker() as one, f.maker() as two:
        copy_one = documents.get_document(Repositories(one), doc_id, "baseline")
        copy_two = documents.get_document(Repositories(two), doc_id, "baseline")
        assert copy_one.status == copy_two.status == "draft"
        documents.submit_simple(Repositories(one), copy_one, one.get(User, f.user_id))
        with pytest.raises(AlreadySubmitted):
            documents.submit_simple(
                Repositories(two), copy_two, two.get(User, f.user_id)
            )
    with f.maker() as s:
        assert tray(Repositories(s), "冠亞暫存倉", "S1") == {("A1", "L1"): 1}
    f.engine.dispose()


def test_baseline_documents_are_not_reachable_as_other_kinds(repos, user):
    doc = new_baseline(repos, user)
    for kind in ("inbound", "loan", "return", "exchange_out"):
        with pytest.raises(NotFound):
            documents.get_document(repos, doc.id, kind)
    assert documents.list_documents(repos, "inbound") == []


# =============================================================== layering and append-only


def test_the_movement_repository_stays_append_only_and_trays_is_a_read_only_query(
    repos, user, master, scan, session
):
    public = {
        n
        for n, _ in inspect.getmembers(MovementRepo, inspect.isfunction)
        if not n.startswith("_")
    }
    assert public == {
        "add_many", "by_document", "get", "sums", "trays",
        "warehouse_item_totals",  # read-only query added by ticket #11
        "by_lot", "reversals_of", "add_reversal",  # lot trace queries and the append of a reversal, ticket #12
    }  # by_document: read-only query added by ticket #8
    assert not [
        n
        for n in public
        if re.search(r"update|delete|remove|edit|modify|set|merge|clear", n)
    ]
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    before = ledger(session)
    for _ in range(3):
        inventory.trays(repos)
        inventory.trays(repos, "S1")
        inventory.tray_content(repos, "冠亞暫存倉", "S1")
    assert ledger(session) == before
    source = (APP / "repositories" / "movements.py").read_text()
    assert not re.search(r"\b(update|delete|insert)\(", source.replace("def ", " "))


def test_new_service_operations_take_repos_first_and_stay_database_free():
    for module, names in (
        (inventory, ["trays", "tray_content"]),
        (documents, ["create_baseline"]),
    ):
        for name in names:
            first = next(
                iter(inspect.signature(getattr(module, name)).parameters.values())
            )
            assert first.name == "repos", f"{module.__name__}.{name}"
    for name in ("documents", "inventory"):
        tree = ast.parse((APP / "services" / f"{name}.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = getattr(node, "module", None) or ""
                assert not mod.startswith("sqlalchemy") and not mod.startswith(
                    "app.repositories."
                ), mod


@pytest.mark.parametrize("name", ["baseline_routes", "tray_routes", "document_flow"])
def test_the_new_pages_only_call_services(name):
    tree = ast.parse((APP / "web" / f"{name}.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mod = getattr(node, "module", None) or ""
            assert not mod.startswith("app.repositories.") and mod not in {
                "sqlalchemy",
                "app.db.base",
            }, mod
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "repos"
        ):
            pytest.fail(f"{name}:{node.lineno} reaches into repos.{node.attr}")
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "session"
        ):
            pytest.fail(f"{name}:{node.lineno} uses the session directly")


# =============================================================== HTTP fixtures


@pytest.fixture
def web(app, user_with_password):
    """Logged-in client that turns server crashes into 500 responses instead of raising."""
    c = TestClient(
        app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
    )
    r = c.post(
        "/login", data={"username": "alice", "password": "pw"}, follow_redirects=False
    )
    assert r.status_code == 303
    return c


def create(c, to_wh="冠亞暫存倉", tray_no="S1"):
    r = c.post(
        "/baseline", data={"to_wh": to_wh, "tray_no": tray_no}, follow_redirects=False
    )
    assert r.status_code == 303, r.text
    return r.headers["location"]


def scan_post(c, path, raw):
    return c.post(f"{path}/scan", data={"raw": raw}, follow_redirects=False)


def doc_of(repos, path, kind="baseline"):
    repos.session.expire_all()
    return documents.get_document(repos, int(path.rsplit("/", 1)[1]), kind)


def error_text(response):
    m = re.search(r'class="error">(.*?)<', response.text, re.S)
    assert m, response.text[:300]
    return m.group(1)


BASELINE_POSTS = [
    ("/baseline", {"to_wh": "冠亞暫存倉", "tray_no": "S1"}),
    ("/baseline/{id}/scan", {"raw": label("L1")}),
    ("/baseline/{id}/bind", {"raw": label("L1"), "item_code": "A1"}),
    ("/baseline/{id}/unregistered", {"raw": label("L1"), "reason": "r"}),
    ("/baseline/{id}/lines/1/qty", {"qty": "5"}),
    ("/baseline/{id}/lines/1/delete", {}),
    ("/baseline/{id}/submit", {}),
]
BASELINE_GETS = [
    "/baseline",
    "/baseline/{id}",
    "/trays",
    "/trays?q=S1",
    "/warehouses/冠亞暫存倉/trays/S1",
    "/warehouses/林口長庚/trays/S1",
]


# =============================================================== HTTP: auth, CSRF, language


def test_every_baseline_and_tray_page_is_login_protected_and_anonymous_posts_change_nothing(
    web, app, repos, master
):
    path = create(web)
    anon = TestClient(
        app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
    )
    doc_id = path.rsplit("/", 1)[1]
    for url in BASELINE_GETS:
        r = anon.get(url.format(id=doc_id), follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/login"), url
    for url, data in BASELINE_POSTS:
        r = anon.post(url.format(id=doc_id), data=data, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/login"), url
    assert len(documents.list_documents(repos, "baseline")) == 1
    assert doc_of(repos, path).lines == []


def test_a_logged_out_session_loses_access_to_baseline_and_tray_pages(web, repos):
    path = create(web)
    assert web.get(path).status_code == 200 and web.get("/trays").status_code == 200
    web.post("/logout", follow_redirects=False)
    for url in (path, "/baseline", "/trays", "/warehouses/冠亞暫存倉/trays/S1"):
        assert web.get(url, follow_redirects=False).status_code == 303, url
    assert (
        web.post(
            "/baseline",
            data={"to_wh": "冠亞暫存倉", "tray_no": "S2"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert len(documents.list_documents(repos, "baseline")) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver.evil.example"},
        {"Origin": "http://testserver:8000"},
        {"Origin": "https://testserver"},
        {"Origin": "http://evil.example", "Referer": "http://testserver/baseline"},
        {"Referer": "http://evil.example/x"},
    ],
)
def test_every_baseline_post_route_refuses_a_foreign_origin_and_nothing_happens(
    web, repos, master, headers
):
    path = create(web)
    doc_id = path.rsplit("/", 1)[1]
    c = TestClient(
        web.app, raise_server_exceptions=False, cookies=web.cookies
    )  # no default Origin header
    for url, data in BASELINE_POSTS:
        r = c.post(
            url.format(id=doc_id), data=data, headers=headers, follow_redirects=False
        )
        assert r.status_code == 403, (url, headers)
    assert len(documents.list_documents(repos, "baseline")) == 1
    assert doc_of(repos, path).lines == [] and doc_of(repos, path).status == "draft"


def test_a_baseline_post_without_origin_or_referer_is_refused_and_a_same_origin_referer_is_accepted(
    web, repos
):
    c = TestClient(web.app, raise_server_exceptions=False, cookies=web.cookies)
    data = {"to_wh": "冠亞暫存倉", "tray_no": "S1"}
    assert c.post("/baseline", data=data, follow_redirects=False).status_code == 403
    ok = c.post(
        "/baseline",
        data=data,
        headers={"Referer": "http://testserver/baseline"},
        follow_redirects=False,
    )
    assert (
        ok.status_code == 303 and len(documents.list_documents(repos, "baseline")) == 1
    )


def test_pages_are_traditional_chinese_and_the_nav_has_the_baseline_entry(
    web, master, repos, scan
):
    path = create(web)
    scan_post(web, path, label("L1"))
    web.post(f"{path}/submit")
    for url in (
        "/baseline",
        path,
        "/trays",
        "/warehouses/冠亞暫存倉/trays/S1",
        "/trays?q=NOPE",
    ):
        page = web.get(url).text
        assert '<html lang="zh-Hant">' in page and CJK.search(page), url
    nav_html = re.findall(r"<nav>(.*?)</nav>", web.get("/baseline").text, re.S)[0]
    assert 'href="/baseline">期初<' in nav_html
    assert web.get("/baseline").status_code == 200
    page = web.get("/baseline").text
    assert "<h1>期初</h1>" in page and "出貨盤編號" in page and "開立期初單" in page


@pytest.mark.parametrize(
    "form",
    [
        {"to_wh": "冠亞暫存倉", "tray_no": bad}
        for bad in ("", "  ", "a\x00b", "a\tb", "S" * 51)
    ]
    + [
        {"to_wh": wh, "tray_no": "S1"}
        for wh in ("林口長庚", "冠亞倉", "期初", "已使用", "", "不存在", "冠\x00亞")
    ]
    + [{}, {"to_wh": "冠亞暫存倉"}, {"tray_no": "S1"}],
)
def test_bad_baseline_forms_are_a_400_with_a_chinese_error_and_create_nothing(
    web, repos, form
):
    r = web.post("/baseline", data=form, follow_redirects=False)
    assert r.status_code == 400 and CJK.search(error_text(r))
    assert documents.list_documents(repos, "baseline") == []
    assert (
        create(web).endswith("/1")
        and documents.list_documents(repos, "baseline")[0].number == "BASE-0001"
    )


def test_the_baseline_form_offers_only_company_warehouses(web):
    page = web.get("/baseline").text
    options = re.findall(r'<option value="([^"]*)"', page)
    assert options == sorted(COMPANIES)
    assert 'name="tray_no"' in page and 'name="to_wh"' in page and "required" in page


def test_the_refused_form_keeps_what_was_typed_escaped(web):
    r = web.post("/baseline", data={"to_wh": "林口長庚", "tray_no": XSS_TRAY})
    assert r.status_code == 400 and is_inert(r.text)
    assert "&#34;&gt;&lt;img src=x" in r.text  # the value attribute, quote escaped


# =============================================================== HTTP: escaping


def test_the_tray_number_is_escaped_on_every_page_that_shows_it(web, repos, master):
    path = create(web, tray_no=XSS_TRAY)
    scan_post(web, path, label("L1"))
    pages = [web.get("/baseline").text, web.get(path).text]
    web.post(f"{path}/submit")
    pages += [
        web.get(path).text,
        web.get("/trays").text,
        web.get("/trays", params={"q": XSS_TRAY}).text,
    ]
    pages += [
        web.get("/trays", params={"q": "NOPE" + XSS_TRAY}).text,
        web.get("/warehouses/冠亞暫存倉").text,
    ]
    link = re.search(r'href="(/warehouses/[^"]*/trays/[^"]*)"', pages[3]).group(1)
    assert '"' not in link and "<" not in link and ">" not in link
    pages.append(web.get(link).text)
    for page in pages:
        assert is_inert(page)
    assert "&lt;img" in pages[0] and "&lt;img" in pages[-1]
    assert unquote(link).endswith("/trays/" + XSS_TRAY)
    assert "找不到出貨盤" in pages[5] and "&lt;img" in pages[5]


def test_lot_reason_and_item_name_are_escaped_on_the_tray_page(web, repos, user):
    import_items(repos, [EcRow("E1", XSS, XSS, {})])
    bind_gtin(repos, GTIN2, "E1", user)
    path = create(web)
    r = web.post(
        f"{path}/unregistered",
        data={"raw": f"(01){GTIN}(10){XSS_NO_PARENS}", "reason": XSS},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert scan_post(web, path, f"(01){GTIN2}(10){XSS_NO_PARENS}").status_code == 303
    assert is_inert(web.get(path).text) and "&lt;script&gt;" in web.get(path).text
    web.post(f"{path}/submit")
    for url in ("/warehouses/冠亞暫存倉/trays/S1", "/warehouses/冠亞暫存倉", path):
        page = web.get(url).text
        assert is_inert(page) and "&lt;img" in page, url


def test_a_script_in_the_tray_number_form_value_stays_inert_in_a_real_document_page(
    web,
):
    path = create(web, tray_no="<script>alert(1)</script>")
    page = web.get(path).text
    assert (
        "<script>alert(1)" not in page
        and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    )
    assert "<title>BASE-0001" in page


# =============================================================== HTTP: the tray pages


def make_http_tray(web, scan_lots, company="冠亞暫存倉", tray_no="S1", gtin=GTIN):
    path = create(web, company, tray_no)
    for lot in scan_lots:
        assert scan_post(web, path, label(lot, gtin=gtin)).status_code == 303
    assert web.post(f"{path}/submit", follow_redirects=False).status_code == 303
    return path


def test_trays_page_lists_every_tray_where_it_is_with_lot_and_piece_counts(web, master):
    make_http_tray(web, ["L1", "L1", "L2"], tray_no="S2")
    make_http_tray(web, ["L1"], tray_no="S1")
    make_http_tray(web, ["L9"], company="天誠寄存倉", tray_no="T9")
    rows = [
        r for r in text_rows(web.get("/trays").text) if not r.startswith("出貨盤編號")
    ]
    assert rows == ["S1 冠亞暫存倉 1 1", "S2 冠亞暫存倉 2 3", "T9 天誠寄存倉 1 1"]


def test_trays_page_excludes_loose_stock_drafts_and_empty_state_message(web, master):
    page = web.get("/trays").text
    assert "尚無出貨盤" in page and "/baseline" in page
    inbound = web.post(
        "/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False
    ).headers["location"]
    scan_post(web, inbound, label("LOOSE"))
    web.post(f"{inbound}/submit")
    draft = create(web, tray_no="DRAFT")
    scan_post(web, draft, label("L1"))
    page = web.get("/trays").text
    assert "尚無出貨盤" in page and "LOOSE" not in page and "DRAFT" not in page


def test_trays_lookup_by_q_finds_one_tray_everywhere_it_is(web, master):
    make_http_tray(web, ["L1"], tray_no="S1")
    make_http_tray(web, ["L2", "L2"], company="天誠寄存倉", tray_no="S1")
    make_http_tray(web, ["L3"], tray_no="S2")
    rows = [
        r
        for r in text_rows(web.get("/trays", params={"q": "S1"}).text)
        if r.startswith("S")
    ]
    assert rows == ["S1 冠亞暫存倉 1 1", "S1 天誠寄存倉 1 2"]
    assert [
        r
        for r in text_rows(web.get("/trays", params={"q": "  S2  "}).text)
        if r.startswith("S")
    ] == ["S2 冠亞暫存倉 1 1"]
    assert (
        len(
            [
                r
                for r in text_rows(web.get("/trays", params={"q": ""}).text)
                if r.startswith("S")
            ]
        )
        == 3
    )
    assert (
        len(
            [
                r
                for r in text_rows(web.get("/trays", params={"q": "   "}).text)
                if r.startswith("S")
            ]
        )
        == 3
    )
    for q in ("NOPE", "S", "S1 S2", "s1", "S" * 51, "a\x00b"):
        page = web.get("/trays", params={"q": q}).text
        assert "找不到出貨盤" in page and not [
            r for r in text_rows(page) if r.startswith("S1")
        ], q


# Tray numbers holding percent sequences ("50%25", "%2e%2e") or dot segments ("..") cannot be followed
# with TestClient, which decodes the request path twice; the browser E2E covers them on a real server.
@pytest.mark.parametrize(
    "tray_no",
    [
        "S1",
        "A/B",
        "a?b#c",
        "100%",
        "a b",
        "冠亞#1",
        "&amp;",
        "a+b",
        ";x",
        "a\\b",
            "S1/",
        "/S1",
        "a//b",
            "<b>",
    ],
)
def test_every_tray_link_on_the_listing_leads_to_that_trays_content(
    web, master, tray_no
):
    make_http_tray(web, ["LOT-" + str(abs(hash(tray_no)) % 1000)], tray_no=tray_no)
    page = web.get("/trays").text
    (link,) = re.findall(r'href="(/warehouses/[^"]*/trays/[^"]*)"', page)
    page = web.get(link)
    assert (
        page.status_code == 200 and "LOT-" in page.text and "尚無內容" not in page.text
    ), link
    assert web.get("/trays", params={"q": tray_no}).text.count(link) == 1


@pytest.mark.parametrize("tray_no", ["..", ".", "S1/../S2", "./S1", "a/./b", "a/.."])
def test_tray_links_never_contain_dot_segments_a_browser_would_resolve_away(web, master, tray_no):
    """A tray number is accepted as typed, so its link must survive URL resolution in a browser.

    `/warehouses/<wh>/trays/..` is resolved by the browser to `/warehouses/<wh>/` (the warehouse
    page), and `S1/../S2` to the page of tray S2: the tray cannot be opened from any link.
    """
    make_http_tray(web, ["LOT-1"], tray_no=tray_no)
    hrefs = re.findall(r'href="(/warehouses/[^"]*/trays/[^"]*)"', web.get("/trays").text)
    assert len(hrefs) == 1
    segments = hrefs[0].split("?")[0].split("/")
    assert "." not in segments and ".." not in segments, hrefs[0]


def test_the_tray_page_shows_only_that_tray_and_links_back(web, master):
    inbound = web.post(
        "/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False
    ).headers["location"]
    scan_post(web, inbound, label("LOOSE"))
    web.post(f"{inbound}/submit")
    make_http_tray(web, ["L1", "L1"], tray_no="S1")
    make_http_tray(web, ["L2"], tray_no="S2")
    make_http_tray(web, ["L3"], company="天誠寄存倉", tray_no="S1")
    page = web.get("/warehouses/冠亞暫存倉/trays/S1").text
    rows = [r for r in text_rows(page) if r.startswith("A1")]
    assert rows == ["A1 脊椎螺釘 L1 2"]
    assert "LOOSE" not in page and "L2" not in page and "L3" not in page
    assert (
        'href="/trays"' in page
        and "/warehouses/%E5%86%A0%E4%BA%9E%E6%9A%AB%E5%AD%98%E5%80%89" in page
    )
    assert "尚無內容" in web.get("/warehouses/冠亞暫存倉/trays/從沒用過").text


def test_the_warehouse_page_still_lists_loose_stock_unchanged_and_also_holds_the_trays(
    web, repos, master
):
    inbound = web.post(
        "/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False
    ).headers["location"]
    for _ in range(2):
        scan_post(web, inbound, label("LOOSE"))
    web.post(f"{inbound}/submit")
    before = [
        r for r in text_rows(web.get("/warehouses/冠亞暫存倉").text) if "LOOSE" in r
    ]
    make_http_tray(web, ["L1", "LOOSE"], tray_no="S1")
    rows = text_rows(web.get("/warehouses/冠亞暫存倉").text)
    assert before == ["A1 脊椎螺釘 LOOSE 2"]
    assert any(
        r.startswith("A1 脊椎螺釘 L1 ") and r.endswith(" 1") for r in rows
    )  # tray stock is in the warehouse
    assert loose(repos, "冠亞暫存倉") == {
        ("A1", "LOOSE"): 2
    }  # while the loose-stock view has not changed
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1, ("A1", "LOOSE"): 1}


def test_negative_tray_balances_are_shown_red_not_blocked(web, repos, master, user):
    make_http_tray(web, ["L1"])
    doc = documents.create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    inventory.post(
        repos,
        document=doc,
        specs=[
            inventory.MoveSpec(
                "A1", "L1", None, None, 3, ("冠亞暫存倉", "S1"), ("林口長庚", "S1")
            )
        ],
        user=user,
    )
    page = web.get("/warehouses/冠亞暫存倉/trays/S1").text
    assert '<td class="error">-2</td>' in page
    listing = web.get("/trays").text
    assert (
        '<td class="error">-2</td>' in listing and "林口長庚" in listing
    )  # and the tray is shown where it now is


# =============================================================== inbound is unchanged


def test_inbound_pages_and_flow_are_unchanged(web, repos, master, session):
    r = web.post(
        "/inbound",
        data={"from_wh": "天誠倉", "to_wh": "冠亞暫存倉"},
        follow_redirects=False,
    )
    path = r.headers["location"]
    page = web.get(path).text
    assert "IN-0001" in page and "天誠倉 → 冠亞暫存倉" in page and "出貨盤" not in page
    assert "配對倉庫是「天誠寄存倉」" in page  # the override notice
    scan_post(web, path, label("L1"))
    web.post(f"{path}/submit")
    page = web.get(path).text
    assert (
        "已送出" in page
        and "查看 冠亞暫存倉 庫存" in page
        and "出貨盤" not in page.replace("出貨盤編號", "")
    )
    assert web.get("/inbound").text.count("IN-0001") == 1
    assert (
        loose(repos, "冠亞暫存倉") == {("A1", "L1"): 1} and inventory.trays(repos) == []
    )
    (row,) = ledger(session)
    assert row[8] is None and row[10] is None  # no tray tag on an inbound movement
    assert 'href="/inbound">入庫<' in web.get("/").text


def test_inbound_and_baseline_numbers_do_not_disturb_each_other_over_http(web, master):
    seq = []
    for kind in ("in", "base", "in", "base", "base"):
        if kind == "in":
            seq.append(
                web.post(
                    "/inbound",
                    data={"from_wh": "冠亞倉", "to_wh": ""},
                    follow_redirects=False,
                ).headers["location"]
            )
        else:
            seq.append(create(web, tray_no=f"S{len(seq)}"))
    assert seq == [
        "/inbound/1",
        "/baseline/2",
        "/inbound/3",
        "/baseline/4",
        "/baseline/5",
    ]
    assert (
        "BASE-0003" in web.get("/baseline").text
        and "IN-0002" in web.get("/inbound").text
    )
    assert (
        "BASE-" not in web.get("/inbound").text
        and "IN-" not in web.get("/baseline").text
    )


# =============================================================== concurrency (file-backed SQLite)


def make_filedb(tmp_path):
    url = f"sqlite:///{tmp_path}/race.db"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    engine = make_engine(url)
    maker = sessionmaker(engine)
    with maker() as s:
        repos = Repositories(s)
        user = create_account(repos, "alice", "Alice", "pw")
        import_items(
            repos, [EcRow("A1", "脊椎螺釘", "", {}), EcRow("A2", "骨板", "", {})]
        )
        bind_gtin(repos, GTIN, "A1", user)
        bind_gtin(repos, GTIN2, "A2", user)
        user_id = user.id
    application = create_app(Settings(secret_key="test-secret", database_url=url))

    def use_file_session():
        s = maker()
        try:
            yield s
        finally:
            s.close()

    application.dependency_overrides[get_session] = use_file_session

    def client():
        c = TestClient(
            application,
            headers={"Origin": "http://testserver"},
            raise_server_exceptions=False,
        )
        assert (
            c.post(
                "/login",
                data={"username": "alice", "password": "pw"},
                follow_redirects=False,
            ).status_code
            == 303
        )
        return c

    return SimpleNamespace(maker=maker, client=client, user_id=user_id, engine=engine)


@pytest.fixture
def filedb(tmp_path):
    f = make_filedb(tmp_path)
    yield f
    f.engine.dispose()


def run_in_threads(jobs):
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(job) for job in jobs]
        outcomes = []
        for f in futures:
            try:
                outcomes.append(f.result(timeout=90))
            except Exception as e:  # noqa: BLE001 - the exception type is the finding
                outcomes.append(e)
    return outcomes


def test_simultaneous_baseline_creates_for_one_tray_get_unique_numbers(filedb):
    clients = [filedb.client() for _ in range(8)]
    start = threading.Barrier(8, timeout=30)

    def go(c):
        def job():
            start.wait()
            return c.post(
                "/baseline",
                data={"to_wh": "冠亞暫存倉", "tray_no": "S1"},
                follow_redirects=False,
            ).status_code

        return job

    assert run_in_threads([go(c) for c in clients]) == [303] * 8
    with filedb.maker() as s:
        numbers = sorted(
            d.number for d in documents.list_documents(Repositories(s), "baseline")
        )
    assert numbers == [f"BASE-{i:04d}" for i in range(1, 9)]


def test_simultaneous_baseline_and_inbound_creates_keep_their_own_sequences(filedb):
    clients = [filedb.client() for _ in range(10)]
    start = threading.Barrier(10, timeout=30)

    def go(c, i):
        def job():
            start.wait()
            if i % 2:
                return c.post(
                    "/inbound",
                    data={"from_wh": "冠亞倉", "to_wh": ""},
                    follow_redirects=False,
                ).status_code
            return c.post(
                "/baseline",
                data={"to_wh": "天誠寄存倉", "tray_no": f"S{i}"},
                follow_redirects=False,
            ).status_code

        return job

    assert run_in_threads([go(c, i) for i, c in enumerate(clients)]) == [303] * 10
    with filedb.maker() as s:
        repos = Repositories(s)
        base = sorted(d.number for d in documents.list_documents(repos, "baseline"))
        inbound = sorted(d.number for d in documents.list_documents(repos, "inbound"))
    assert base == [f"BASE-{i:04d}" for i in range(1, 6)] and inbound == [
        f"IN-{i:04d}" for i in range(1, 6)
    ]


def test_simultaneous_submits_of_one_baseline_move_the_tray_exactly_once(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        doc = documents.create_baseline(
            repos, "冠亞暫存倉", "S1", s.get(User, filedb.user_id)
        )
        for lot in ("L1", "L2", "L2"):
            documents.add_line(repos, doc, resolve_scan(repos, label(lot)))
        doc_id = doc.id
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(6, timeout=30)

    def go(c):
        def job():
            start.wait()
            return c.post(
                f"/baseline/{doc_id}/submit", follow_redirects=False
            ).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert all(isinstance(c, int) for c in codes) and 500 not in codes, codes
    assert sorted(codes).count(303) == 1 and set(codes) <= {303, 409}, codes
    with filedb.maker() as s:
        assert tray(Repositories(s), "冠亞暫存倉", "S1") == {
            ("A1", "L1"): 1,
            ("A1", "L2"): 2,
        }
        assert len(ledger(s)) == 3


def test_simultaneous_submits_of_two_baselines_for_one_tray_add_up(filedb):
    ids = []
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        for lot in ("L1", "L1"):
            doc = documents.create_baseline(repos, "冠亞暫存倉", "S1", user)
            documents.add_line(repos, doc, resolve_scan(repos, label(lot)))
            ids.append(doc.id)
    clients = [filedb.client() for _ in ids]
    start = threading.Barrier(len(ids), timeout=30)

    def go(c, doc_id):
        def job():
            start.wait()
            return c.post(
                f"/baseline/{doc_id}/submit", follow_redirects=False
            ).status_code

        return job

    assert run_in_threads([go(c, i) for c, i in zip(clients, ids)]) == [303, 303]
    with filedb.maker() as s:
        assert tray(Repositories(s), "冠亞暫存倉", "S1") == {("A1", "L1"): 2}


def test_simultaneous_scans_into_one_baseline_lose_no_line(filedb):
    with filedb.maker() as s:
        doc = documents.create_baseline(
            Repositories(s), "冠亞暫存倉", "S1", s.get(User, filedb.user_id)
        )
        doc_id = doc.id
    clients = [filedb.client() for _ in range(4)]
    start = threading.Barrier(4, timeout=30)

    def go(c, d):
        def job():
            start.wait()
            return [
                c.post(
                    f"/baseline/{doc_id}/scan",
                    data={"raw": label(f"D{d}-{n}")},
                    follow_redirects=False,
                ).status_code
                for n in range(5)
            ]

        return job

    results = run_in_threads([go(c, d) for d, c in enumerate(clients)])
    assert all(isinstance(r, list) and set(r) == {303} for r in results), results
    with filedb.maker() as s:
        assert (
            len(documents.get_document(Repositories(s), doc_id, "baseline").lines) == 20
        )


def test_reading_the_tray_pages_while_baselines_are_being_submitted_never_fails(filedb):
    ids = []
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        for i in range(6):
            doc = documents.create_baseline(repos, COMPANIES[i % 2], f"S{i}", user)
            documents.add_line(repos, doc, resolve_scan(repos, label("L1")))
            ids.append(doc.id)
    clients = [filedb.client() for _ in range(12)]
    start = threading.Barrier(12, timeout=30)

    def writer(c, doc_id):
        def job():
            start.wait()
            return c.post(
                f"/baseline/{doc_id}/submit", follow_redirects=False
            ).status_code

        return job

    def reader(c):
        def job():
            start.wait()
            return [
                c.get(u).status_code
                for u in (
                    "/trays",
                    "/trays?q=S1",
                    "/warehouses/冠亞暫存倉/trays/S0",
                    "/warehouses/冠亞暫存倉",
                )
            ]

        return job

    outcomes = run_in_threads(
        [writer(c, i) for c, i in zip(clients[:6], ids)]
        + [reader(c) for c in clients[6:]]
    )
    assert outcomes[:6] == [303] * 6
    assert all(isinstance(r, list) and set(r) == {200} for r in outcomes[6:]), outcomes
    with filedb.maker() as s:
        assert len(inventory.trays(Repositories(s))) == 6


# =============================================================== re-verification of 5c7399c: normalisation, no tray on inbound, link form

from urllib.parse import parse_qs, quote, urljoin, urlsplit  # noqa: E402

from app.web.templating import tray_url  # noqa: E402

NORMALISED = [
    ("Ｓ１", "S1"),
    ("ＡＢＣ-０１", "ABC-01"),
    ("　Ｓ１　", "S1"),
    ("S\u200b1", "S1"),
    ("\u200b\ufeffS1", "S1"),
    ("S1\u200d", "S1"),
    ("S\u200c\u200d1", "S1"),
    ("ﬁ1", "fi1"),
    ("①", "1"),
    ("ｱｲ", "アイ"),
    ("Ａ　Ｂ", "A B"),
    ("Ａ\u00a0Ｂ", "A B"),
    ("．．", ".."),
    ("．", "."),
    ("％", "%"),
    ("／", "/"),
    ("S１", "S1"),
    ("s１", "s1"),  # case is still significant
    ("冠亞-１", "冠亞-1"),
]


@pytest.mark.parametrize("given, canonical", NORMALISED)
def test_tray_numbers_are_stored_in_one_canonical_form(repos, user, master, scan, given, canonical):
    assert inventory.clean_tray_no(given) == canonical
    assert inventory.clean_tray_no(canonical) == canonical  # idempotent
    doc = new_baseline(repos, user, tray_no=given)
    assert doc.tray_no == canonical
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    for spelling in (given, canonical, f"  {given}  "):
        assert tray(repos, "冠亞暫存倉", spelling) == {("A1", "L1"): 1}
        assert [t.tray_no for t in inventory.trays(repos, spelling)] == [canonical]
    assert [t.tray_no for t in inventory.trays(repos)] == [canonical]


def test_two_spellings_of_one_tray_number_are_one_tray_and_add_up(repos, user, master, scan):
    fill(repos, user, scan, "冠亞暫存倉", "Ｓ１", ["L1"])
    fill(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    fill(repos, user, scan, "冠亞暫存倉", "S\u200b1", ["L1"])
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 3}
    assert [(t.warehouse, t.tray_no, t.qty) for t in inventory.trays(repos)] == [("冠亞暫存倉", "S1", 3)]


def test_cleaning_applies_the_length_limit_after_normalisation():
    assert inventory.clean_tray_no("㌀" * 12) == "アパート" * 12  # 12 characters become 48
    for bad in ("㌀" * 13, "S" * 49 + "㌀", "Ｓ" * 51):  # 52, 53 and 51 characters after NFKC
        with pytest.raises(InvalidInput):
            inventory.clean_tray_no(bad)
    assert len(inventory.clean_tray_no("S" * 50)) == 50 == len(inventory.clean_tray_no("Ｓ" * 50))


@pytest.mark.parametrize(
    "bad",
    ["\u200b", "\u200b\u200c\u200d\ufeff", " \u200b ", "\ufeff", "a\u2028b", "a\u2029b", "\u2028", "\u2029"]
    + ["a\x00\u200bb", "a\u200b\tb"],
)
def test_empty_after_cleaning_or_holding_line_separators_is_refused(repos, user, bad):
    with pytest.raises(InvalidInput):
        documents.create_baseline(repos, "冠亞暫存倉", bad, user)
    assert documents.list_documents(repos, "baseline") == []
    assert new_baseline(repos, user).number == "BASE-0001"


def test_line_separators_at_the_edges_are_trimmed_like_other_whitespace():
    assert inventory.clean_tray_no("S1\u2028") == inventory.clean_tray_no("\u2029S1") == inventory.clean_tray_no("S1\u2029") == "S1"
    with pytest.raises(InvalidInput):
        inventory.clean_tray_no("x\u0085y")


def test_other_invisible_characters_are_not_stripped_observation():
    """Soft hyphen, word joiner and bidi marks are kept (observation, see the test plan)."""
    for text_ in ("S\u00ad1", "S\u20601", "S\u200e1", "S1\u202e"):
        assert inventory.clean_tray_no(text_) == text_


def test_http_lookups_and_pages_use_the_canonical_form(web, repos, master):
    make_http_tray(web, ["L1"], tray_no="Ｓ１")
    page = web.get("/trays", params={"q": "S1"}).text
    assert "S1 冠亞暫存倉 1 1" in " ".join(text_rows(page))
    for q in ("Ｓ１", "  Ｓ１ ", "S\u200b1"):
        assert "S1 冠亞暫存倉 1 1" in " ".join(text_rows(web.get("/trays", params={"q": q}).text)), q
    assert "<h1>出貨盤 S1</h1>" in web.get("/warehouses/冠亞暫存倉/trays/%EF%BC%B3%EF%BC%91").text
    assert "<h1>出貨盤 S1</h1>" in web.get("/warehouses/冠亞暫存倉/trays/S1").text
    r = web.post("/baseline", data={"to_wh": "冠亞暫存倉", "tray_no": "a\u2028b"})
    assert r.status_code == 400 and CJK.search(error_text(r))
    assert [d.tray_no for d in documents.list_documents(repos, "baseline")] == ["S1"]
    assert "<td>S1</td>" in web.get("/baseline").text


@pytest.mark.parametrize("kind, from_wh, to_wh", [("inbound", "冠亞倉", "冠亞暫存倉"), ("exchange_out", "冠亞暫存倉", "冠亞倉")])
@pytest.mark.parametrize("tray_no", ["S1", " S1 ", "", "  ", "Ｓ１"])
def test_tray_numbers_are_refused_on_inbound_and_exchange_documents(repos, user, kind, from_wh, to_wh, tray_no):
    with pytest.raises(InvalidInput) as info:
        documents.create_document(repos, kind, from_wh, to_wh, user, tray_no=tray_no)
    assert CJK.search(str(info.value))
    assert documents.list_documents(repos, kind) == []
    ok = documents.create_document(repos, kind, from_wh, to_wh, user)  # no number burned by the refusal
    assert ok.tray_no is None and ok.number.endswith("-0001")


def test_inbound_documents_never_carry_a_tray_through_the_public_services(repos, user, master, scan, session):
    doc = new_inbound(repos, user)
    assert doc.tray_no is None
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert inventory.trays(repos) == [] and ledger(session)[0][8] is None and ledger(session)[0][10] is None
    assert doc.number == "IN-0001" and new_baseline(repos, user).number == "BASE-0001"


def test_baseline_still_needs_a_tray_number_and_other_kinds_keep_their_rules(repos, user):
    with pytest.raises(InvalidInput):
        documents.create_document(repos, "baseline", "期初", "冠亞暫存倉", user)
    with pytest.raises(InvalidInput):
        documents.create_document(repos, "baseline", "期初", "冠亞暫存倉", user, tray_no="")
    with pytest.raises(InvalidInput):
        documents.create_document(repos, "nonsense", "期初", "冠亞暫存倉", user, tray_no="S1")
    assert documents.list_documents(repos, "baseline") == []


# --- the link form (`tray_url`): every accepted tray number must survive browser URL resolution


DOT_LIKE = {".", "..", "%2e", ".%2e", "%2e.", "%2e%2e"}


def browser_would_keep(href: str) -> bool:
    """Resolve `href` like a browser does and check the path was not rewritten (dot segments)."""
    absolute = urljoin("http://host/trays", href)
    return absolute == "http://host" + href and not any(s.lower() in DOT_LIKE for s in urlsplit(href).path.split("/"))


def decoded(href: str) -> str:
    """What the server reads from `href`: one percent-decoding of the path tail or of `?no=`."""
    from urllib.parse import unquote

    parts = urlsplit(href)
    if parts.query:
        return parse_qs(parts.query, keep_blank_values=True)["no"][0]
    return unquote(parts.path.rsplit("/trays/", 1)[1])


HYBRIDS = [
    "...", "....", ".%2e", "%2e.", "%2e", "%2e%2e", "%2E%2E", ".%2E", "..%2f", "..%2F", ".%", "%.", "..%", "%..", "%2e%2e%2e",
    "a.", "S1.", ".S1", "S1..", "..S1", "S1/..", "../S1", "S1/../S2", "./S1", "a/./b", "a/..", "/..", "/.", "./", "../", "/",
    "//", "..//..", ". .", " . ", "..\\", ".\\.", "%25", "%252e", ".%252e", "a%2fb", "a%2Fb", "100%", "50%25", "?no=..", "&no=x",
    "a?b#c", "冠.亞", "冠亞..", "．", "．．",
]


@pytest.mark.parametrize("tray_no", HYBRIDS)
def test_tray_links_round_trip_and_cannot_be_rewritten_by_a_browser(tray_no):
    try:
        number = inventory.clean_tray_no(tray_no)
    except InvalidInput:
        pytest.skip("not an acceptable tray number")
    href = tray_url("冠亞暫存倉", number)
    assert href.startswith("/warehouses/%E5%86%A0%E4%BA%9E%E6%9A%AB%E5%AD%98%E5%80%89/trays/")
    assert decoded(href) == number, href
    assert browser_would_keep(href), href
    assert all(ch not in href for ch in '"<>\' \\'), href


def test_all_dot_numbers_use_the_query_form_and_everything_else_the_path_form():
    assert tray_url("冠亞暫存倉", "..").endswith("/trays/?no=..")
    assert tray_url("冠亞暫存倉", ".").endswith("/trays/?no=.")
    assert tray_url("冠亞暫存倉", "...").endswith("/trays/?no=...")
    for number in ("S1", "a.", ".a", "..a", "a/b", ".%2e", "%2e", "%2e%2e"):
        assert "?" not in tray_url("冠亞暫存倉", number), number
    assert tray_url("冠亞暫存倉", "A/B").endswith("/trays/A%2FB")
    assert tray_url("冠亞暫存倉", ".%2e").endswith("/trays/.%252e")


def test_the_link_form_survives_a_fuzz_of_dot_slash_and_percent_characters():
    import itertools

    alphabet = [".", "%", "/", "2", "e", "E", "?", "#", "&", "+", ";", "\\", "a", " "]
    checked = 0
    for length in range(1, 6):
        for combo in itertools.product(alphabet, repeat=length) if length <= 3 else (
            tuple("".join(c)) for c in __import__("random").Random(length).sample(
                ["".join(__import__("random").Random(i).choices(alphabet, k=length)) for i in range(3000)], 1500
            )
        ):
            try:
                number = inventory.clean_tray_no("".join(combo))
            except InvalidInput:
                continue
            href = tray_url("冠亞暫存倉", number)
            assert decoded(href) == number and browser_would_keep(href), (number, href)
            checked += 1
    assert checked > 2000


def test_the_pages_link_every_tray_with_the_safe_form(web, master):
    for tray_no in ("..", ".", "...", ".%2e", "S1/../S2", "A/B", "S1."):
        make_http_tray(web, ["L1"], tray_no=tray_no)
    hrefs = re.findall(r'href="(/warehouses/[^"]*/trays/[^"]*)"', web.get("/trays").text)
    assert len(hrefs) == 7
    for href in hrefs:
        assert browser_would_keep(href.replace("&amp;", "&")), href
    submitted = web.get("/baseline/1").text
    link = re.search(r'href="(/warehouses/[^"]*/trays/[^"]*)"', submitted).group(1)
    assert link.endswith("/trays/?no=..") and browser_would_keep(link)


def test_the_tray_route_takes_the_number_from_the_path_or_from_no(web, master):
    make_http_tray(web, ["L1"], tray_no="..")
    make_http_tray(web, ["L2"], tray_no="S1")
    base = "/warehouses/冠亞暫存倉/trays/"
    page = web.get(base, params={"no": ".."})
    assert page.status_code == 200 and "<h1>出貨盤 ..</h1>" in page.text and "L1" in page.text and "L2" not in page.text
    page = web.get(base, params={"no": "Ｓ１"})  # the query is cleaned like the path
    assert "<h1>出貨盤 S1</h1>" in page.text and "L2" in page.text
    page = web.get(base + "S1")
    assert "L2" in page.text and "L1" not in page.text
    for bad in ("", " ", "x" * 5000, "a\x00b", "\u2028", "\u200b"):
        r = web.get(base, params={"no": bad})
        assert r.status_code == 404, (bad, r.status_code)
    assert web.get(base).status_code == 404
    assert web.get("/warehouses/冠亞倉/trays/", params={"no": "S1"}).status_code == 404  # hospitals are served since #6
    assert web.get("/warehouses/不存在/trays/", params={"no": "S1"}).status_code == 404
    anon = TestClient(web.app, raise_server_exceptions=False)
    r = anon.get(base, params={"no": ".."}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_the_no_parameter_is_escaped_and_never_crashes(web, master):
    base = "/warehouses/冠亞暫存倉/trays/"
    for no in (XSS_TRAY, "<script>alert(1)</script>", "'\"", "%", "%%", "冠" * 51):
        r = web.get(base, params={"no": no})
        assert r.status_code in (200, 404) and is_inert(r.text) and "<script>alert(1)" not in r.text, no
    r = web.get(base, params={"no": XSS_TRAY})
    assert r.status_code == 200 and "&lt;img" in r.text and "尚無內容" in r.text
