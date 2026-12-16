"""Independent verification of ticket #4「入庫掃描」 (spec #1, stories 11-18, 20-22, 25-26, 51-52).

Maps to docs/test-plans/ticket-04.md. Service-level tests run on in-memory SQLite via the shared
`repos` fixture; HTTP tests go through TestClient (the smoke seam). Race tests use a migrated
SQLite *file* with one session per thread, so two requests really overlap.
"""

import ast
import inspect
import random
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import get_session, make_engine
from app.gs1 import MAX_SCAN_LENGTH, GS1Data, GS1Error, parse_gs1
from app.main import create_app
from app.models import Movement, User
from app.repositories import Repositories
from app.repositories.documents import DocumentRepo
from app.repositories.gtins import GtinRepo
from app.repositories.items import ItemRepo
from app.repositories.movements import MovementRepo
from app.services import catalog, documents, inventory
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
REAL_LABEL = "(01)04719886972191(11)260204(10)25M145"
SAMPLE = GS1Data(
    gtin=GTIN, lot="25M145", mfg_date=date(2026, 2, 4), exp_date=None, qty=None
)
CJK = re.compile(r"[一-鿿]")


def label(lot, gtin=GTIN, exp=None):
    return f"(01){gtin}(10){lot}" + (f"(17){exp}" if exp else "")


def stock(repos, warehouse="冠亞暫存倉"):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse)}


def ledger(session):
    """Every movement row, as plain tuples, in id order (raw read: this is the audit view)."""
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
def master(repos):
    import_items(
        repos, [EcRow("A1", "脊椎螺釘", "6.0x50", {}), EcRow("A2", "骨板", "", {})]
    )


def new_inbound(repos, user, supplier="冠亞倉", company=None):
    return documents.create_inbound(repos, supplier, company, user)


# =============================================================== GS1 parsing (table tests)

REAL_VARIANTS = [
    REAL_LABEL,
    "(01) 04719886972191 (11) 260204 (10) 25M145",
    "  (01)04719886972191  (11)260204  (10)25M145  ",
    "0104719886972191112602041025M145",
    "]C10104719886972191112602041025M145",
    "]C1(01)04719886972191(11)260204(10)25M145",
    "]C1" + "0104719886972191112602041025M145" + "\r\n",
    "0104719886972191112602041025M145\x1d",
    "0104719886972191112602041025M145\n",
    "(01)04719886972191(11)260204(10)25M145\r\n",
    "\n(01)04719886972191(11)260204(10)25M145\n",
    "(01)04719886972191\n(11)260204\n(10)25M145",
    "]d20104719886972191112602041025M145",  # a different symbology identifier
    "01047198869721911126020410" + "25M145" + "\x1d",
    "0104719886972191\x1d11260204" + "\x1d1025M145",
]


@pytest.mark.parametrize("raw", REAL_VARIANTS)
def test_real_label_and_every_scanner_variant_parse_identically(raw):
    assert parse_gs1(raw) == SAMPLE


def test_real_label_fields_are_exactly_the_specified_ones():
    d = parse_gs1(REAL_LABEL)
    assert (d.gtin, d.lot, d.mfg_date, d.exp_date, d.qty) == (
        GTIN,
        "25M145",
        date(2026, 2, 4),
        None,
        None,
    )


def test_every_prefix_suffix_and_format_combination_gives_one_result():
    bodies = {
        "bracket": "(01)04719886972191(17)271231(10)LOT-9(30)12",
        "spaced": "(01) 04719886972191 (17) 271231 (10) LOT-9 (30) 12",
        "raw": "0104719886972191172712311" + "0LOT-9\x1d3012",
    }
    results = set()
    for body in bodies.values():
        for prefix in ("", "]C1"):
            for suffix in ("", "\n", "\r\n", " \n", "\x1d", "\x1d\r\n"):
                results.add(parse_gs1(prefix + body + suffix))
    assert results == {GS1Data(GTIN, "LOT-9", None, date(2027, 12, 31), 12)}


def test_with_and_without_group_separator_when_variable_field_is_last_or_followed():
    # lot last: separator is optional
    assert parse_gs1("010471988697219110ABC") == parse_gs1("010471988697219110ABC\x1d")
    # lot followed by another field: the separator is what ends the lot
    d = parse_gs1("010471988697219110ABC\x1d17271231")
    assert (d.lot, d.exp_date) == ("ABC", date(2027, 12, 31))
    assert parse_gs1("(01)04719886972191(10)ABC(17)271231") == d


@pytest.mark.parametrize(
    "raw, field, expected",
    [
        ("(01)04719886972191(17)260200", "exp_date", date(2026, 2, 28)),
        ("(01)04719886972191(17)280200", "exp_date", date(2028, 2, 29)),
        ("(01)04719886972191(17)000200", "exp_date", date(2000, 2, 29)),
        ("(01)04719886972191(17)991200", "exp_date", date(2099, 12, 31)),
        ("(01)04719886972191(11)260400", "mfg_date", date(2026, 4, 30)),
        ("(01)04719886972191(11)260100", "mfg_date", date(2026, 1, 31)),
        ("010471988697219117260200", "exp_date", date(2026, 2, 28)),
        ("(01)04719886972191(17)260228", "exp_date", date(2026, 2, 28)),
        ("(01)04719886972191(17)280229", "exp_date", date(2028, 2, 29)),
    ],
)
def test_dates_including_dd_00_last_day_of_month(raw, field, expected):
    assert getattr(parse_gs1(raw), field) == expected


def test_quantity_ai_30_raw_and_bracketed():
    assert parse_gs1("(01)04719886972191(30)5").qty == 5
    assert parse_gs1("(01)04719886972191(30)99999999").qty == 99999999
    assert parse_gs1("0104719886972191" + "10L1\x1d" + "3012").qty == 12


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "\n",
        "]C1",
        "]C1\n",
        "\x1d",
        "hello",
        "123",
        "(10)ABC",  # no GTIN
        "10ABC",
        "(11)260204(10)ABC",
        "(01)4719886972191(10)A",  # 13 digits
        "(01)047198869721912(10)A",  # 15 digits
        "(01)0471988697219X(10)A",  # not digits
        "(01)０４７１９８８６９７２１９１",  # full-width digits
        "0104719886972191" + "10",  # empty lot
        "(01)04719886972191(10)",
        "(01)04719886972191(10)  ",
        "(01)04719886972191(10)A(10)B",  # duplicate AI
        "(01)04719886972191(01)04719886972191",
        "(01)04719886972191(00)123456789012345678",  # SSCC: unsupported
        "(01)04719886972191(02)04719886972191",
        "(01)04719886972191(37)5",
        "(01)04719886972191(91)X",
        "(01)04719886972191(240)X",
        "(01)04719886972191(99)X",
        "0104719886972191" + "91X",
        "0104719886972191" + "99X",
        "(01)04719886972191(11)261301",  # month 13
        "(01)04719886972191(11)260001",  # month 00
        "(01)04719886972191(11)260230",  # 30 Feb
        "(01)04719886972191(11)270229",  # not a leap year
        "(01)04719886972191(17)26020",  # 5 digits
        "(01)04719886972191(17)2602041",
        "(01)04719886972191(17)ABCDEF",
        "(01)04719886972191(17)26-02-04",
        "(01)04719886972191(30)0",
        "(01)04719886972191(30)-1",
        "(01)04719886972191(30)1.5",
        "(01)04719886972191(30)abc",
        "(01)04719886972191(30)123456789",  # > 8 digits
        "(01)04719886972191(30)",
        "0104719886972191" + "1126",  # truncated fixed field
        "01047198869721",  # truncated GTIN
    ],
)
def test_invalid_scans_raise_gs1_error_with_a_chinese_message(raw):
    with pytest.raises(GS1Error) as e:
        parse_gs1(raw)
    assert CJK.search(str(e.value)), str(e.value)


def test_overlong_input_is_refused_up_front():
    parse_gs1(
        "(01)04719886972191(10)" + "A" * (MAX_SCAN_LENGTH - 22)
    )  # exactly at the cap is fine
    for n in (MAX_SCAN_LENGTH + 1, 5_000, 1_000_000):
        with pytest.raises(GS1Error):
            parse_gs1("(01)04719886972191(10)" + "A" * n)


@pytest.mark.parametrize(
    "raw",
    [
        "(" * 5000,
        ")" * 5000,
        "()" * 3000,
        "(01)" * 400,
        "(((01)))" * 200,
        "\x1d" * 100_000,
        " " * 100_000,
        "]C1" * 100_000,
        "0" * 100_000,
        "(" + "0" * 100_000 + ")",
        "😀(01)04719886972191",
        "(01)04719886972191(10)😀🧪",
        "(01)04719886972191(10)‮​",
        "٠١٢٣",  # Arabic-Indic digits
    ],
)
def test_malformed_and_hostile_input_never_raises_anything_but_gs1_error(raw):
    try:
        data = parse_gs1(raw)
    except GS1Error:
        return
    assert data.gtin.isascii() and data.gtin.isdigit() and len(data.gtin) == 14


def test_fuzz_random_text_only_ever_gives_data_or_gs1_error():
    rng = random.Random(20261215)
    alphabet = list("()0123456789\x1d]C1ABXZ \n\r-./") + [
        "01",
        "10",
        "11",
        "17",
        "30",
        "(01)",
        "(10)",
        "(17)",
    ]
    for _ in range(6000):
        raw = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
        try:
            data = parse_gs1(raw)
        except GS1Error:
            continue
        _assert_parse_invariants(data)


def test_fuzz_mutations_of_a_real_label_only_ever_give_data_or_gs1_error():
    rng = random.Random(4)
    pool = list("()0123456789\x1dABxz ]\n") + ["\x00", "\t", "é", "中"]
    bases = [
        REAL_LABEL,
        "0104719886972191112602041025M145",
        "(01)04719886972191(10)L1(17)271231(30)3",
    ]
    for _ in range(6000):
        chars = list(rng.choice(bases))
        for _ in range(rng.randint(1, 4)):
            op, pos = rng.choice("dir"), rng.randrange(len(chars) + 1)
            if op == "d" and chars:
                chars.pop(min(pos, len(chars) - 1))
            elif op == "i":
                chars.insert(pos, rng.choice(pool))
            elif chars:
                chars[min(pos, len(chars) - 1)] = rng.choice(pool)
        try:
            data = parse_gs1("".join(chars))
        except GS1Error:
            continue
        _assert_parse_invariants(data)


def _assert_parse_invariants(data: GS1Data):
    assert data.gtin.isascii() and data.gtin.isdigit() and len(data.gtin) == 14
    if data.lot is not None:
        assert data.lot and data.lot == data.lot.strip()
    if data.qty is not None:
        assert 1 <= data.qty <= 99999999


@pytest.mark.parametrize(
    "raw",
    [
        "(01)04719886972191(10)AB(C)D",  # a lot cut short at "(C)"
        "(01)04719886972191(10)L1(x)zzz",
        "(01)04719886972191(10)L1(1)zzz",
        "(01)04719886972191(10)L1(240)X",  # unsupported 3-digit AI
        "(01)04719886972191(240)X",
        "(01)04719886972191(3103)000500",
        "(01)04719886972191(421)158",
        "(01)04719886972191 (ABC)",
        "(01)04719886972191(10)L1(",
    ],
)
def test_bracketed_text_that_is_not_understood_is_refused_not_silently_dropped(raw):
    """AC: an unsupported AI shows an error. Anything the bracket reader skips must not vanish quietly."""
    with pytest.raises(GS1Error):
        parse_gs1(raw)


def test_a_nul_byte_never_ends_up_in_a_lot():
    """PostgreSQL (production) refuses NUL in text columns, so a lot with NUL would be a 500 there."""
    for raw in ("(01)04719886972191(10)AB\x00CD", "0104719886972191" + "10AB\x00CD"):
        try:
            data = parse_gs1(raw)
        except GS1Error:
            continue
        assert "\x00" not in (data.lot or ""), "NUL byte accepted into a lot number"


# =============================================================== catalog: resolve and bind


def test_resolve_scan_unbound_then_bound(repos, master, user):
    assert resolve_scan(repos, REAL_LABEL).item is None
    bind_gtin(repos, GTIN, "A1", user)
    r = resolve_scan(repos, "]C1" + "0104719886972191112602041025M145" + "\r\n")
    assert r.item.code == "A1" and r.data == SAMPLE
    assert repos.gtins.get(GTIN).bound_by == user.id


def test_gtin_item_binding_is_one_to_one_in_every_direction(repos, master, user):
    bind_gtin(repos, GTIN, "A1", user)
    with pytest.raises(GtinConflict) as e:
        bind_gtin(repos, GTIN, "A2", user)  # same GTIN, other item
    assert "A1" in str(e.value) and CJK.search(str(e.value))
    with pytest.raises(GtinConflict) as e:
        bind_gtin(repos, GTIN2, "A1", user)  # same item, other GTIN
    assert GTIN in str(e.value)
    bind_gtin(repos, GTIN, "A1", user)  # same pair again: harmless
    bind_gtin(repos, GTIN2, "A2", user)  # an unrelated pair still works
    assert (
        repos.gtins.get(GTIN).item_code == "A1"
        and repos.gtins.get(GTIN2).item_code == "A2"
    )
    assert repos.gtins.get("00000000000000") is None


def test_a_refused_bind_leaves_the_existing_bindings_untouched(repos, master, user):
    bind_gtin(repos, GTIN, "A1", user)
    for gtin, code in ((GTIN, "A2"), (GTIN2, "A1")):
        with pytest.raises(GtinConflict):
            bind_gtin(repos, gtin, code, user)
    assert repos.gtins.get(GTIN).item_code == "A1" and repos.gtins.get(GTIN2) is None
    assert repos.gtins.for_item("A2") is None


def test_binding_to_unknown_or_unlisted_items_is_refused(repos, master, user):
    for code in ("NOPE", "", "a1", "A1 "):  # item codes are exact and case-sensitive
        with pytest.raises(NotFound):
            bind_gtin(repos, GTIN, code, user)
    placeholder = repos.items.get_or_create_unregistered(GTIN2)
    repos.commit()
    with pytest.raises(NotFound):
        bind_gtin(repos, GTIN, placeholder.code, user)
    assert repos.gtins.get(GTIN) is None


# =============================================================== documents: pairing, numbering


@pytest.mark.parametrize(
    "supplier, paired", [("冠亞倉", "冠亞暫存倉"), ("天誠倉", "天誠寄存倉")]
)
def test_default_pairing_and_explicit_pairing_have_no_override_flag(
    repos, user, supplier, paired
):
    default = documents.create_inbound(repos, supplier, None, user)
    explicit = documents.create_inbound(repos, supplier, paired, user)
    assert (default.to_wh, default.pairing_overridden) == (paired, False)
    assert (explicit.to_wh, explicit.pairing_overridden) == (paired, False)


@pytest.mark.parametrize(
    "supplier, other", [("冠亞倉", "天誠寄存倉"), ("天誠倉", "冠亞暫存倉")]
)
def test_choosing_the_unpaired_company_warehouse_sets_the_flag_and_it_persists(
    repos, user, supplier, other
):
    doc = documents.create_inbound(repos, supplier, other, user)
    assert doc.to_wh == other and doc.pairing_overridden is True
    repos.session.expire_all()
    assert documents.get_document(repos, doc.id, "inbound").pairing_overridden is True


@pytest.mark.parametrize(
    "supplier, company",
    [
        ("林口長庚", None),
        ("冠亞暫存倉", None),  # a company warehouse as the supplier side
        ("已使用", None),
        ("期初", None),
        ("不存在", None),
        ("", None),
        ("冠亞倉", "林口長庚"),
        ("冠亞倉", "天誠倉"),  # a supplier warehouse as the company side
        ("冠亞倉", "已使用"),
        ("冠亞倉", "期初"),
        ("冠亞倉", "不存在"),
    ],
)
def test_inbound_only_between_supplier_and_company_and_failures_consume_no_number(
    repos, user, supplier, company
):
    with pytest.raises(InvalidInput):
        documents.create_inbound(repos, supplier, company, user)
    assert documents.list_documents(repos, "inbound") == []
    assert new_inbound(repos, user).number == "IN-0001"


def test_numbers_run_in_sequence_with_four_digits(repos, user):
    numbers = [
        new_inbound(repos, user, "冠亞倉" if i % 2 else "天誠倉").number
        for i in range(12)
    ]
    assert numbers == [f"IN-{i:04d}" for i in range(1, 13)]
    assert [d.number for d in documents.list_documents(repos, "inbound")][:3] == [
        "IN-0012",
        "IN-0011",
        "IN-0010",
    ]


def test_numbers_continue_after_submission_and_are_unique(
    repos, user, bound_item, scan
):
    first = new_inbound(repos, user)
    documents.add_line(repos, first, scan("L1"))
    documents.submit_simple(repos, first, user)
    second = new_inbound(repos, user)
    assert (first.number, second.number) == ("IN-0001", "IN-0002")
    assert first.id != second.id


# =============================================================== lines: scan, reason, qty, delete


def test_one_scan_is_one_piece_and_each_scan_is_its_own_line(
    repos, user, bound_item, scan
):
    doc = new_inbound(repos, user)
    a = documents.add_line(repos, doc, scan("L1"))
    b = documents.add_line(repos, doc, scan("L1"))
    assert (a.qty, b.qty) == (1, 1) and a.id != b.id
    documents.submit_simple(repos, doc, user)
    assert stock(repos) == {("A1", "L1"): 2}


@pytest.mark.parametrize("reason", [None, "", " ", "   ", "\t", "\n", " \r\n\t "])
def test_unregistered_item_without_a_real_reason_is_refused(repos, user, scan, reason):
    doc = new_inbound(repos, user)
    with pytest.raises(ReasonRequired) as e:
        documents.add_line(repos, doc, scan("L1"), reason=reason)
    assert CJK.search(str(e.value))
    assert doc.lines == []
    assert repos.items.get(f"UNREG-{GTIN}") is None  # nothing half-created


def test_unregistered_item_with_a_reason_is_recorded_as_such(repos, user, scan):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"), reason="  新品尚未建檔  ")
    item = repos.items.get(f"UNREG-{GTIN}")
    assert item.registered is False and item.name == "未建檔品項"
    assert (line.item_code, line.reason) == (f"UNREG-{GTIN}", "新品尚未建檔")
    # a second unlisted scan of the same GTIN reuses the placeholder
    documents.add_line(repos, doc, scan("L2"), reason="again")
    assert [i.code for i in repos.items.search("UNREG")] == [f"UNREG-{GTIN}"]
    documents.submit_simple(repos, doc, user)
    assert stock(repos) == {(f"UNREG-{GTIN}", "L1"): 1, (f"UNREG-{GTIN}", "L2"): 1}


def test_reason_length_boundary_and_a_registered_item_needs_no_reason(
    repos, user, bound_item, scan
):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))  # master item: no reason needed
    unlisted = scan("L2", gtin=GTIN2)
    documents.add_line(repos, doc, unlisted, reason="字" * documents.MAX_REASON_LENGTH)
    with pytest.raises(InvalidInput):
        documents.add_line(
            repos,
            doc,
            scan("L3", gtin=GTIN2),
            reason="字" * (documents.MAX_REASON_LENGTH + 1),
        )
    assert len(doc.lines) == 2


@pytest.mark.parametrize("qty", [1, 2, 99, 1_000_000])
def test_quantity_edit_accepts_whole_numbers_from_one(
    repos, user, bound_item, scan, qty
):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.set_qty(repos, line, qty)
    repos.session.expire_all()
    assert documents.get_line(repos, doc, line.id).qty == qty
    documents.submit_simple(repos, doc, user)
    assert stock(repos) == {("A1", "L1"): qty}


@pytest.mark.parametrize(
    "bad", [0, -1, -100, 1_000_001, 1.5, "3", None, True, False, float("nan")]
)
def test_quantity_edit_refuses_everything_else_and_keeps_the_old_value(
    repos, user, bound_item, scan, bad
):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.set_qty(repos, line, 4)
    with pytest.raises(InvalidInput):
        documents.set_qty(repos, line, bad)
    repos.session.expire_all()
    assert documents.get_line(repos, doc, line.id).qty == 4


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_a_line_cannot_be_added_with_a_bad_quantity(repos, user, bound_item, scan, bad):
    doc = new_inbound(repos, user)
    with pytest.raises(InvalidInput):
        documents.add_line(repos, doc, scan("L1"), qty=bad)
    assert doc.lines == []


def test_deleting_a_draft_line_removes_it_and_only_it(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    keep = documents.add_line(repos, doc, scan("L1"))
    drop = documents.add_line(repos, doc, scan("L2"))
    last = documents.add_line(repos, doc, scan("L3"))
    documents.delete_line(repos, drop)
    assert [ln.id for ln in doc.lines] == [keep.id, last.id]
    repos.session.expire_all()
    with pytest.raises(NotFound):
        documents.get_line(repos, doc, drop.id)
    documents.submit_simple(repos, doc, user)
    assert stock(repos) == {("A1", "L1"): 1, ("A1", "L3"): 1}


def test_deleting_every_line_makes_the_document_unsubmittable_again(
    repos, user, bound_item, scan
):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.delete_line(repos, line)
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, doc, user)
    assert inventory.content(repos, "冠亞暫存倉") == []


def test_lines_are_scoped_to_their_document(repos, user, bound_item, scan):
    a, b = new_inbound(repos, user), new_inbound(repos, user)
    line = documents.add_line(repos, a, scan("L1"))
    with pytest.raises(NotFound):
        documents.get_line(repos, b, line.id)
    with pytest.raises(NotFound):
        documents.get_line(repos, a, 987654)


# =============================================================== submit: lock, double submit


def test_nothing_is_in_the_warehouse_before_submit_and_everything_after(
    repos, user, bound_item, scan
):
    doc = new_inbound(repos, user)
    for lot in ("L1", "L2"):
        documents.add_line(repos, doc, scan(lot))
    assert inventory.content(repos, "冠亞暫存倉") == []
    documents.submit_simple(repos, doc, user)
    assert stock(repos) == {("A1", "L1"): 1, ("A1", "L2"): 1}
    assert doc.status == "submitted" and doc.submitted_at is not None


def test_everything_is_locked_after_submit_and_the_ledger_does_not_change(
    repos, user, bound_item, scan, session
):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.set_qty(repos, line, 3)
    documents.submit_simple(repos, doc, user)
    before = ledger(session)
    assert len(before) == 1 and before[0][6] == 3

    for attempt in (
        lambda: documents.add_line(repos, doc, scan("L2")),
        lambda: documents.add_line(repos, doc, scan("L2", gtin=GTIN2), reason="x"),
        lambda: documents.set_qty(repos, line, 9),
        lambda: documents.delete_line(repos, line),
        lambda: documents.submit_simple(repos, doc, user),
    ):
        with pytest.raises(AlreadySubmitted):
            attempt()
    session.expire_all()
    assert ledger(session) == before
    assert stock(repos) == {("A1", "L1"): 3}
    assert documents.get_line(repos, doc, line.id).qty == 3
    assert (
        repos.items.get(f"UNREG-{GTIN2}") is None
    )  # the refused unregistered add created nothing


def test_submit_many_times_never_multiplies_the_stock(
    repos, user, bound_item, scan, session
):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    before = ledger(session)
    for _ in range(5):
        with pytest.raises(AlreadySubmitted):
            documents.submit_simple(repos, doc, user)
    assert ledger(session) == before and stock(repos) == {("A1", "L1"): 1}


def test_an_empty_document_stays_a_draft(repos, user):
    doc = new_inbound(repos, user)
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, doc, user)
    assert doc.status == "draft" and doc.submitted_at is None


def test_only_inbound_exchange_and_baseline_documents_can_be_submitted_with_submit_simple(repos, user):
    # ticket #12 made exchange_out a supported kind, so a loan stands in for "not supported"
    doc = documents.create_document(repos, "loan", "冠亞暫存倉", "林口長庚", user, tray_no="S1")
    with pytest.raises(InvalidInput):
        documents.submit_simple(repos, doc, user)


def test_each_movement_records_document_operator_and_route(
    repos, user, bound_item, scan, session
):
    doc = new_inbound(repos, user, "天誠倉")
    documents.add_line(repos, doc, scan("L1", exp="271231"))
    documents.submit_simple(repos, doc, user)
    (m,) = ledger(session)
    (
        _id,
        doc_id,
        item,
        lot,
        mfg,
        exp,
        qty,
        from_wh,
        from_tray,
        to_wh,
        to_tray,
        reverses,
        by,
    ) = m
    assert (doc_id, item, lot, qty) == (doc.id, "A1", "L1", 1)
    assert str(exp) == "2027-12-31" and mfg is None
    assert (from_wh, from_tray, to_wh, to_tray) == ("天誠倉", None, "天誠寄存倉", None)
    assert reverses is None and by == user.id
    assert doc.created_by == user.id


# =============================================================== content per item + lot


def test_content_is_per_item_and_lot_and_sums_across_documents(
    repos, user, bound_item, scan
):
    import_items(repos, [EcRow("A9", "骨板", "", {})])
    bind_gtin(repos, GTIN2, "A9", user)
    one = new_inbound(repos, user)
    documents.add_line(repos, one, scan("L1"))
    documents.add_line(repos, one, scan("L1"))
    documents.add_line(repos, one, scan("L2"))
    documents.add_line(repos, one, scan("L1", gtin=GTIN2))
    documents.submit_simple(repos, one, user)
    two = new_inbound(repos, user)
    line = documents.add_line(repos, two, scan("L1"))
    documents.set_qty(repos, line, 5)
    documents.submit_simple(repos, two, user)
    assert stock(repos) == {("A1", "L1"): 7, ("A1", "L2"): 1, ("A9", "L1"): 1}
    assert [r.item_name for r in inventory.content(repos, "冠亞暫存倉")] == [
        "脊椎螺釘",
        "脊椎螺釘",
        "骨板",
    ]


def test_stock_stays_in_the_warehouse_it_was_received_into(
    repos, user, bound_item, scan
):
    a = new_inbound(repos, user, "冠亞倉")  # to 冠亞暫存倉
    documents.add_line(repos, a, scan("L1"))
    documents.submit_simple(repos, a, user)
    b = new_inbound(repos, user, "冠亞倉", "天誠寄存倉")  # overridden
    documents.add_line(repos, b, scan("L9"))
    documents.submit_simple(repos, b, user)
    assert stock(repos, "冠亞暫存倉") == {("A1", "L1"): 1}
    assert stock(repos, "天誠寄存倉") == {("A1", "L9"): 1}
    assert stock(repos, "林口長庚") == {}


def test_a_lot_without_a_number_is_kept_apart_from_numbered_lots(
    repos, user, bound_item
):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, resolve_scan(repos, f"(01){GTIN}"))
    documents.add_line(repos, doc, resolve_scan(repos, label("L1")))
    documents.submit_simple(repos, doc, user)
    assert stock(repos) == {("A1", None): 1, ("A1", "L1"): 1}


def test_negative_balances_are_allowed_everywhere_and_never_block(
    repos, user, bound_item, scan
):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.set_qty(repos, line, 4)
    documents.submit_simple(repos, doc, user)
    assert stock(repos, "冠亞倉") == {("A1", "L1"): -4}  # supplier side goes negative

    out = documents.create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    inventory.post(  # more leaves the company warehouse than was ever received
        repos,
        document=out,
        specs=[
            inventory.MoveSpec(
                "A1", "L1", None, None, 10, ("冠亞暫存倉", None), ("林口長庚", None)
            )
        ],
        user=user,
    )
    assert stock(repos, "冠亞暫存倉") == {("A1", "L1"): -6}
    assert stock(repos, "林口長庚") == {("A1", "L1"): 10}
    # ... and a further inbound still goes through on top of the negative balance
    again = new_inbound(repos, user)
    documents.add_line(repos, again, scan("L1"))
    documents.submit_simple(repos, again, user)
    assert stock(repos, "冠亞暫存倉") == {("A1", "L1"): -5}


def test_non_positive_movement_quantities_are_refused_at_the_ledger(
    repos, user, bound_item
):
    doc = new_inbound(repos, user)
    for qty in (0, -3):
        with pytest.raises(ValueError):
            inventory.post(
                repos,
                document=doc,
                specs=[
                    inventory.MoveSpec(
                        "A1",
                        "L1",
                        None,
                        None,
                        qty,
                        ("冠亞倉", None),
                        ("冠亞暫存倉", None),
                    )
                ],
                user=user,
            )
    assert inventory.content(repos, "冠亞暫存倉") == []


def test_company_warehouse_content_accepts_only_company_warehouses(repos):
    for bad in ("冠亞倉", "林口長庚", "已使用", "期初", "不存在", ""):
        with pytest.raises(NotFound):
            inventory.company_warehouse_content(repos, bad)
    assert inventory.company_warehouse_content(repos, "冠亞暫存倉") == []


# =============================================================== append-only movements (ADR 0001)


def test_movement_repository_offers_no_way_to_change_or_remove_movements():
    public = {
        n
        for n, _ in inspect.getmembers(MovementRepo, inspect.isfunction)
        if not n.startswith("_")
    }
    assert public == {
        "add_many", "by_document", "get", "sums", "trays",
        "warehouse_item_totals",  # read-only query added by ticket #11
        "by_lot", "reversals_of", "add_reversal",  # lot trace queries and the append of a reversal, ticket #12
    }  # by_document: read-only query added by ticket #8  # trays: read-only query added by ticket #5
    for banned in (
        "update",
        "delete",
        "remove",
        "set",
        "edit",
        "modify",
        "merge",
        "clear",
        "truncate",
    ):
        assert not [n for n in public if banned in n]


def test_no_code_outside_the_ledger_updates_or_deletes_movements():
    offenders = []
    for path in APP.rglob("*.py"):
        text_ = path.read_text()
        for node in ast.walk(ast.parse(text_)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"update", "delete"}
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "Movement"
            ):
                offenders.append((path.name, node.lineno))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "delete"
            ):
                # session.delete(<movement>) would also break the rule; only line deletion is expected
                arg = node.args[0] if node.args else None
                if isinstance(arg, ast.Name) and "movement" in arg.id.lower():
                    offenders.append((path.name, node.lineno))
    assert offenders == []


def test_submitting_more_documents_and_failing_edits_never_touch_old_movements(
    repos, user, bound_item, scan, session
):
    first = new_inbound(repos, user)
    documents.add_line(repos, first, scan("L1"))
    documents.submit_simple(repos, first, user)
    snapshot = ledger(session)
    second = new_inbound(repos, user)
    line = documents.add_line(repos, second, scan("L2"))
    documents.set_qty(repos, line, 3)
    documents.delete_line(repos, documents.add_line(repos, second, scan("L9")))
    documents.submit_simple(repos, second, user)
    after = ledger(session)
    assert (
        after[: len(snapshot)] == snapshot
    )  # old rows byte-for-byte the same, new ones appended
    assert len(after) == len(snapshot) + 1


def test_the_inventory_service_has_no_edit_or_delete_operation():
    names = {
        n
        for n, f in inspect.getmembers(inventory, inspect.isfunction)
        if f.__module__ == inventory.__name__
    }
    assert not {
        n for n in names if re.search(r"update|delete|remove|edit|overwrite", n)
    }


def test_a_correction_is_a_new_reversing_movement_if_a_reverse_operation_exists(
    repos, user, bound_item, scan, session
):
    """Story 52 belongs to a later ticket; if `inventory.reverse` is present it must append, not edit."""
    reverse = getattr(inventory, "reverse", None)
    if reverse is None:
        pytest.skip(
            "inventory.reverse is not implemented yet (story 52 is outside ticket #4)"
        )
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    before = ledger(session)
    reverse(repos, repos.session.get(Movement, before[0][0]), user)
    after = ledger(session)
    assert after[:1] == before and len(after) == 2 and after[1][11] == before[0][0]
    assert stock(repos) == {}


# =============================================================== layering (static)


def _imports(path: Path) -> set[str]:
    mods = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def test_gs1_is_a_pure_module_with_no_app_or_database_imports():
    assert all(
        not m.startswith(("app", "sqlalchemy", "fastapi", "starlette"))
        for m in _imports(APP / "gs1.py")
    )


@pytest.mark.parametrize("name", ["documents", "inventory", "catalog"])
def test_services_never_import_sqlalchemy_or_reach_the_session(name):
    path = APP / "services" / f"{name}.py"
    assert not [m for m in _imports(path) if m.startswith("sqlalchemy")]
    assert not [m for m in _imports(path) if m.startswith("app.repositories.")]
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Attribute) and node.attr in {
            "session",
            "execute",
            "scalars",
            "scalar",
            "query",
        }:
            pytest.fail(f"{path.name}:{node.lineno} touches .{node.attr}")


def test_public_service_operations_take_repos_first():
    pure = {"parse_ec_report", "parse_qty", "check_qty", "clean_tray_no", "clean_lot"}
    for module in (documents, inventory, catalog):
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            if fn.__module__ != module.__name__ or name.startswith("_") or name in pure:
                continue
            first = next(iter(inspect.signature(fn).parameters.values()))
            assert first.name == "repos", f"{module.__name__}.{name}"


@pytest.mark.parametrize(
    "name",
    ["inbound_routes", "warehouse_routes", "baseline_routes", "document_flow", "tray_routes"],
)
def test_pages_only_call_services(name):
    path = APP / "web" / f"{name}.py"
    tree = ast.parse(path.read_text())
    imported = _imports(path)
    assert not [m for m in imported if m.startswith("app.repositories.")]
    assert not [
        m for m in imported if m.startswith("sqlalchemy") and m != "sqlalchemy.orm"
    ]
    repo_names = {"users", "items", "gtins", "warehouses", "documents", "movements"}
    for node in ast.walk(tree):
        # repos.<repo>.<method>() belongs to the services, never to a page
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
            pytest.fail(
                f"{name}:{node.lineno} uses the session directly: session.{node.attr}"
            )
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr in repo_names
        ):
            pytest.fail(f"{name}:{node.lineno} .{node.value.attr}.{node.attr}")


# =============================================================== HTTP: fixtures


@pytest.fixture
def web(app, user_with_password):
    """Logged-in client that turns server crashes into 500 responses instead of raising."""
    c = TestClient(
        app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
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


def create(c, from_wh="冠亞倉", to_wh=""):
    r = c.post(
        "/inbound", data={"from_wh": from_wh, "to_wh": to_wh}, follow_redirects=False
    )
    assert r.status_code == 303, r.text
    return r.headers["location"]


def scan_post(c, path, raw):
    return c.post(f"{path}/scan", data={"raw": raw}, follow_redirects=False)


def doc_of(repos, path):
    repos.session.expire_all()
    return documents.get_document(repos, int(path.rsplit("/", 1)[1]), "inbound")


POST_ROUTES = [
    ("/inbound", {"from_wh": "冠亞倉", "to_wh": ""}),
    ("/inbound/{id}/scan", {"raw": REAL_LABEL}),
    ("/inbound/{id}/bind", {"raw": REAL_LABEL, "item_code": "A1"}),
    ("/inbound/{id}/unregistered", {"raw": REAL_LABEL, "reason": "r"}),
    ("/inbound/{id}/lines/1/qty", {"qty": "5"}),
    ("/inbound/{id}/lines/1/delete", {}),
    ("/inbound/{id}/submit", {}),
]
GET_ROUTES = ["/inbound", "/inbound/{id}", "/warehouses", "/warehouses/冠亞暫存倉"]


# =============================================================== HTTP: auth and CSRF


def test_every_inbound_page_is_login_protected_and_anonymous_posts_change_nothing(
    web, app, repos, master
):
    path = create(web)
    anon = TestClient(
        app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
    )
    doc_id = path.rsplit("/", 1)[1]
    for url in GET_ROUTES:
        r = anon.get(url.format(id=doc_id), follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/login"), url
    for url, data in POST_ROUTES:
        r = anon.post(url.format(id=doc_id), data=data, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/login"), url
    assert len(documents.list_documents(repos, "inbound")) == 1
    assert doc_of(repos, path).lines == [] and repos.gtins.get(GTIN) is None


def test_a_logged_out_session_loses_access_to_the_pages(web, repos):
    path = create(web)
    assert web.get(path).status_code == 200
    web.post("/logout", follow_redirects=False)
    assert web.get(path, follow_redirects=False).status_code == 303
    assert (
        web.post(
            "/inbound", data={"from_wh": "冠亞倉"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert len(documents.list_documents(repos, "inbound")) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver.evil.example"},
        {"Origin": "http://testserver:8000"},
        {"Origin": "https://testserver"},
        {"Origin": "http://evil.example", "Referer": "http://testserver/inbound"},
        {"Referer": "http://evil.example/x"},
    ],
)
def test_every_post_route_refuses_a_foreign_origin_and_nothing_happens(
    web, repos, master, user, headers
):
    path = create(web)
    doc_id = path.rsplit("/", 1)[1]
    before = len(documents.list_documents(repos, "inbound"))
    c = TestClient(
        web.app, raise_server_exceptions=False, cookies=web.cookies
    )  # no default Origin header
    for url, data in POST_ROUTES:
        r = c.post(
            url.format(id=doc_id), data=data, headers=headers, follow_redirects=False
        )
        assert r.status_code == 403, (url, headers)
    assert len(documents.list_documents(repos, "inbound")) == before
    assert doc_of(repos, path).lines == [] and repos.gtins.get(GTIN) is None


def test_a_post_without_origin_or_referer_is_refused_and_a_same_origin_referer_is_accepted(
    web, repos
):
    c = TestClient(web.app, raise_server_exceptions=False, cookies=web.cookies)
    assert (
        c.post(
            "/inbound", data={"from_wh": "冠亞倉"}, follow_redirects=False
        ).status_code
        == 403
    )
    ok = c.post(
        "/inbound",
        data={"from_wh": "冠亞倉"},
        headers={"Referer": "http://testserver/inbound"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert len(documents.list_documents(repos, "inbound")) == 1


# =============================================================== HTTP: flow, errors, Chinese UI


def test_pages_are_traditional_chinese(web, master):
    path = create(web)
    for url in ("/inbound", path, "/warehouses", "/warehouses/冠亞暫存倉"):
        page = web.get(url).text
        assert '<html lang="zh-Hant">' in page and CJK.search(page)
    assert "入庫" in web.get("/").text  # nav entry
    nav_hrefs = re.findall(r"<nav>(.*?)</nav>", web.get("/inbound").text, re.S)[0]
    assert 'href="/inbound">入庫<' in nav_hrefs


@pytest.mark.parametrize(
    "form, expect_status",
    [
        ({"raw": "hello"}, 400),
        ({"raw": ""}, 400),
        ({"raw": "(10)ABC"}, 400),
        ({"raw": "(01)04719886972191(17)261301"}, 400),
        ({"raw": "(01)04719886972191(99)X"}, 400),
        ({"raw": "x" * (MAX_SCAN_LENGTH + 1)}, 400),
        ({"raw": "x" * 1_000_000}, 400),
        ({}, 400),
    ],
)
def test_bad_scans_are_a_400_with_a_chinese_error_and_add_nothing(
    web, repos, bound_item, form, expect_status
):
    path = create(web)
    r = web.post(f"{path}/scan", data=form, follow_redirects=False)
    assert r.status_code == expect_status
    error = re.search(r'<p class="error">(.*?)</p>', r.text, re.S)
    assert error and CJK.search(error.group(1))
    assert doc_of(repos, path).lines == []


def test_a_scan_carrying_a_pack_quantity_still_counts_as_one_piece(
    web, repos, bound_item
):
    path = create(web)
    assert scan_post(web, path, f"(01){GTIN}(10)L1(30)12").status_code == 303
    assert [ln.qty for ln in doc_of(repos, path).lines] == [
        1
    ]  # AC: 一次掃描算 1 件; edit the quantity by hand


def test_scanner_format_with_prefix_newline_and_separator_works_through_the_page(
    web, repos, bound_item
):
    path = create(web)
    assert (
        scan_post(
            web, path, "]C1" + "010471988697219110ABC\x1d17271231" + "\r\n"
        ).status_code
        == 303
    )
    (line,) = doc_of(repos, path).lines
    assert (line.lot, str(line.exp_date), line.qty) == ("ABC", "2027-12-31", 1)


def test_real_label_binding_flow_end_to_end_over_http(web, repos, master):
    path = create(web)
    r = scan_post(web, path, REAL_LABEL)
    assert (
        r.status_code == 200
        and "新的條碼" in r.text
        and GTIN in r.text
        and "25M145" in r.text
    )
    r = web.post(
        f"{path}/bind",
        data={"raw": REAL_LABEL, "item_code": "A1"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and repos.gtins.get(GTIN).item_code == "A1"
    (line,) = doc_of(repos, path).lines
    assert (line.item_code, line.lot, str(line.mfg_date), line.exp_date, line.qty) == (
        "A1",
        "25M145",
        "2026-02-04",
        None,
        1,
    )
    web.post(f"{path}/submit")
    assert stock(repos) == {("A1", "25M145"): 1}


def test_bind_conflicts_over_http_are_409_and_change_nothing(web, repos, master, user):
    bind_gtin(repos, GTIN2, "A1", user)
    path = create(web)
    r = web.post(
        f"{path}/bind", data={"raw": REAL_LABEL, "item_code": "A1"}
    )  # A1 already has GTIN2
    assert r.status_code == 409 and CJK.search(
        re.search(r'class="error">(.*?)<', r.text).group(1)
    )
    bind_gtin(repos, GTIN, "A2", user)
    r = web.post(
        f"{path}/bind", data={"raw": REAL_LABEL, "item_code": "A1"}
    )  # GTIN already on A2
    assert r.status_code == 409
    assert repos.gtins.get(GTIN).item_code == "A2" and doc_of(repos, path).lines == []


def test_a_refused_bind_never_leaves_a_half_done_binding(web, repos, master):
    path = create(web)
    r = web.post(f"{path}/bind", data={"raw": "garbage", "item_code": "A1"})
    assert r.status_code == 400 and repos.gtins.for_item("A1") is None
    r = web.post(f"{path}/bind", data={"raw": REAL_LABEL, "item_code": "NOPE"})
    assert r.status_code == 400 and repos.gtins.get(GTIN) is None
    r = web.post(f"{path}/bind", data={"raw": REAL_LABEL, "item_code": ""})
    assert r.status_code == 400 and repos.gtins.get(GTIN) is None


def test_unregistered_over_http_needs_a_reason_and_shows_the_placeholder(
    web, repos, master
):
    path = create(web)
    for reason in ("", "   ", "\t"):
        r = web.post(f"{path}/unregistered", data={"raw": REAL_LABEL, "reason": reason})
        assert (
            r.status_code == 400
            and 'class="error"' in r.text
            and f'action="{path}/unregistered"' in r.text
        )
    r = web.post(f"{path}/unregistered", data={"raw": REAL_LABEL, "reason": "字" * 501})
    assert r.status_code == 400
    assert doc_of(repos, path).lines == [] and repos.items.get(f"UNREG-{GTIN}") is None
    web.post(f"{path}/unregistered", data={"raw": REAL_LABEL, "reason": "新品尚未建檔"})
    page = web.get(path).text
    assert f"UNREG-{GTIN}" in page and "未建檔品項" in page and "新品尚未建檔" in page


@pytest.mark.parametrize(
    "qty, ok",
    [
        ("1", True),
        ("2", True),
        (" 7 ", True),
        ("1000000", True),
        ("0", False),
        ("-1", False),
        ("1.5", False),
        ("1e3", False),
        ("+5", False),
        ("", False),
        ("abc", False),
        ("１２", False),
        ("١٢", False),
        ("1000001", False),
        ("9" * 50, False),
        ("0x10", False),
        ("1 2", False),
        ("1,000", False),
    ],
)
def test_quantity_form_bounds(web, repos, bound_item, qty, ok):
    path = create(web)
    scan_post(web, path, label("L1"))
    line = doc_of(repos, path).lines[0].id
    r = web.post(f"{path}/lines/{line}/qty", data={"qty": qty}, follow_redirects=False)
    assert r.status_code == (303 if ok else 400)
    if not ok:
        assert CJK.search(re.search(r'class="error">(.*?)<', r.text).group(1))
    expected = int(qty.strip()) if ok else 1
    assert doc_of(repos, path).lines[0].qty == expected


def test_qty_and_delete_on_missing_or_foreign_lines_are_404_not_500(
    web, repos, bound_item
):
    a, b = create(web), create(web)
    scan_post(web, a, label("L1"))
    line = doc_of(repos, a).lines[0].id
    for url, data in (
        (f"{b}/lines/{line}/qty", {"qty": "9"}),
        (f"{b}/lines/{line}/delete", {}),
        (f"{a}/lines/987654/qty", {"qty": "9"}),
        (f"{a}/lines/987654/delete", {}),
    ):
        assert web.post(url, data=data).status_code == 404, url
    assert [ln.qty for ln in doc_of(repos, a).lines] == [1]
    web.post(f"{a}/lines/{line}/delete")
    assert web.post(f"{a}/lines/{line}/delete").status_code == 404  # a second delete


@pytest.mark.parametrize(
    "url",
    [
        "/inbound/0",
        "/inbound/-1",
        "/inbound/abc",
        "/inbound/99999999999999999999",
        "/inbound/1.5",
        "/inbound/99999",
        "/warehouses/%00",
        "/warehouses/" + "x" * 5000,
    ],
)
def test_odd_document_and_warehouse_ids_never_crash(web, url):
    assert web.get(url).status_code in (404, 422)


@pytest.mark.parametrize(
    "suffix",
    ["scan", "bind", "unregistered", "submit", "lines/0/qty", "lines/abc/delete"],
)
def test_odd_ids_on_post_routes_never_crash(web, suffix):
    for doc_id in ("0", "-5", "abc", "99999999999999999999", "99999"):
        r = web.post(
            f"/inbound/{doc_id}/{suffix}", data={"raw": REAL_LABEL, "qty": "1"}
        )
        assert r.status_code in (404, 422), (doc_id, suffix, r.status_code)


def test_wrong_content_type_or_missing_form_never_crashes(web, bound_item):
    path = create(web)
    for url in (
        f"{path}/scan",
        f"{path}/bind",
        f"{path}/unregistered",
        f"{path}/submit",
        "/inbound",
    ):
        for kwargs in (
            {},
            {"json": {"raw": REAL_LABEL}},
            {
                "content": b"\xff\xfe\x00",
                "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            },
        ):
            assert web.post(url, **kwargs).status_code < 500, (url, kwargs)


def test_huge_query_strings_on_the_detail_page_never_crash(web, master):
    path = create(web)
    pending = "(01)" + GTIN + "(10)" + "L" * 100
    for params in (
        {"q": "x" * 30_000},
        {"q": "%" * 5000, "pending": pending},
        {"q": "_\\'\"", "pending": pending},
        {"pending": "z" * 30_000},
        {"pending": "(" * 5000},
        {"pending": "\x00"},
    ):
        assert web.get(path, params=params).status_code < 500, list(params)


def test_a_nul_character_in_form_text_never_crashes_or_reaches_storage(
    web, repos, master
):
    """PostgreSQL rejects NUL in text; a clean 4xx (or stripping it) is the only safe outcome."""
    path = create(web)
    r = web.post(
        f"{path}/unregistered", data={"raw": REAL_LABEL, "reason": "bad\x00reason"}
    )
    assert r.status_code < 500
    r2 = scan_post(web, path, f"(01){GTIN}(10)AB\x00CD")
    assert r2.status_code < 500
    for line in doc_of(repos, path).lines:
        assert "\x00" not in (line.reason or "") and "\x00" not in (line.lot or ""), (
            "NUL byte stored"
        )


# =============================================================== HTTP: submit lock and double submit


def test_submit_lock_over_http_every_change_is_refused_with_409(
    web, repos, bound_item, master
):
    path = create(web)
    scan_post(web, path, label("L1"))
    line = doc_of(repos, path).lines[0].id
    assert web.post(f"{path}/submit", follow_redirects=False).status_code == 303
    before = ledger(repos.session)
    for url, data in (
        (f"{path}/scan", {"raw": label("L2")}),
        (f"{path}/lines/{line}/qty", {"qty": "9"}),
        (f"{path}/lines/{line}/delete", {}),
        (f"{path}/submit", {}),
        (f"{path}/unregistered", {"raw": label("L3", gtin=GTIN2), "reason": "x"}),
    ):
        r = web.post(url, data=data, follow_redirects=False)
        assert r.status_code == 409, (url, r.status_code)
        assert CJK.search(re.search(r'class="error">(.*?)<', r.text).group(1))
    assert ledger(repos.session) == before
    assert stock(repos) == {("A1", "L1"): 1}
    page = web.get(path).text
    assert (
        "已送出" in page
        and 'action="' + path + '/submit"' not in page
        and 'name="raw"' not in page
    )
    assert "改數量" not in page and "刪除" not in page


def test_back_button_resubmit_and_double_click_do_not_double_the_stock(
    web, repos, bound_item
):
    path = create(web)
    scan_post(web, path, label("L1"))
    first = web.post(f"{path}/submit", follow_redirects=False)
    again = [web.post(f"{path}/submit", follow_redirects=False) for _ in range(3)]
    assert first.status_code == 303 and [r.status_code for r in again] == [409] * 3
    assert stock(repos) == {("A1", "L1"): 1}


def test_a_refused_bind_to_a_submitted_document_adds_no_line_and_reports_409(
    web, repos, master
):
    """Observation probe: the GTIN binding is created before the lock is checked (see test plan 4)."""
    path = create(web)
    web.post(f"{path}/unregistered", data={"raw": label("L1"), "reason": "r"})
    web.post(f"{path}/submit")
    r = web.post(
        f"{path}/bind", data={"raw": label("L2", gtin=GTIN2), "item_code": "A1"}
    )
    assert r.status_code == 409
    assert len(doc_of(repos, path).lines) == 1
    assert stock(repos, "冠亞暫存倉") == {(f"UNREG-{GTIN}", "L1"): 1}


# =============================================================== HTTP: HTML escaping

XSS = '"><img src=x onerror=alert(1)><script>alert(2)</script>'
XSS_NO_PARENS = '"><img src=x onerror=alert 1><script>alert 2</script>'  # a "(" would end a bracketed lot


def _is_inert(page: str) -> bool:
    return "<img src=x" not in page and "<script>alert" not in page


def test_scan_text_is_escaped_everywhere_it_is_echoed(web, repos, master, user):
    path = create(web)
    evil = f"(01){GTIN}(10){XSS_NO_PARENS}"
    for page in (
        scan_post(
            web, path, evil
        ).text,  # the bind panel (hidden inputs carry the raw text)
        web.get(path, params={"pending": evil}).text,
    ):
        assert _is_inert(page) and "&lt;img" in page
        assert 'value=""><img' not in page
    web.post(f"{path}/bind", data={"raw": evil, "item_code": "A1"})
    page = web.get(path).text
    assert _is_inert(page) and "&lt;script&gt;" in page
    web.post(f"{path}/submit")
    page = web.get("/warehouses/冠亞暫存倉").text
    assert _is_inert(page) and "&lt;img" in page


def test_reason_and_item_names_and_queries_are_escaped(web, repos, master):
    import_items(repos, [EcRow("E1", XSS, XSS, {})])
    path = create(web)
    r = web.post(
        f"{path}/unregistered",
        data={"raw": label("L1", gtin=GTIN2), "reason": XSS},
        follow_redirects=False,
    )
    assert r.status_code == 303
    page = web.get(path).text
    assert _is_inert(page) and "&lt;script&gt;" in page  # reason column
    panel = scan_post(
        web, path, label("L1")
    ).text  # new GTIN: bind panel lists master items
    found = web.get(path, params={"pending": label("L1"), "q": "E1"}).text
    assert _is_inert(panel) and _is_inert(found) and "&lt;img" in found
    echoed = web.get(path, params={"pending": label("L1"), "q": XSS}).text
    assert _is_inert(echoed)
    web.post(f"{path}/bind", data={"raw": label("L1"), "item_code": "E1"})
    web.post(f"{path}/submit")
    assert _is_inert(web.get(path).text) and _is_inert(
        web.get("/warehouses/冠亞暫存倉").text
    )
    # the rejected-reason page echoes the reason back into the form; also escaped
    p2 = create(web)
    bad = web.post(
        f"{p2}/unregistered",
        data={"raw": label("L7", gtin="01234567890128"), "reason": XSS + "字" * 500},
    )
    assert bad.status_code == 400 and _is_inert(bad.text)


def test_unknown_warehouse_name_is_escaped_on_the_404_page(web):
    for code in ("<script>alert(1)</script>", XSS):
        r = web.get("/warehouses/" + code.replace("/", "%2F"))
        assert (
            r.status_code == 404
            and "<script>alert" not in r.text
            and "<img src=x" not in r.text
        )


# =============================================================== HTTP: numbering, content pages


def test_two_quick_creates_get_two_numbers_and_the_index_lists_both(web, repos):
    a = web.post(
        "/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False
    )
    b = web.post(
        "/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False
    )
    assert (a.status_code, b.status_code) == (303, 303) and a.headers[
        "location"
    ] != b.headers["location"]
    page = web.get("/inbound").text
    assert "IN-0001" in page and "IN-0002" in page


def test_a_failed_create_shows_an_error_and_does_not_burn_a_number(web, repos):
    r = web.post("/inbound", data={"from_wh": "林口長庚", "to_wh": ""})
    assert r.status_code == 400 and re.search(r'class="error">[^<]*[一-鿿]', r.text)
    assert web.get(create(web)).text.count("IN-0001") >= 1


def test_pairing_notice_appears_only_for_a_non_paired_choice_and_survives_reload(
    web, repos
):
    plain = create(web, "冠亞倉", "")
    explicit = create(web, "冠亞倉", "冠亞暫存倉")
    other = create(web, "冠亞倉", "天誠寄存倉")
    assert "配對的倉庫不同" not in web.get(plain).text
    assert "配對的倉庫不同" not in web.get(explicit).text
    for _ in range(2):
        page = web.get(other).text
        assert (
            "配對的倉庫不同" in page and "天誠寄存倉" in page and "冠亞暫存倉" in page
        )
    assert [
        d.pairing_overridden
        for d in reversed(documents.list_documents(repos, "inbound"))
    ] == [False, False, True]


def test_warehouse_pages_list_lots_separately_and_show_negative_in_red(
    web, repos, bound_item, user
):
    path = create(web)
    for lot in ("L1", "L1", "L2"):
        scan_post(web, path, label(lot))
    web.post(f"{path}/submit")
    rows = [
        re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r)).strip()
        for r in re.findall(
            r"<tr>(.*?)</tr>", web.get("/warehouses/冠亞暫存倉").text, re.S
        )
    ]
    assert [r for r in rows if r.startswith("A1")] == [
        "A1 脊椎螺釘 L1 2",
        "A1 脊椎螺釘 L2 1",
    ]
    # negative: take 5 out of the warehouse by hand
    doc = documents.create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    inventory.post(
        repos,
        document=doc,
        specs=[
            inventory.MoveSpec(
                "A1", "L1", None, None, 5, ("冠亞暫存倉", None), ("林口長庚", None)
            )
        ],
        user=user,
    )
    page = web.get("/warehouses/冠亞暫存倉").text
    assert (
        '<td class="error">-3</td>' in page
        and web.get("/warehouses/冠亞暫存倉").status_code == 200
    )


def test_warehouse_index_links_each_company_warehouse_and_nothing_else(web):
    page = web.get("/warehouses").text
    links = re.findall(r'href="(/warehouses/[^"]+)"', page)
    assert (
        sorted(links)
        == sorted(
            [
                "/warehouses/%E5%86%A0%E4%BA%9E%E6%9A%AB%E5%AD%98%E5%80%89",
                "/warehouses/%E5%A4%A9%E8%AA%A0%E5%AF%84%E5%AD%98%E5%80%89",
            ]
        )
        or len(links) == 2
    )
    for bad in (
        "冠亞倉",
        "天誠倉",
        "林口長庚",
        "台北長庚",
        "基隆長庚",
        "已使用",
        "期初",
    ):
        assert web.get(f"/warehouses/{bad}").status_code == 404


# =============================================================== races (file-backed SQLite, one session per thread)


@pytest.fixture
def filedb(tmp_path):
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

    yield SimpleNamespace(maker=maker, client=client, user_id=user_id)
    engine.dispose()


def rendezvous(monkeypatch, cls, name, parties=2, only=None):
    """Make the first `parties` callers of cls.name meet right after it returns, so their reads overlap."""
    barrier = threading.Barrier(parties, timeout=15)
    lock, arrived, original = threading.Lock(), [0], getattr(cls, name)

    def wrapper(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if only is None or only(*args, **kwargs):
            with lock:
                arrived[0] += 1
                mine = arrived[0]
            if mine <= parties:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
        return result

    monkeypatch.setattr(cls, name, wrapper)


def run_in_threads(jobs):
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(job) for job in jobs]
        outcomes = []
        for f in futures:
            try:
                outcomes.append(f.result(timeout=60))
            except Exception as e:  # noqa: BLE001 - the exception type is the finding
                outcomes.append(e)
    return outcomes


def failures(outcomes):
    return [o for o in outcomes if isinstance(o, Exception)]


def test_two_overlapping_creates_get_different_numbers_and_no_crash(
    filedb, monkeypatch
):
    """Both requests read the same count before either inserts (the numbering race)."""
    rendezvous(monkeypatch, DocumentRepo, "next_seq")

    def create_one():
        with filedb.maker() as s:
            repos = Repositories(s)
            doc = documents.create_inbound(
                repos, "冠亞倉", None, s.get(User, filedb.user_id)
            )
            return doc.number

    outcomes = run_in_threads([create_one, create_one])
    assert not failures(outcomes), f"concurrent create crashed: {failures(outcomes)!r}"
    assert sorted(outcomes) == ["IN-0001", "IN-0002"]


def test_eight_simultaneous_creates_over_http_all_succeed_with_unique_numbers(filedb):
    clients = [filedb.client() for _ in range(8)]
    start = threading.Barrier(8, timeout=30)

    def go(c):
        def job():
            start.wait()
            return c.post(
                "/inbound",
                data={"from_wh": "冠亞倉", "to_wh": ""},
                follow_redirects=False,
            ).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert codes == [303] * 8, f"simultaneous creates gave {codes}"
    with filedb.maker() as s:
        numbers = [
            d.number for d in documents.list_documents(Repositories(s), "inbound")
        ]
    assert sorted(numbers) == [f"IN-{i:04d}" for i in range(1, 9)]


def test_simultaneous_submits_of_one_document_move_the_stock_exactly_once(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        bind_gtin(repos, GTIN, "A1", user)
        doc = documents.create_inbound(repos, "冠亞倉", None, user)
        for lot in ("L1", "L2", "L3"):
            documents.add_line(repos, doc, resolve_scan(repos, label(lot)))
        doc_id = doc.id
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(6, timeout=30)

    def go(c):
        def job():
            start.wait()
            return c.post(
                f"/inbound/{doc_id}/submit", follow_redirects=False
            ).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert 500 not in codes and not failures(codes), codes
    assert sorted(codes).count(303) == 1 and set(codes) <= {303, 409}, codes
    with filedb.maker() as s:
        repos = Repositories(s)
        assert stock(repos) == {("A1", "L1"): 1, ("A1", "L2"): 1, ("A1", "L3"): 1}
        assert stock(repos, "冠亞倉") == {
            ("A1", "L1"): -1,
            ("A1", "L2"): -1,
            ("A1", "L3"): -1,
        }
        assert len(ledger(s)) == 3


def test_simultaneous_submit_at_service_level_with_stale_copies(filedb, monkeypatch):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        bind_gtin(repos, GTIN, "A1", user)
        doc = documents.create_inbound(repos, "冠亞倉", None, user)
        documents.add_line(repos, doc, resolve_scan(repos, label("L1")))
        doc_id = doc.id
    rendezvous(
        monkeypatch, DocumentRepo, "get"
    )  # both load the draft before either submits

    def submit():
        with filedb.maker() as s:
            repos = Repositories(s)
            documents.submit_simple(
                repos,
                documents.get_document(repos, doc_id, "inbound"),
                s.get(User, filedb.user_id),
            )
            return "ok"

    outcomes = run_in_threads([submit, submit])
    assert outcomes.count("ok") == 1 and len(failures(outcomes)) == 1
    assert isinstance(failures(outcomes)[0], AlreadySubmitted), failures(outcomes)
    with filedb.maker() as s:
        assert stock(Repositories(s)) == {("A1", "L1"): 1}


def test_two_binds_of_the_same_gtin_to_the_same_item_do_not_crash(filedb, monkeypatch):
    rendezvous(
        monkeypatch, GtinRepo, "for_item"
    )  # both pass the "not bound yet" checks

    def bind():
        with filedb.maker() as s:
            bind_gtin(Repositories(s), GTIN, "A1", s.get(User, filedb.user_id))
            return "ok"

    outcomes = run_in_threads([bind, bind])
    assert not failures(outcomes), f"concurrent bind crashed: {failures(outcomes)!r}"
    with filedb.maker() as s:
        assert Repositories(s).gtins.get(GTIN).item_code == "A1"


@pytest.mark.parametrize(
    "jobs",
    [
        ((GTIN, "A1"), (GTIN, "A2")),  # same GTIN, two items
        ((GTIN, "A1"), (GTIN2, "A1")),  # same item, two GTINs
    ],
)
def test_conflicting_concurrent_binds_give_one_winner_and_a_clean_conflict(
    filedb, monkeypatch, jobs
):
    rendezvous(monkeypatch, GtinRepo, "for_item")

    def bind(gtin, code):
        def job():
            with filedb.maker() as s:
                bind_gtin(Repositories(s), gtin, code, s.get(User, filedb.user_id))
                return "ok"

        return job

    outcomes = run_in_threads([bind(*j) for j in jobs])
    assert outcomes.count("ok") == 1, outcomes
    (loser,) = failures(outcomes)
    assert isinstance(loser, GtinConflict), f"loser got {type(loser).__name__}: {loser}"


def test_two_binds_of_the_same_gtin_over_http_never_return_500(filedb, monkeypatch):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        d1 = documents.create_inbound(repos, "冠亞倉", None, user).id
        d2 = documents.create_inbound(repos, "冠亞倉", None, user).id
    rendezvous(monkeypatch, GtinRepo, "for_item")
    clients = [filedb.client(), filedb.client()]

    def go(c, doc_id, code):
        return lambda: c.post(
            f"/inbound/{doc_id}/bind", data={"raw": REAL_LABEL, "item_code": code}
        ).status_code

    for codes in (("A1", "A1"), ("A1", "A2")):
        outcomes = run_in_threads(
            [go(clients[0], d1, codes[0]), go(clients[1], d2, codes[1])]
        )
        assert not failures(outcomes) and 500 not in outcomes, f"{codes}: {outcomes}"
        with filedb.maker() as s:  # reset for the next pair
            s.execute(text("delete from document_lines"))
            s.execute(text("delete from gtin_bindings"))
            s.commit()
        monkeypatch.undo()
        rendezvous(monkeypatch, GtinRepo, "for_item")


def test_two_first_sightings_of_one_unlisted_gtin_do_not_crash(filedb, monkeypatch):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        ids = [
            documents.create_inbound(repos, "冠亞倉", None, user).id for _ in range(2)
        ]
    rendezvous(
        monkeypatch,
        ItemRepo,
        "get",
        only=lambda code, *a, **k: str(code).startswith("UNREG-"),
    )
    clients = [filedb.client(), filedb.client()]

    def go(c, doc_id):
        return lambda: c.post(
            f"/inbound/{doc_id}/unregistered",
            data={"raw": REAL_LABEL, "reason": "新品"},
            follow_redirects=False,
        ).status_code

    outcomes = run_in_threads([go(c, i) for c, i in zip(clients, ids)])
    assert outcomes == [303, 303], (
        f"two unlisted scans of the same GTIN gave {outcomes}"
    )
    with filedb.maker() as s:
        assert [i.code for i in Repositories(s).items.search("UNREG")] == [
            f"UNREG-{GTIN}"
        ]


def test_scans_into_one_document_from_two_devices_all_land(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        bind_gtin(repos, GTIN, "A1", user)
        doc_id = documents.create_inbound(repos, "冠亞倉", None, user).id
    clients = [filedb.client() for _ in range(4)]
    start = threading.Barrier(4, timeout=30)

    def go(c, n):
        def job():
            start.wait()
            return [
                c.post(
                    f"/inbound/{doc_id}/scan",
                    data={"raw": label(f"L{n}")},
                    follow_redirects=False,
                ).status_code
                for _ in range(5)
            ]

        return job

    outcomes = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    assert not failures(outcomes) and all(
        code == 303 for o in outcomes for code in o
    ), outcomes
    with filedb.maker() as s:
        assert (
            len(documents.get_document(Repositories(s), doc_id, "inbound").lines) == 20
        )


# =============================================================== re-verification after d6f3a26

CONTROL_CHARS = [
    chr(c) for c in list(range(0x00, 0x20)) + [0x7F] + list(range(0x80, 0xA0))
]
# whitespace / separators that are trimmed at the edges of a value; inside a value they are control chars too
INNER_CONTROL = [c for c in CONTROL_CHARS if c != "\x1d"]


@pytest.mark.parametrize("ch", INNER_CONTROL, ids=lambda c: f"U+{ord(c):04X}")
def test_a_control_character_inside_a_lot_is_refused_in_both_forms(ch):
    for raw in (
        f"(01){GTIN}(10)AB{ch}CD",
        f"(01){GTIN}(10)AB{ch}CD(17)271231",
        f"01{GTIN}10AB{ch}CD",
    ):
        with pytest.raises(GS1Error) as e:
            parse_gs1(raw)
        assert CJK.search(str(e.value))


@pytest.mark.parametrize(
    "ch",
    ["\x1d", "\n", "\r", "\t", " ", "\x0b", "\x0c", "\x1c", "\x1e", "\x1f", "\x85"],
)
def test_whitespace_style_characters_at_the_edges_of_a_scan_are_still_trimmed(ch):
    for raw in (
        f"{ch}(01){GTIN}(10)AB{ch}",
        f"{ch}01{GTIN}10AB{ch}",
        f"]C1{ch}(01){GTIN}(10)AB{ch}",
    ):
        try:
            data = parse_gs1(raw)
        except GS1Error:
            continue  # refusing a stray edge character is also acceptable; accepting must be exact
        assert (data.gtin, data.lot) == (GTIN, "AB")


def test_a_control_character_in_any_field_is_a_clean_gs1_error():
    for ch in INNER_CONTROL:
        for raw in (
            f"(01){GTIN[:7]}{ch}{GTIN[7:]}(10)A",
            f"(01){GTIN}(11)2602{ch}4(10)A",
            f"(01){GTIN}(17)26{ch}204",
            f"(01){GTIN}(10)A(30)1{ch}",
            f"(0{ch}1){GTIN}",
            f"(01){GTIN}{ch}(10)A",
        ):
            try:
                parse_gs1(raw)
            except GS1Error:
                pass


def test_fuzz_with_control_characters_never_stores_one_and_never_crashes():
    rng = random.Random(7)
    pool = CONTROL_CHARS + list("()AB 0123456789") + ["]C1", "01", "10", "17"]
    bases = [
        REAL_LABEL,
        "0104719886972191112602041025M145",
        f"(01){GTIN}(10)L1(17)271231(30)3",
    ]
    for _ in range(6000):
        chars = list(rng.choice(bases))
        for _ in range(rng.randint(1, 4)):
            pos = rng.randrange(len(chars) + 1)
            chars.insert(pos, rng.choice(pool))
        try:
            data = parse_gs1("".join(chars))
        except GS1Error:
            continue
        _assert_parse_invariants(data)
        assert not any(c in (data.lot or "") for c in CONTROL_CHARS), repr(data.lot)


@pytest.mark.parametrize("ch", INNER_CONTROL, ids=lambda c: f"U+{ord(c):04X}")
def test_a_control_character_inside_a_reason_is_a_400_and_stores_nothing(
    web, repos, master, ch
):
    path = create(web)
    r = web.post(
        f"{path}/unregistered", data={"raw": REAL_LABEL, "reason": f"bad{ch}reason"}
    )
    assert r.status_code == 400 and CJK.search(
        re.search(r'class="error">(.*?)<', r.text).group(1)
    )
    assert doc_of(repos, path).lines == [] and repos.items.get(f"UNREG-{GTIN}") is None


@pytest.mark.parametrize("ch", ["\x00", "\x1f", "\x7f", "\x85"])
def test_control_characters_in_the_service_reason_and_warehouse_names(
    repos, user, scan, ch
):
    doc = new_inbound(repos, user)
    with pytest.raises(InvalidInput):
        documents.add_line(repos, doc, scan("L1"), reason=f"a{ch}b")
    for supplier, company in (
        (f"冠亞倉{ch}", None),
        ("冠亞倉", f"冠亞暫存倉{ch}"),
        (ch, None),
    ):
        with pytest.raises(InvalidInput):
            documents.create_inbound(repos, supplier, company, user)
    with pytest.raises(NotFound):
        inventory.company_warehouse_content(repos, f"冠亞暫存倉{ch}")
    assert doc.lines == [] and len(documents.list_documents(repos, "inbound")) == 1


def test_control_characters_in_form_fields_and_paths_never_crash_the_pages(
    web, repos, master
):
    path = create(web)
    for ch in ("\x00", "\x1b", "\x7f", "\x85"):
        assert (
            web.post(
                "/inbound", data={"from_wh": f"冠亞倉{ch}", "to_wh": ""}
            ).status_code
            == 400
        )
        assert (
            web.post(
                "/inbound", data={"from_wh": "冠亞倉", "to_wh": f"天誠寄存倉{ch}"}
            ).status_code
            == 400
        )
        assert web.post(
            f"{path}/bind", data={"raw": REAL_LABEL, "item_code": f"A1{ch}"}
        ).status_code in (400, 404)
        assert web.post(f"{path}/lines/1/qty", data={"qty": f"1{ch}"}).status_code in (
            400,
            404,
        )
        assert (
            web.get(
                "/warehouses/"
                + __import__("urllib.parse").parse.quote(f"冠亞暫存倉{ch}")
            ).status_code
            == 404
        )
        assert (
            web.get(path, params={"q": f"脊{ch}椎", "pending": REAL_LABEL}).status_code
            == 200
        )
    assert (
        repos.gtins.get(GTIN) is None
        and len(documents.list_documents(repos, "inbound")) == 1
    )


def test_item_search_ignores_control_characters_in_the_query(web, repos, master):
    path = create(web)
    clean = web.get(path, params={"pending": REAL_LABEL, "q": "骨板"}).text
    dirty = web.get(path, params={"pending": REAL_LABEL, "q": "骨\x00板\x1b"}).text
    assert (
        'name="item_code" value="A2"' in clean
        and 'name="item_code" value="A2"' in dirty
    )
    assert 'value="A1"' not in dirty


# ---- the bind request honours the draft lock


def test_bind_and_add_line_on_a_submitted_document_binds_nothing(
    repos, user, master, scan
):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1", gtin=GTIN2), reason="r")
    documents.submit_simple(repos, doc, user)
    with pytest.raises(AlreadySubmitted):
        documents.bind_and_add_line(repos, doc, label("L2"), "A1", user)
    assert repos.gtins.get(GTIN) is None and repos.gtins.for_item("A1") is None
    assert len(doc.lines) == 1


def test_bind_and_add_line_binds_then_adds_and_a_conflict_adds_no_line(
    repos, user, master
):
    doc = new_inbound(repos, user)
    line = documents.bind_and_add_line(repos, doc, label("L1"), "A1", user)
    assert (line.item_code, line.lot, line.qty) == ("A1", "L1", 1)
    assert repos.gtins.get(GTIN).item_code == "A1"
    with pytest.raises(GtinConflict):
        documents.bind_and_add_line(
            repos, doc, label("L2"), "A2", user
        )  # GTIN already on A1
    with pytest.raises(GtinConflict):
        documents.bind_and_add_line(
            repos, doc, label("L2", gtin=GTIN2), "A1", user
        )  # A1 already has a GTIN
    with pytest.raises(NotFound):
        documents.bind_and_add_line(repos, doc, label("L2", gtin=GTIN2), "NOPE", user)
    with pytest.raises(GS1Error):
        documents.bind_and_add_line(repos, doc, "garbage", "A2", user)
    assert (
        len(doc.lines) == 1
        and repos.gtins.get(GTIN2) is None
        and repos.gtins.for_item("A2") is None
    )


def test_binding_the_same_pair_again_is_idempotent_and_adds_the_line(
    repos, user, master
):
    doc = new_inbound(repos, user)
    documents.bind_and_add_line(repos, doc, label("L1"), "A1", user)
    documents.bind_and_add_line(repos, doc, label("L2"), "A1", user)
    assert [ln.lot for ln in doc.lines] == ["L1", "L2"]


def test_bind_over_http_on_a_submitted_document_is_409_and_creates_no_binding(
    web, repos, master
):
    path = create(web)
    web.post(f"{path}/unregistered", data={"raw": label("L1"), "reason": "r"})
    web.post(f"{path}/submit")
    for gtin, code in ((GTIN2, "A1"), ("01234567890128", "A2")):
        r = web.post(
            f"{path}/bind", data={"raw": label("L2", gtin=gtin), "item_code": code}
        )
        assert r.status_code == 409 and CJK.search(
            re.search(r'class="error">(.*?)<', r.text).group(1)
        )
    assert repos.gtins.get(GTIN2) is None and repos.gtins.get("01234567890128") is None
    assert repos.gtins.for_item("A1") is None and repos.gtins.for_item("A2") is None
    assert len(doc_of(repos, path).lines) == 1
    assert stock(repos) == {(f"UNREG-{GTIN}", "L1"): 1}


def test_a_bind_after_a_concurrent_submit_binds_nothing_either(filedb, monkeypatch):
    """The page was a draft when loaded; the other tab submitted before the bind arrived."""
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        doc_id = documents.create_inbound(repos, "冠亞倉", None, user).id
        documents.add_line(
            repos,
            documents.get_document(repos, doc_id, "inbound"),
            resolve_scan(repos, label("L0", gtin=GTIN2)),
            reason="r",
        )
    c = filedb.client()
    assert (
        c.post(f"/inbound/{doc_id}/submit", follow_redirects=False).status_code == 303
    )
    r = c.post(
        f"/inbound/{doc_id}/bind",
        data={"raw": REAL_LABEL, "item_code": "A1"},
        follow_redirects=False,
    )
    assert r.status_code == 409
    with filedb.maker() as s:
        assert Repositories(s).gtins.get(GTIN) is None


# ---- raw scanner form versus bracket form (strict bracket parsing)


@pytest.mark.parametrize("lot", ["AB(C)D", "(X)", "L(1", "A(", "((", "AB(10)CD"])
def test_a_raw_scanner_lot_with_parentheses_is_still_accepted(lot):
    """The raw element string carries the lot verbatim; only the bracketed form has to forbid '('.

    GS1 character set 82 includes parentheses, so a real lot may contain them.
    """
    for raw in (
        f"01{GTIN}10{lot}",
        f"]C101{GTIN}10{lot}\r\n",
        f"01{GTIN}10{lot}\x1d17271231",
    ):
        data = parse_gs1(raw)
        assert data.lot == lot, raw


@pytest.mark.parametrize("lot", ["AB(C)D", "L(1", "A("])
def test_the_bracket_form_rejects_a_lot_with_an_opening_parenthesis(lot):
    with pytest.raises(GS1Error):
        parse_gs1(f"(01){GTIN}(10){lot}")


@pytest.mark.parametrize(
    "lot", ["AB)C", "A)", ")", "A-B/C.D", "ab cd", "012345678901234567890"]
)
def test_lots_without_an_opening_parenthesis_agree_in_both_forms(lot):
    assert parse_gs1(f"(01){GTIN}(10){lot}") == parse_gs1(f"01{GTIN}10{lot}")


@pytest.mark.parametrize(
    "raw",
    [
        f"abc(01){GTIN}",  # text before the first group
        f"(01){GTIN}(10)L1 junk (17)271231",  # junk is part of the lot value, which is allowed text
        f"(01){GTIN}x(10)L1",  # GTIN not 14 digits
        f"(01){GTIN}(10)L1(17)271231 (",  # dangling open bracket
        f"(01){GTIN}(10)L1(17)",
        f"(01){GTIN}()",
        f"(01){GTIN}(1 0)L1",
        f"( 01 ){GTIN}",
        f"(01){GTIN}(10)L1(a0)5",
    ],
)
def test_strict_bracket_reading_gives_data_or_a_clean_error(raw):
    try:
        data = parse_gs1(raw)
    except GS1Error:
        return
    assert data.gtin == GTIN  # only the "junk is part of the lot" case may succeed
    assert data.lot is not None and "junk" in data.lot


# ---- races after the fixes


def test_three_overlapping_creates_get_three_distinct_numbers(filedb, monkeypatch):
    rendezvous(monkeypatch, DocumentRepo, "next_seq", parties=3)

    def create_one():
        with filedb.maker() as s:
            return documents.create_inbound(
                Repositories(s), "冠亞倉", None, s.get(User, filedb.user_id)
            ).number

    outcomes = run_in_threads([create_one] * 3)
    assert not failures(outcomes), failures(outcomes)
    assert sorted(outcomes) == ["IN-0001", "IN-0002", "IN-0003"]


def test_sixteen_simultaneous_creates_over_http_all_succeed_with_unique_numbers(filedb):
    clients = [filedb.client() for _ in range(16)]
    start = threading.Barrier(16, timeout=60)

    def go(c):
        def job():
            start.wait()
            return c.post(
                "/inbound",
                data={"from_wh": "天誠倉", "to_wh": ""},
                follow_redirects=False,
            ).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert codes == [303] * 16, codes
    with filedb.maker() as s:
        docs = documents.list_documents(Repositories(s), "inbound")
    assert sorted(d.number for d in docs) == [f"IN-{i:04d}" for i in range(1, 17)]
    assert all(d.to_wh == "天誠寄存倉" and not d.pairing_overridden for d in docs)


def test_a_created_document_keeps_its_fields_after_a_numbering_retry(
    filedb, monkeypatch
):
    rendezvous(monkeypatch, DocumentRepo, "next_seq")

    def create_one(supplier, company):
        def job():
            with filedb.maker() as s:
                doc = documents.create_inbound(
                    Repositories(s), supplier, company, s.get(User, filedb.user_id)
                )
                return (
                    doc.number,
                    doc.from_wh,
                    doc.to_wh,
                    doc.pairing_overridden,
                    doc.created_by,
                )

        return job

    out = run_in_threads(
        [create_one("冠亞倉", None), create_one("天誠倉", "冠亞暫存倉")]
    )
    assert not failures(out), failures(out)
    by_supplier = {o[1]: o for o in out}
    assert by_supplier["冠亞倉"][2:] == ("冠亞暫存倉", False, filedb.user_id)
    assert by_supplier["天誠倉"][2:] == ("冠亞暫存倉", True, filedb.user_id)
    assert sorted(o[0] for o in out) == ["IN-0001", "IN-0002"]


def test_racing_binds_over_http_give_a_clean_result_and_exactly_one_binding(
    filedb, monkeypatch
):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        d1 = documents.create_inbound(repos, "冠亞倉", None, user).id
        d2 = documents.create_inbound(repos, "冠亞倉", None, user).id
    rendezvous(monkeypatch, GtinRepo, "for_item")
    c1, c2 = filedb.client(), filedb.client()

    def go(c, doc_id, code):
        return lambda: c.post(
            f"/inbound/{doc_id}/bind",
            data={"raw": REAL_LABEL, "item_code": code},
            follow_redirects=False,
        ).status_code

    codes = run_in_threads(
        [go(c1, d1, "A1"), go(c2, d2, "A2")]
    )  # same GTIN, two different items
    assert sorted(codes) == [303, 409], codes
    with filedb.maker() as s:
        repos = Repositories(s)
        binding = repos.gtins.get(GTIN)
        lines = {
            d: len(documents.get_document(repos, d, "inbound").lines) for d in (d1, d2)
        }
        assert sorted(lines.values()) == [0, 1]  # only the winner's document got a line
        assert [
            ln.item_code
            for d in (d1, d2)
            for ln in documents.get_document(repos, d, "inbound").lines
        ] == [binding.item_code]


def test_racing_binds_of_the_same_pair_over_http_both_succeed(filedb, monkeypatch):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        ids = [
            documents.create_inbound(repos, "冠亞倉", None, user).id for _ in range(2)
        ]
    rendezvous(monkeypatch, GtinRepo, "for_item")
    clients = [filedb.client(), filedb.client()]
    codes = run_in_threads(
        [
            (
                lambda c=c, i=i: c.post(
                    f"/inbound/{i}/bind",
                    data={"raw": REAL_LABEL, "item_code": "A1"},
                    follow_redirects=False,
                ).status_code
            )
            for c, i in zip(clients, ids)
        ]
    )
    assert codes == [303, 303], codes
    with filedb.maker() as s:
        repos = Repositories(s)
        assert [
            len(documents.get_document(repos, i, "inbound").lines) for i in ids
        ] == [1, 1]


def test_racing_first_sightings_leave_one_placeholder_and_both_lines(
    filedb, monkeypatch
):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        ids = [
            documents.create_inbound(repos, "冠亞倉", None, user).id for _ in range(2)
        ]
    rendezvous(
        monkeypatch,
        ItemRepo,
        "get",
        only=lambda code, *a, **k: str(code).startswith("UNREG-"),
    )
    clients = [filedb.client(), filedb.client()]
    codes = run_in_threads(
        [
            (
                lambda c=c, i=i: c.post(
                    f"/inbound/{i}/unregistered",
                    data={"raw": REAL_LABEL, "reason": "新品"},
                    follow_redirects=False,
                ).status_code
            )
            for c, i in zip(clients, ids)
        ]
    )
    assert codes == [303, 303], codes
    with filedb.maker() as s:
        repos = Repositories(s)
        assert [
            len(documents.get_document(repos, i, "inbound").lines) for i in ids
        ] == [1, 1]
        assert [i.code for i in repos.items.search("UNREG")] == [f"UNREG-{GTIN}"]
        assert [
            documents.get_document(repos, i, "inbound").lines[0].reason for i in ids
        ] == ["新品", "新品"]


# =============================================================== re-verification after 4ae2521 (reader choice)


@pytest.mark.parametrize("prefix", ["", "]C1", "]d2", "]Q3", "]e0", "]C1 ", "]C1\n"])
@pytest.mark.parametrize("lead", ["", " ", "\n", "\t \r\n", "\x1d"])
def test_bracket_reader_is_chosen_after_any_prefix_and_leading_whitespace(prefix, lead):
    data = parse_gs1(f"{lead}{prefix}{lead}(01){GTIN}(10)L1(17)271231")
    assert (data.gtin, data.lot, data.exp_date) == (GTIN, "L1", date(2027, 12, 31))


@pytest.mark.parametrize("prefix", ["", "]C1", "]d2", "]Q3"])
@pytest.mark.parametrize("lead", ["", " ", "\n", "\x1d"])
def test_raw_reader_is_chosen_after_any_prefix_and_leading_whitespace(prefix, lead):
    data = parse_gs1(f"{lead}{prefix}{lead}01{GTIN}10A(B)C\x1d17271231\r\n")
    assert (data.lot, data.exp_date) == ("A(B)C", date(2027, 12, 31))


@pytest.mark.parametrize(
    "lot",
    [
        ")AB",
        ")",
        "))",
        ")(",
        "(",
        "()",
        "A()",
        "AB(",
        "(AB",
        "A(01)B",
        "A(10)B",
        "(17)271231",
        "A)B(C",
        "((())",
    ],
)
def test_raw_lot_may_start_end_or_consist_of_brackets_in_any_order(lot):
    assert parse_gs1(f"01{GTIN}10{lot}").lot == lot  # lot last
    assert parse_gs1(f"]C101{GTIN}10{lot}\r\n").lot == lot
    d = parse_gs1(f"01{GTIN}10{lot}\x1d17271231")  # lot followed by another field
    assert (d.lot, d.exp_date) == (lot, date(2027, 12, 31))
    d = parse_gs1(
        f"01{GTIN}17271231" + f"10{lot}"
    )  # lot after a fixed field, no separator needed
    assert (d.lot, d.exp_date) == (lot, date(2027, 12, 31))


def test_a_lot_of_only_whitespace_after_brackets_is_still_an_empty_field():
    for raw in (f"01{GTIN}10 ", f"01{GTIN}10\x1d17271231", f"(01){GTIN}(10)  "):
        with pytest.raises(GS1Error):
            parse_gs1(raw)


@pytest.mark.parametrize(
    "raw",
    [
        f"01{GTIN}(10)L1",  # hybrid: raw start, bracket field
        f"(01){GTIN}10L1",  # hybrid: bracket start, raw field (the lot "10L1" has no group)
        f"abc(01){GTIN}",
        f"]C1]C1(01){GTIN}",
        f"]C1]C101{GTIN}",
        f"x01{GTIN}10L1",
        f"(01){GTIN}) (10)L1",
        f")(01){GTIN}",
        f"0(01){GTIN}",
    ],
)
def test_mixed_or_misplaced_forms_never_crash_and_never_invent_data(raw):
    try:
        data = parse_gs1(raw)
    except GS1Error:
        return
    _assert_parse_invariants(data)
    assert data.gtin == GTIN
    # anything accepted must have kept the text verbatim: the only legal hybrid is a lot that contains it
    assert data.lot is None or data.lot.startswith(("L1", "10L1", ") (10)L1"))


def test_raw_form_with_a_bracket_inside_a_lot_cannot_smuggle_other_fields():
    data = parse_gs1(
        f"01{GTIN}10A(17)271231"
    )  # looks like an expiry group but is part of the lot
    assert data.lot == "A(17)271231" and data.exp_date is None
    data = parse_gs1(f"01{GTIN}10A(30)5")
    assert data.lot == "A(30)5" and data.qty is None


def test_random_lots_round_trip_through_the_raw_form_and_agree_with_brackets_when_possible():
    rng = random.Random(82)
    charset = [
        c
        for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!\"%&'()*+,-./:;<=>?_"
    ]
    for _ in range(3000):
        lot = "".join(rng.choice(charset) for _ in range(rng.randint(1, 20))).strip()
        if not lot:
            continue
        expect_exp = rng.random() < 0.5
        raw = f"01{GTIN}10{lot}" + ("\x1d17271231" if expect_exp else "")
        data = parse_gs1(raw)
        assert data.lot == lot and (data.exp_date is not None) == expect_exp, raw
        if "(" not in lot:
            bracket = f"(01){GTIN}(10){lot}" + ("(17)271231" if expect_exp else "")
            assert parse_gs1(bracket) == data, bracket


def test_a_raw_lot_with_brackets_goes_through_the_whole_page_flow(web, repos, master):
    path = create(web)
    raw = "]C1" + f"01{GTIN}" + "10AB(C)D\x1d17271231\r\n"
    r = scan_post(web, path, raw)
    assert (
        r.status_code == 200 and "AB(C)D" in r.text
    )  # unbound: the panel shows the lot
    assert (
        web.post(
            f"{path}/bind", data={"raw": raw, "item_code": "A1"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert (
        scan_post(web, path, f"01{GTIN}10X)Y(Z").status_code == 303
    )  # bound now: added directly
    web.post(f"{path}/submit")
    assert stock(repos) == {("A1", "AB(C)D"): 1, ("A1", "X)Y(Z"): 1}
    page = web.get("/warehouses/冠亞暫存倉").text
    assert "AB(C)D" in page and "X)Y(Z" in page
