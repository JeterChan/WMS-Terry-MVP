# ruff: noqa: F811
"""Independent verification of ticket #12「批號追溯與換貨」 (spec #1, stories 24, 50, 51, 52; shared 1/2/3/7).

Maps to docs/test-plans/ticket-12.md. Service-level tests run on in-memory SQLite via the shared
`repos` fixture; HTTP tests go through TestClient; race tests use a migrated SQLite file with one
session per request. A test whose name starts with `test_defect_` asserts what the spec asks for and
is expected to FAIL while the defect it documents is open.
"""

import ast
import html
import inspect
import random
import re
from pathlib import Path
from urllib.parse import quote

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.autogenerate import compare_metadata
from sqlalchemy import event, select, text

from app.db import Base, make_engine
from app.models import Movement, User
from app.repositories import MovementRepo, Repositories
from app.services import (
    documents,
    inventory,
    loans,
    reconcile as reconcile_service,
    returns,
)
from app.services.catalog import EcRow, bind_gtin, import_items
from app.services.errors import (
    AlreadyReversed,
    AlreadySubmitted,
    EmptyDocument,
    InvalidInput,
    NotFound,
)
from app.web.templating import tray_url

from test_loan_races import filedb  # noqa: F401  (filedb is a fixture)
from test_return_races import clean, posts
from test_svc_loans import COMPANY, put_in_tray, stock_loose  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
CO1, CO2, SUP1, SUP2 = "冠亞暫存倉", "天誠寄存倉", "冠亞倉", "天誠倉"
H1, H2 = "林口長庚", "台北長庚"
USED, OPENING = "已使用", "期初"
GTIN_B = "04719886972208"


# --------------------------------------------------------------------------- helpers


@pytest.fixture
def two_items(repos, user, bound_item):
    import_items(repos, [EcRow("B2", "人工椎間盤", "", {})])
    bind_gtin(repos, GTIN_B, "B2", user)


def raw_move(repos, user, lot, frm, to, qty=1, item="A1", document_id=None, **dates):
    """A movement written straight into the ledger (for lot texts a GS1 scan could not carry)."""
    (row,) = repos.movements.add_many(
        [
            Movement(
                document_id=document_id,
                item_code=item,
                lot=lot,
                qty=qty,
                from_wh=frm[0],
                from_tray=frm[1],
                to_wh=to[0],
                to_tray=to[1],
                created_by=user.id,
                **dates,
            )
        ]
    )
    repos.commit()
    return row


def all_rows(repos):
    return list(repos.session.scalars(select(Movement).order_by(Movement.id)))


def replay(repos, lot=None):
    """Independent reference: plain Python over every movement row, {(item, warehouse, tray): qty} without zeros."""
    balances: dict[tuple, int] = {}
    for m in all_rows(repos):
        if lot is not None and m.lot != lot:
            continue
        balances[(m.item_code, m.from_wh, m.from_tray)] = (
            balances.get((m.item_code, m.from_wh, m.from_tray), 0) - m.qty
        )
        balances[(m.item_code, m.to_wh, m.to_tray)] = (
            balances.get((m.item_code, m.to_wh, m.to_tray), 0) + m.qty
        )
    return {k: v for k, v in balances.items() if v}


def current(trace):
    return {(c.item_code, c.warehouse, c.tray_no): c.qty for c in trace.current}


def sums_reference(repos, lot):
    """Second reference: the `sums` query of every warehouse and tray, summed over dates."""
    rows = all_rows(repos)
    places = {(m.from_wh, m.from_tray) for m in rows} | {
        (m.to_wh, m.to_tray) for m in rows
    }
    out = {}
    for wh, tray in places:
        for b in repos.movements.sums(warehouse=wh, tray=tray):
            if b.lot == lot:
                out[(b.item_code, wh, tray)] = (
                    out.get((b.item_code, wh, tray), 0) + b.qty
                )
    return {k: v for k, v in out.items() if v}


def inbound(repos, user, scan, lots, supplier=SUP1, **kw):
    doc = documents.create_inbound(repos, supplier, None, user)
    for lot in lots:
        documents.add_line(repos, doc, scan(lot, **kw))
    documents.submit_simple(repos, doc, user)
    return doc


def exchange(repos, user, scan, lots, company=CO1):
    doc = documents.create_exchange(repos, company, user)
    for lot in lots:
        documents.add_line(repos, doc, scan(lot))
    documents.submit_simple(repos, doc, user)
    return doc


def journey(repos, user, scan):
    """inbound -> baselines -> loan (prefill removed, loose addition, borrowed from S2) -> return (1 used) -> exchange."""
    inbound(repos, user, scan, ["J1", "J1", "J2"])
    put_in_tray(repos, user, scan, ["J1"], tray_no="S1")
    put_in_tray(repos, user, scan, ["J1"], tray_no="S2")
    loan = loans.start_loan(repos, CO1, H1, "S1", user)
    loans.remove_line(repos, loan.lines[0], "破損")
    loans.add_loan_scan(repos, loan, scan("J1"))
    loans.add_loan_scan(repos, loan, scan("J1"), source_tray="S2")
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    exchange(repos, user, scan, ["J1"])
    return loan, ret


@pytest.fixture
def made(repos, user, bound_item, scan):
    return journey(repos, user, scan)


@pytest.fixture
def shipped(repos, user, bound_item, scan):
    """Tray S1 = J1 x1 + J2 x1, loaned to 林口長庚 (two movements)."""
    put_in_tray(repos, user, scan, ["J1", "J2"], tray_no="S1")
    loan = loans.start_loan(repos, CO1, H1, "S1", user)
    loans.submit_loan(repos, loan, user)
    return loan


def tray_of(repos, wh, tray_no):
    return {
        (b.item_code, b.lot): b.qty for b in inventory.tray_content(repos, wh, tray_no)
    }


def cells(page, row_text=None):
    rows = re.findall(r"<tr>(.*?)</tr>", page, re.S)
    out = [
        [
            html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
        ]
        for r in rows
    ]
    return [r for r in out if r]


# =========================================================== AC1: lot trace across a full journey


def test_the_trace_follows_a_whole_journey_and_the_hand_computed_places_are_right(
    repos, user, made
):
    trace = inventory.trace_lot(repos, "J1")
    assert current(trace) == {
        (
            "A1",
            CO1,
            None,
        ): 1,  # loose: 2 inbound + 1 removed prefill - 1 loan addition - 1 exchanged
        ("A1", CO1, "S1"): 1,  # the unused piece came home
        ("A1", USED, None): 1,
        ("A1", SUP1, None): -1,  # 2 inbound out, 1 exchanged back
        ("A1", OPENING, None): -2,  # the two baselines
    }
    assert sum(current(trace).values()) == 0  # nothing created or lost
    kinds = [m.document.kind for m in trace.movements]
    assert kinds == [
        "inbound",
        "inbound",
        "baseline",
        "baseline",
        "loan",
        "loan",
        "loan",
        "return",
        "return",
        "exchange_out",
    ]
    assert [m.document.number for m in trace.movements][-1] == "EXC-0001"


def test_current_location_equals_every_independent_reference_over_the_journey(
    repos, user, made
):
    trace = inventory.trace_lot(repos, "J1")
    assert current(trace) == replay(repos, "J1") == sums_reference(repos, "J1")


def test_the_trace_is_oldest_first_and_stable_even_when_timestamps_tie(
    repos, user, made
):
    trace = inventory.trace_lot(repos, "J1")
    keys = [(m.created_at, m.id) for m in trace.movements]
    assert keys == sorted(keys)
    ids = [m.id for m in trace.movements]
    assert ids == sorted(ids)


def test_other_lots_never_leak_into_a_lot_trace(repos, user, made):
    assert {m.lot for m in inventory.trace_lot(repos, "J1").movements} == {"J1"}
    assert {m.lot for m in inventory.trace_lot(repos, "J2").movements} == {"J2"}


def test_the_trace_page_lists_the_same_movements_as_the_service(
    logged_in_client, repos, made
):
    page = logged_in_client.get("/lots", params={"lot": "J1"})
    assert page.status_code == 200
    table = cells(page.text)
    docs = [
        r[1]
        for r in table
        if re.fullmatch(r"(IN|BASE|OUT|RET|EXC)-\d{4}", r[1] if len(r) > 1 else "")
    ]
    assert docs == [
        m.document.number for m in inventory.trace_lot(repos, "J1").movements
    ]
    assert "Tester" in page.text  # the operator is shown


def test_trace_rows_show_taipei_time(logged_in_client, repos, user, bound_item):
    from datetime import datetime, timezone

    row = raw_move(repos, user, "TZ1", (SUP1, None), (CO1, None))
    row.created_at = datetime(
        2026, 12, 15, 23, 30, tzinfo=timezone.utc
    )  # 07:30 next day in Taipei
    repos.commit()
    page = logged_in_client.get("/lots", params={"lot": "TZ1"}).text
    assert "2026-12-16 07:30" in page


def test_a_movement_without_a_document_still_shows(
    logged_in_client, repos, user, bound_item
):
    raw_move(repos, user, "NODOC", (SUP1, None), (CO1, None))
    page = logged_in_client.get("/lots", params={"lot": "NODOC"})
    assert page.status_code == 200 and "目前位置" in page.text and "沖銷" in page.text


# ----------------------------------------------------------------- same lot under two items


def test_the_same_lot_under_two_items_is_traced_apart_and_reversed_apart(
    repos, user, two_items, scan
):
    inbound(repos, user, scan, ["SAME"])
    inbound(repos, user, scan, ["SAME"], gtin=GTIN_B)
    trace = inventory.trace_lot(repos, "SAME")
    assert current(trace) == {
        ("A1", CO1, None): 1,
        ("A1", SUP1, None): -1,
        ("B2", CO1, None): 1,
        ("B2", SUP1, None): -1,
    }
    assert {c.item_name for c in trace.current} == {"脊椎螺釘", "人工椎間盤"}
    b2 = next(m for m in trace.movements if m.item_code == "B2")
    inventory.reverse(repos, b2.id, user)
    after = current(inventory.trace_lot(repos, "SAME"))
    assert after == {("A1", CO1, None): 1, ("A1", SUP1, None): -1}
    assert (
        inventory.lot_qty(repos, CO1, "B2", "SAME") == 0
        and inventory.lot_qty(repos, CO1, "A1", "SAME") == 1
    )


def test_a_lot_with_two_dates_is_summed_per_place_not_split_by_date(
    repos, user, bound_item
):
    raw_move(repos, user, "D1", (OPENING, None), (CO1, "S1"), mfg_date=None)
    raw_move(repos, user, "D1", (CO1, "S1"), (H1, "S1"), exp_date=None)
    assert current(inventory.trace_lot(repos, "D1")) == {
        ("A1", OPENING, None): -1,
        ("A1", H1, "S1"): 1,
    }


# ----------------------------------------------------------------- lot text


EXACT = [
    "<script>alert(1)</script>",
    "a%2Fb",
    "a/b",
    "a#b",
    "a?b",
    "a b",
    "a  b",
    "批號一",
    "ＡＢＣ１２３",
    "a&amp;b",
    '"q\'q"',
    "%",
    "_",
    "a\\b",
    "a%",
    "L" * 50,
    "x;y=z+w",
    "../../etc",
]


@pytest.mark.parametrize("lot", EXACT)
def test_every_awkward_lot_text_is_found_exactly_and_its_links_round_trip(
    logged_in_client, repos, user, bound_item, lot
):
    first = raw_move(repos, user, lot, (SUP1, None), (CO1, "T/1 ?#"))
    r = logged_in_client.get("/lots?lot=" + quote(lot, safe=""))
    assert r.status_code == 200 and "目前位置" in r.text and "找不到" not in r.text, lot
    for tag in ("<script>alert", "<img"):
        assert tag not in r.text
    # the reverse form posts to the id only and comes back to the very same lot page
    back = logged_in_client.post(
        f"/movements/{first.id}/reverse", follow_redirects=False
    )
    assert back.status_code == 303 and back.headers["location"] == "/lots?lot=" + quote(
        lot, safe=""
    )
    again = logged_in_client.get(back.headers["location"])
    assert again.status_code == 200 and "已沖銷" in again.text
    # the tray link of the awkward tray keeps working
    link = tray_url(CO1, "T/1 ?#")
    assert logged_in_client.get(link).status_code == 200


def test_a_lot_is_matched_case_sensitively_and_not_by_prefix_or_wildcard(
    logged_in_client, repos, user, bound_item
):
    raw_move(repos, user, "Ab12", (SUP1, None), (CO1, None))
    for miss in ("ab12", "AB12", "Ab1", "Ab123", "Ab1_", "A%", "%b12", "b12"):
        r = logged_in_client.get("/lots", params={"lot": miss})
        assert r.status_code == 200 and "找不到" in r.text, miss
    assert "目前位置" in logged_in_client.get("/lots", params={"lot": "Ab12"}).text


def test_a_full_width_lot_is_not_the_ascii_lot(
    logged_in_client, repos, user, bound_item
):
    raw_move(repos, user, "ABC1", (SUP1, None), (CO1, None))
    assert (
        "找不到" in logged_in_client.get("/lots", params={"lot": "ＡＢＣ１"}).text
    )  # product question: IME users


def test_the_maximum_length_is_50_and_51_is_refused(
    logged_in_client, repos, user, bound_item
):
    raw_move(repos, user, "9" * 50, (SUP1, None), (CO1, None))
    assert "目前位置" in logged_in_client.get("/lots", params={"lot": "9" * 50}).text
    r = logged_in_client.get("/lots", params={"lot": "9" * 51})
    assert r.status_code == 400 and "50" in r.text
    assert inventory.clean_lot(" " + "9" * 50 + " ") == "9" * 50
    with pytest.raises(InvalidInput):
        inventory.clean_lot("9" * 51)


@pytest.mark.parametrize(
    "bad", ["   ", "\t", "　", "a\x00b", "a\x1fb", "a\x7fb", "a\x85b", "a b", "a b", "​﻿"]
)
def test_blank_and_control_lots_are_refused_with_400_and_chinese_text(
    logged_in_client, bad
):
    r = logged_in_client.get("/lots", params={"lot": bad})
    assert r.status_code == 400 and re.search(r'<p class="error">[^<]*批號', r.text), (
        repr(bad)
    )


def test_an_empty_lot_parameter_is_a_400_with_a_chinese_message_and_no_lot_parameter_is_the_search_form(
    logged_in_client,
):
    """Changed after verification: lot= (empty) is an input error like blank text; only a missing parameter is the landing form."""
    r = logged_in_client.get("/lots?lot=")
    assert r.status_code == 400 and re.search(r'<p class="error">[^<]*批號', r.text)
    r = logged_in_client.get("/lots")
    assert r.status_code == 200 and 'name="lot"' in r.text and 'class="error"' not in r.text


def test_zero_width_characters_in_a_typed_lot_are_dropped_before_matching(
    logged_in_client, repos, user, bound_item
):
    raw_move(repos, user, "ZW1", (SUP1, None), (CO1, None))
    assert "目前位置" in logged_in_client.get("/lots", params={"lot": "Z​W﻿1"}).text


def test_a_lot_with_hostile_text_is_escaped_in_the_search_box_and_every_message(
    logged_in_client,
):
    evil = '"><script>window.__x=1</script>'
    for lot in (evil, evil * 5):
        r = logged_in_client.get("/lots", params={"lot": lot})
        assert "<script>window.__x" not in r.text and "&lt;script&gt;" in r.text
        assert r.status_code in (200, 400)


RAW_QUERIES = [
    "lot=a&lot=b",
    "lot[]=a",
    "lot",
    "lot=%ED%A0%80",
    "lot=%FF%FE",
    "lot=%00",
    "lot=" + "a" * 20000,
    "lot=%E0%A4%A",
    "x=1",
    "lot=%25",
    "lot=%2525",
    "lot=a%0d%0ab",
    "lot=%C0%AF",
    "lot=" + "%E4%B8%AD" * 30,
    "lot=%e2%80%ae",
    "lot=1&lot=",
    "&&&",
    "lot=+",
    "lot=%2B",
]


@pytest.mark.parametrize("query", RAW_QUERIES)
def test_no_raw_query_string_ever_gives_a_server_error(
    logged_in_client, repos, user, bound_item, query
):
    raw_move(repos, user, "a", (SUP1, None), (CO1, None))
    r = logged_in_client.get("/lots?" + query)
    assert r.status_code < 500, query


def test_lot_pages_only_answer_get_for_search_and_post_for_reverse(
    logged_in_client, repos, user, bound_item
):
    row = raw_move(repos, user, "V1", (SUP1, None), (CO1, None))
    for method, path in (
        ("POST", "/lots"),
        ("PUT", "/lots"),
        ("DELETE", "/lots"),
        ("GET", f"/movements/{row.id}/reverse"),
        ("PUT", f"/movements/{row.id}/reverse"),
        ("DELETE", f"/movements/{row.id}/reverse"),
        ("PATCH", f"/movements/{row.id}/reverse"),
    ):
        assert (
            logged_in_client.request(method, path, follow_redirects=False).status_code
            == 405
        ), (method, path)
    assert len(all_rows(repos)) == 1


def test_viewing_a_lot_writes_nothing_but_the_activity_log(
    logged_in_client, session, repos, user, made
):
    statements: list[str] = []
    engine = session.get_bind()
    def spy(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", spy)
    try:
        logged_in_client.get("/lots", params={"lot": "J1"})
        logged_in_client.get("/lots", params={"lot": "nobody"})
        logged_in_client.get("/lots", params={"lot": "x" * 99})
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    writes = [
        s
        for s in statements
        if re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)", s, re.I)
    ]
    assert writes and all("activity_log" in s for s in writes), writes
    assert any(
        "movements" in s and s.lstrip().upper().startswith("SELECT") for s in statements
    )


def test_trace_lot_does_not_dirty_the_session(repos, user, made, session):
    inventory.trace_lot(repos, "J1")
    assert not session.new and not session.dirty and not session.deleted


def test_the_activity_log_records_the_lot_page_and_the_reversal(
    logged_in_client, repos, session, shipped
):
    first = all_rows(repos)[0]
    logged_in_client.get("/lots", params={"lot": "J1"})
    logged_in_client.post(f"/movements/{first.id}/reverse")
    logged_in_client.post(f"/movements/{first.id}/reverse")
    rows = session.execute(
        text(
            "select method, path, status_code from activity_log where path like '/lots%' or path like '/movements%'"
        )
    ).all()
    assert ("GET", "/lots", 200) in [tuple(r) for r in rows]
    assert [tuple(r)[2] for r in rows if r[1].startswith("/movements")] == [303, 409]


def test_a_big_lot_history_renders_without_an_error(
    logged_in_client, repos, user, bound_item
):
    repos.movements.add_many(
        [
            Movement(
                item_code="A1",
                lot="BIG",
                qty=1,
                from_wh=SUP1,
                to_wh=CO1,
                created_by=user.id,
            )
            for _ in range(1500)
        ]
    )
    repos.commit()
    r = logged_in_client.get("/lots", params={"lot": "BIG"})
    assert r.status_code == 200 and r.text.count("/reverse") == 1500
    assert "1500" in r.text  # the current quantity


# =========================================================== AC3: reversal of every kind of movement


def test_every_movement_of_a_full_journey_can_be_reversed_once_and_the_ledger_stays_balanced(
    repos, user, made
):
    originals = [m.id for m in all_rows(repos)]
    assert len(originals) >= 10
    for mid in originals:
        m = repos.movements.get(mid)
        before = replay(repos)
        r = inventory.reverse(repos, mid, user)
        assert (r.from_wh, r.from_tray, r.to_wh, r.to_tray) == (
            m.to_wh,
            m.to_tray,
            m.from_wh,
            m.from_tray,
        ), mid
        assert (r.item_code, r.lot, r.qty, r.mfg_date, r.exp_date, r.document_id) == (
            m.item_code,
            m.lot,
            m.qty,
            m.mfg_date,
            m.exp_date,
            m.document_id,
        )
        assert r.reverses_id == mid and r.created_by == user.id and r.id > mid
        after = replay(repos)
        moved = {
            k: after.get(k, 0) - before.get(k, 0) for k in set(after) | set(before)
        }
        assert {k: v for k, v in moved.items() if v} == {
            (m.item_code, m.to_wh, m.to_tray): -m.qty,
            (m.item_code, m.from_wh, m.from_tray): m.qty,
        }
        with pytest.raises(AlreadyReversed):
            inventory.reverse(repos, mid, user)
    assert replay(repos) == {}  # every movement undone: nothing anywhere
    assert current(inventory.trace_lot(repos, "J1")) == {}
    assert repos.movements.trays() == []
    for wh in (CO1, CO2, SUP1, H1, USED, OPENING):
        assert repos.movements.sums(warehouse=wh) == []


def test_the_originals_are_never_modified_by_a_reversal(repos, user, made):
    def snap():
        return [
            (
                m.id,
                m.item_code,
                m.lot,
                m.qty,
                m.from_wh,
                m.from_tray,
                m.to_wh,
                m.to_tray,
                m.reverses_id,
                m.document_id,
                m.created_by,
                m.created_at,
                m.mfg_date,
                m.exp_date,
            )
            for m in all_rows(repos)
        ]

    before = snap()
    for m in list(all_rows(repos))[:4]:
        inventory.reverse(repos, m.id, user)
    after = snap()
    assert after[: len(before)] == before and len(after) == len(before) + 4


def test_a_reversal_can_be_reversed_once_and_only_once_down_a_chain(
    repos, user, shipped
):
    first = all_rows(repos)[0]
    chain = [first]
    for _ in range(4):
        chain.append(inventory.reverse(repos, chain[-1].id, user))
    for link in chain[:-1]:
        with pytest.raises(AlreadyReversed):
            inventory.reverse(repos, link.id, user)
    # first -> R1 -> R2 -> R3 -> R4: an even number of reversals leaves the original effect in place
    trace = inventory.trace_lot(repos, "J1")
    assert current(trace) == replay(repos, "J1")
    assert trace.reversed_by == {a.id: b.id for a, b in zip(chain, chain[1:])}
    assert [m.reverses_id for m in trace.movements if m.reverses_id] == [
        a.id for a in chain[:-1]
    ]


def test_the_unique_index_is_the_backstop_and_reversal_of_reversal_does_not_collide(
    repos, user, shipped, session
):
    first = all_rows(repos)[0]
    r1 = inventory.reverse(repos, first.id, user)
    clone = Movement(
        item_code="A1",
        lot="J1",
        qty=1,
        from_wh=r1.from_wh,
        to_wh=r1.to_wh,
        reverses_id=first.id,
        created_by=user.id,
    )
    assert repos.movements.add_reversal(clone) is None
    session.rollback()
    inventory.reverse(repos, r1.id, user)
    assert (
        session.scalar(
            text("select count(*) from movements where reverses_id is not null")
        )
        == 2
    )


@pytest.mark.parametrize(
    "bad", [0, -1, 999999, 2**40, True, False, None, "1", 1.0, [1], {"id": 1}, object()]
)
def test_reverse_refuses_anything_that_is_not_an_existing_movement_and_writes_nothing(
    repos, user, shipped, bad
):
    n = len(all_rows(repos))
    with pytest.raises(NotFound):
        inventory.reverse(repos, bad, user)
    assert len(all_rows(repos)) == n


def test_reverse_accepts_the_movement_object_or_its_id(repos, user, shipped):
    a, b = all_rows(repos)[:2]
    assert inventory.reverse(repos, a, user).reverses_id == a.id
    assert inventory.reverse(repos, b.id, user).reverses_id == b.id


# ----------------------------------------------------------------- reversal effects on trays, loans, shortfall


def test_reversing_the_loan_puts_the_tray_back_so_it_can_be_loaned_again(
    repos, user, shipped
):
    loan_moves = [m for m in all_rows(repos) if m.document_id == shipped.id]
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): 1, ("A1", "J2"): 1}
    with pytest.raises(Exception) as e:
        loans.start_loan(repos, CO1, H1, "S1", user)  # still at the hospital
    assert "林口長庚" in str(e.value)
    for m in loan_moves:
        inventory.reverse(repos, m.id, user)
    assert tray_of(repos, H1, "S1") == {} and tray_of(repos, CO1, "S1") == {
        ("A1", "J1"): 1,
        ("A1", "J2"): 1,
    }
    again = loans.start_loan(repos, CO1, H2, "S1", user)  # no longer "at a hospital"
    assert sorted((ln.lot, ln.qty, ln.source) for ln in again.lines) == [
        ("J1", 1, "prefill"),
        ("J2", 1, "prefill"),
    ]
    assert [t.warehouse for t in repos.movements.trays("S1")] == [CO1]


def test_reversing_one_loan_movement_leaves_the_tray_split_and_the_prefill_shows_what_is_left(
    repos, user, shipped
):
    j2 = next(
        m for m in all_rows(repos) if m.document_id == shipped.id and m.lot == "J2"
    )
    inventory.reverse(repos, j2.id, user)
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): 1} and tray_of(
        repos, CO1, "S1"
    ) == {("A1", "J2"): 1}
    with pytest.raises(Exception):
        loans.start_loan(repos, CO1, H2, "S1", user)  # J1 is still out at the hospital


def test_the_shortfall_hint_follows_a_reversed_return_movement(repos, user, shipped):
    ret = returns.start_return(repos, shipped.id, user)
    returns.submit_return(repos, ret, user)  # nothing used: both lots home
    assert loans.shortfall(repos, CO1, "S1") == []
    back_j2 = next(
        m for m in all_rows(repos) if m.document_id == ret.id and m.lot == "J2"
    )
    inventory.reverse(repos, back_j2.id, user)  # the J2 piece did not really come back
    short = loans.shortfall(repos, CO1, "S1")
    assert [(b.lot, b.qty) for b in short] == [("J2", 1)]


def test_reversing_a_baseline_movement_changes_the_next_loans_prefill_and_the_shortfall(
    repos, user, bound_item, scan
):
    put_in_tray(repos, user, scan, ["J1", "J2"], tray_no="S1")
    first = loans.start_loan(repos, CO1, H1, "S1", user)
    loans.submit_loan(repos, first, user)
    ret = returns.start_return(repos, first.id, user)
    returns.submit_return(repos, ret, user)
    j2 = next(m for m in all_rows(repos) if m.document_id == ret.id and m.lot == "J2")
    inventory.reverse(repos, j2.id, user)
    with pytest.raises(Exception) as e:  # the hospital holds J2 again: the tray is "at the hospital"
        loans.start_loan(repos, CO1, H1, "S1", user)
    assert "林口長庚" in str(e.value)
    assert tray_of(repos, CO1, "S1") == {("A1", "J1"): 1}


def test_reversal_shows_in_reconcile_and_returns_to_equal_when_reversed_back(
    repos, user, bound_item, scan
):
    inbound(repos, user, scan, ["R1", "R1", "R2"])
    ec = lambda q: [EcRow("A1", "脊椎螺釘", "", {CO1: q})]  # noqa: E731
    assert reconcile_service.reconcile(repos, ec(3)) == []
    r1 = next(m for m in all_rows(repos) if m.lot == "R2")
    rev = inventory.reverse(repos, r1.id, user)
    assert [
        (d.ec_qty, d.poc_qty) for d in reconcile_service.reconcile(repos, ec(3))
    ] == [(3, 2)]
    assert reconcile_service.reconcile(repos, ec(2)) == []
    inventory.reverse(repos, rev.id, user)
    assert reconcile_service.reconcile(repos, ec(3)) == []


def test_reversing_a_move_inside_one_warehouse_changes_no_warehouse_total(
    repos, user, bound_item, scan
):
    put_in_tray(repos, user, scan, ["J1"], tray_no="S1")
    loan = loans.start_loan(repos, CO1, H1, "S1", user)
    loans.remove_line(repos, loan.lines[0], "破損")
    loans.add_loan_scan(repos, loan, scan("ZZ"))
    loans.submit_loan(repos, loan, user)
    removal = next(
        m for m in all_rows(repos) if m.document_id == loan.id and m.to_wh == CO1
    )
    def totals():
        return {
        (t.warehouse, t.item_code): t.qty
        for t in repos.movements.warehouse_item_totals([CO1, H1])
        }
    before = totals()
    inventory.reverse(repos, removal.id, user)
    assert totals() == before  # tray <-> loose in the same warehouse nets out


# ----------------------------------------------------------------- random journeys


@pytest.mark.parametrize("seed", range(6))
def test_reversing_a_random_subset_equals_the_ledger_without_that_subset(
    repos, user, two_items, scan, seed
):
    rng = random.Random(seed)
    tray_count = 0
    for step in range(14):
        item_kw = {"gtin": rng.choice(["04719886972191", GTIN_B])}
        lot = rng.choice(["Q1", "Q2", "Q3"])
        kind = rng.choice(["inbound", "baseline", "exchange"])
        if kind == "inbound":
            inbound(repos, user, scan, [lot] * rng.randint(1, 2), **item_kw)
        elif kind == "baseline":
            tray_count += 1
            doc = documents.create_baseline(
                repos, rng.choice([CO1, CO2]), f"T{tray_count}", user
            )
            documents.add_line(repos, doc, scan(lot, **item_kw))
            documents.submit_simple(repos, doc, user)
        else:
            doc = documents.create_exchange(repos, rng.choice([CO1, CO2]), user)
            documents.add_line(repos, doc, scan(lot, **item_kw))
            documents.submit_simple(repos, doc, user)
    originals = all_rows(repos)
    chosen = rng.sample(originals, len(originals) // 2)
    expected = {}
    for m in originals:
        if m in chosen:
            continue
        for key, sign in (
            ((m.item_code, m.from_wh, m.from_tray), -1),
            ((m.item_code, m.to_wh, m.to_tray), 1),
        ):
            expected[key] = expected.get(key, 0) + sign * m.qty
    for m in chosen:
        inventory.reverse(repos, m.id, user)
    for lot in ("Q1", "Q2", "Q3"):
        trace = inventory.trace_lot(repos, lot)
        assert current(trace) == replay(repos, lot) == sums_reference(repos, lot)
    total = {}
    for lot in ("Q1", "Q2", "Q3"):
        for k, v in current(inventory.trace_lot(repos, lot)).items():
            total[k] = total.get(k, 0) + v
    assert {k: v for k, v in total.items() if v} == {k: v for k, v in expected.items() if v}


# ----------------------------------------------------------------- inconsistencies found in dependent features


def test_defect_a_return_started_after_the_loan_was_reversed_must_not_offer_the_reversed_pieces(
    repos, user, shipped
):
    for m in [m for m in all_rows(repos) if m.document_id == shipped.id]:
        inventory.reverse(repos, m.id, user)
    assert tray_of(repos, H1, "S1") == {}  # nothing is at the hospital
    ret = returns.start_return(repos, shipped.id, user)
    assert [(ln.lot, ln.qty) for ln in ret.lines] == [], (
        "the return lists pieces that never reached the hospital"
    )


def test_defect_a_loan_whose_movements_were_reversed_and_reversed_back_is_not_delivered_twice(
    repos, user, shipped
):
    for m in [m for m in all_rows(repos) if m.document_id == shipped.id]:
        r = inventory.reverse(repos, m.id, user)
        inventory.reverse(
            repos, r.id, user
        )  # the reversal was a mistake too: the delivery stands
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): 1, ("A1", "J2"): 1}
    ret = returns.start_return(repos, shipped.id, user)
    assert sorted((ln.lot, ln.qty) for ln in ret.lines) == [("J1", 1), ("J2", 1)], [
        (ln.lot, ln.qty) for ln in ret.lines
    ]


def test_defect_the_replenishment_list_drops_a_consumption_that_was_reversed(
    repos, user, shipped
):
    ret = returns.start_return(repos, shipped.id, user)
    for line in ret.lines:
        returns.set_used(repos, line, line.qty)
    returns.submit_return(repos, ret, user)
    assert sorted(
        (lot, q) for _, _, lot, q in returns.replenishment_list(repos, ret)
    ) == [("J1", 1), ("J2", 1)]
    consumed = next(
        m
        for m in all_rows(repos)
        if m.document_id == ret.id and m.lot == "J2" and m.to_wh == USED
    )
    inventory.reverse(repos, consumed.id, user)
    assert sorted(
        (lot, q) for _, _, lot, q in returns.replenishment_list(repos, ret)
    ) == [("J1", 1)], "J2 was not consumed after all"


def test_a_draft_return_made_before_a_reversal_keeps_its_old_lines_and_the_ledger_goes_negative_not_wrong(
    repos, user, shipped
):
    """Observation: nothing links a draft to later corrections; the sums stay exactly the replay of the rows."""
    ret = returns.start_return(repos, shipped.id, user)
    for m in [m for m in all_rows(repos) if m.document_id == shipped.id]:
        inventory.reverse(repos, m.id, user)
    returns.submit_return(repos, ret, user)  # still allowed
    assert current(inventory.trace_lot(repos, "J1")) == replay(repos, "J1")
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): -1, ("A1", "J2"): -1}


def test_movements_exist_only_for_submitted_documents_so_drafts_cannot_be_reversed(
    logged_in_client, repos, user, bound_item, scan, session
):
    doc = documents.create_exchange(repos, CO1, user)
    documents.add_line(repos, doc, scan("DRAFT1"))
    assert all_rows(repos) == []
    assert "找不到" in logged_in_client.get("/lots", params={"lot": "DRAFT1"}).text
    assert (
        logged_in_client.post(
            "/movements/1/reverse", follow_redirects=False
        ).status_code
        == 404
    )
    documents.submit_simple(repos, doc, user)
    (m,) = all_rows(repos)
    assert (
        logged_in_client.post(
            f"/movements/{m.id}/reverse", follow_redirects=False
        ).status_code
        == 303
    )
    assert (
        doc.status == "submitted" and doc.lines[0].qty == 1
    )  # the document and its line are untouched


def test_a_reversal_keeps_the_original_document_link_so_the_trace_shows_which_document_it_corrects(
    logged_in_client, repos, shipped
):
    first = all_rows(repos)[0]
    r = inventory.reverse(
        repos, first.id, shipped.created_by and repos.users.get(shipped.created_by)
    )
    assert r.document_id == first.document_id
    page = logged_in_client.get("/lots", params={"lot": "J1"}).text
    assert (
        page.count("BASE-0001") == 2
        and f"沖銷 #{first.id}" in page
        and "已沖銷" in page
    )


# =========================================================== AC3 over HTTP: auth, CSRF, who may reverse


@pytest.fixture
def second_user(repos):
    from app.services.accounts import create_user

    return create_user(repos, "bob", "Bob", "pw2")


def test_anyone_logged_in_may_reverse_and_the_reversal_records_who_did_it(
    client, repos, user_with_password, second_user, bound_item, scan
):
    inbound(repos, second_user, scan, ["W1"])  # bob's movement
    first = all_rows(repos)[0]
    assert first.created_by == second_user.id
    client.post("/login", data={"username": "alice", "password": "pw"})
    assert (
        client.post(
            f"/movements/{first.id}/reverse", follow_redirects=False
        ).status_code
        == 303
    )
    rev = all_rows(repos)[-1]
    assert (
        rev.created_by == user_with_password.id
        and repos.movements.get(first.id).created_by == second_user.id
    )
    page = client.get("/lots", params={"lot": "W1"}).text
    assert "Alice" in page and "Bob" in page


def test_a_stale_cookie_after_logout_cannot_reverse(
    client, repos, user_with_password, bound_item, scan, user
):
    inbound(repos, user, scan, ["W2"])
    client.post("/login", data={"username": "alice", "password": "pw"})
    cookie = client.cookies.get("session")
    client.post("/logout")
    client.cookies.clear()
    client.cookies.set("session", cookie)
    r = client.post("/movements/1/reverse", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert len(all_rows(repos)) == 1


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "null",
        "https://testserver",
        "http://testserver:8000",
        "http://testserver.evil.example",
        "",
    ],
)
def test_reverse_refuses_foreign_origins_and_writes_nothing(
    logged_in_client, repos, shipped, origin
):
    n = len(all_rows(repos))
    r = logged_in_client.post(
        "/movements/1/reverse", headers={"Origin": origin}, follow_redirects=False
    )
    assert r.status_code == 403 and len(all_rows(repos)) == n


def test_reverse_without_origin_is_forbidden_and_same_origin_referer_is_enough(
    logged_in_client, repos, shipped
):
    logged_in_client.headers.pop("Origin")
    assert (
        logged_in_client.post(
            "/movements/1/reverse", follow_redirects=False
        ).status_code
        == 403
    )
    assert (
        logged_in_client.post(
            "/movements/1/reverse",
            headers={"Referer": "http://evil.example/x"},
            follow_redirects=False,
        ).status_code
        == 403
    )
    assert (
        logged_in_client.post(
            "/movements/1/reverse",
            headers={"Referer": "http://testserver/lots?lot=J1"},
            follow_redirects=False,
        ).status_code
        == 303
    )


def test_exchange_pages_and_lot_pages_close_to_visitors_and_post_checks_origin(
    client, repos, user, bound_item, scan
):
    for method, path in (
        ("GET", "/lots?lot=x"),
        ("GET", "/exchange"),
        ("POST", "/exchange"),
        ("GET", "/exchange/1"),
        ("POST", "/exchange/1/submit"),
        ("POST", "/movements/1/reverse"),
    ):
        r = client.request(method, path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", (
            method,
            path,
        )
    r = client.post(
        "/exchange",
        data={"from_wh": CO1},
        headers={"Origin": "http://evil.example"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert documents.list_documents(repos, "exchange_out") == []


def test_a_reversal_after_a_failed_reversal_still_works_and_the_409_page_is_a_real_page(
    logged_in_client, repos, shipped
):
    first = all_rows(repos)[0]
    assert (
        logged_in_client.post(
            f"/movements/{first.id}/reverse", follow_redirects=False
        ).status_code
        == 303
    )
    r = logged_in_client.post(f"/movements/{first.id}/reverse", follow_redirects=False)
    assert (
        r.status_code == 409
        and 'lang="zh-Hant"' in r.text
        and "已經沖銷" in r.text
        and "目前位置" in r.text
    )
    second = all_rows(repos)[1]
    assert (
        logged_in_client.post(
            f"/movements/{second.id}/reverse", follow_redirects=False
        ).status_code
        == 303
    )


def test_the_lot_page_offers_a_reverse_button_only_where_a_reversal_is_still_possible(
    logged_in_client, repos, shipped
):
    first = all_rows(repos)[0]
    inventory.reverse(repos, first.id, repos.users.get(first.created_by))
    page = logged_in_client.get("/lots", params={"lot": "J1"}).text
    assert f"/movements/{first.id}/reverse" not in page
    # J1 has: the reversed baseline move (no button), the loan move and the reversal itself (a button each)
    assert page.count("/reverse") == 2 and "已沖銷" in page


# =========================================================== AC2: exchange


def test_exchange_numbers_are_their_own_series_and_only_company_warehouses_are_accepted(
    repos, user
):
    documents.create_inbound(repos, SUP1, None, user)
    a, b = (
        documents.create_exchange(repos, CO1, user),
        documents.create_exchange(repos, CO2, user),
    )
    assert (a.number, a.to_wh, b.number, b.to_wh) == (
        "EXC-0001",
        SUP1,
        "EXC-0002",
        SUP2,
    )
    for bad in (
        SUP1,
        SUP2,
        H1,
        USED,
        OPENING,
        "x",
        "",
        " 冠亞暫存倉",
        "冠亞暫存倉 ",
        "冠亞暫存倉\n",
        "\x00",
        "冠亞暫存倉" * 50,
        None,
    ):
        with pytest.raises((InvalidInput, TypeError)):
            documents.create_exchange(repos, bad, user)
    assert {d.number for d in documents.list_documents(repos, "exchange_out")} == {"EXC-0001", "EXC-0002"}
    assert len(documents.list_documents(repos, "exchange_out")) == 2


def test_an_exchange_moves_loose_stock_only_and_never_touches_a_tray(
    repos, user, bound_item, scan
):
    inbound(repos, user, scan, ["E1"])
    put_in_tray(repos, user, scan, ["E1"], tray_no="S1")
    exchange(repos, user, scan, ["E1"])
    assert tray_of(repos, CO1, "S1") == {("A1", "E1"): 1}  # the tray keeps its piece
    assert {
        (b.lot, b.qty) for b in inventory.content(repos, CO1, None)
    } == set()  # loose piece went back
    m = all_rows(repos)[-1]
    assert (m.from_wh, m.from_tray, m.to_wh, m.to_tray) == (CO1, None, SUP1, None)


def test_exchanging_a_piece_that_sits_only_in_a_tray_is_allowed_and_leaves_loose_stock_negative(
    repos, user, bound_item, scan
):
    """Observation (product question): nothing checks that the exchanged piece is loose stock."""
    put_in_tray(repos, user, scan, ["E2"], tray_no="S1")
    exchange(repos, user, scan, ["E2"])
    assert {(b.lot, b.qty) for b in inventory.content(repos, CO1, None)} == {("E2", -1)}
    assert tray_of(repos, CO1, "S1") == {("A1", "E2"): 1}
    assert current(inventory.trace_lot(repos, "E2")) == replay(repos, "E2")


def test_exchanging_a_lot_that_is_in_the_other_company_warehouse_is_allowed(
    repos, user, bound_item, scan
):
    """Observation: the loan's wrong-source-warehouse refusal does not exist for exchanges."""
    inbound(repos, user, scan, ["E3"], supplier=SUP2)
    exchange(repos, user, scan, ["E3"], company=CO1)
    assert {(c.warehouse, c.qty) for c in inventory.trace_lot(repos, "E3").current} == {
        (CO1, -1),
        (CO2, 1),
        (SUP1, 1),
        (SUP2, -1),
    }


def test_an_exchange_has_no_expiry_check_so_a_piece_with_a_long_expiry_goes_back_too(
    repos, user, bound_item, scan
):
    """Observation (story 24 says 'can'): a far expiry date is not refused."""
    inbound(repos, user, scan, ["E4"], exp="351231")
    doc = documents.create_exchange(repos, CO1, user)
    documents.add_line(repos, doc, scan("E4", exp="351231"))
    documents.submit_simple(repos, doc, user)
    assert doc.status == "submitted"


def test_an_exchange_line_quantity_can_be_changed_while_draft_and_moves_that_many(
    repos, user, bound_item, scan
):
    inbound(repos, user, scan, ["E5"] * 5)
    doc = documents.create_exchange(repos, CO1, user)
    line = documents.add_line(repos, doc, scan("E5"))
    documents.set_qty(repos, line, 4)
    documents.submit_simple(repos, doc, user)
    assert {(b.lot, b.qty) for b in inventory.content(repos, CO1)} == {("E5", 1)}
    assert {(b.lot, b.qty) for b in inventory.content(repos, SUP1)} == {("E5", -1)}


def test_an_exchange_cannot_be_submitted_empty_twice_or_changed_afterwards(
    repos, user, bound_item, scan
):
    doc = documents.create_exchange(repos, CO1, user)
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, doc, user)
    line = documents.add_line(repos, doc, scan("E6"))
    documents.submit_simple(repos, doc, user)
    for act in (
        lambda: documents.submit_simple(repos, doc, user),
        lambda: documents.add_line(repos, doc, scan("E7")),
        lambda: documents.set_qty(repos, line, 3),
        lambda: documents.delete_line(repos, line),
    ):
        with pytest.raises(AlreadySubmitted):
            act()
    assert len(all_rows(repos)) == 1


def test_an_exchange_followed_by_a_new_inbound_balances_the_lot(
    repos, user, bound_item, scan
):
    inbound(repos, user, scan, ["E8"])
    exchange(repos, user, scan, ["E8"])
    inbound(repos, user, scan, ["E8-NEW"])
    assert (
        current(inventory.trace_lot(repos, "E8")) == {("A1", CO1, None): 0}
        or current(inventory.trace_lot(repos, "E8")) == {}
    )
    assert current(inventory.trace_lot(repos, "E8-NEW"))[("A1", CO1, None)] == 1


def test_exchange_after_reconcile_shows_the_company_difference_but_never_the_supplier_warehouse(
    repos, user, bound_item, scan
):
    inbound(repos, user, scan, ["E9", "E9"])
    exchange(repos, user, scan, ["E9"])
    diffs = reconcile_service.reconcile(
        repos, [EcRow("A1", "脊椎螺釘", "", {CO1: 2, SUP1: 99})]
    )
    assert [(d.warehouse, d.ec_qty, d.poc_qty) for d in diffs] == [(CO1, 2, 1)]


def test_exchange_http_flow_numbers_pages_and_errors(
    logged_in_client, repos, bound_item, scan
):
    r = logged_in_client.post(
        "/exchange", data={"from_wh": CO2}, follow_redirects=False
    )
    assert r.status_code == 303
    page = logged_in_client.get(r.headers["location"]).text
    assert "EXC-0001" in page and SUP2 in page and "草稿" in page
    listing = logged_in_client.get("/exchange").text
    assert "EXC-0001" in listing and "尚無換貨單" not in listing
    for bad in ({}, {"from_wh": H1}, {"from_wh": "<b>x</b>"}, {"from_wh": "a" * 5000}):
        r = logged_in_client.post("/exchange", data=bad)
        assert r.status_code == 400 and "<b>x</b>" not in r.text
    assert logged_in_client.get("/exchange/0").status_code == 422
    assert logged_in_client.get("/exchange/99999").status_code == 404
    doc = documents.create_inbound(repos, SUP1, None, repos.users.get(1))
    assert (
        logged_in_client.get(f"/exchange/{doc.id}").status_code == 404
    )  # an inbound is no exchange
    assert logged_in_client.post(f"/exchange/{doc.id}/submit").status_code == 404


def test_exchange_submit_over_http_twice_is_one_movement_and_a_409(
    logged_in_client, repos, bound_item, scan
):
    inbound(repos, repos.users.get(1), scan, ["H1X"])
    doc = documents.create_exchange(repos, CO1, repos.users.get(1))
    documents.add_line(repos, doc, scan("H1X"))
    assert (
        logged_in_client.post(
            f"/exchange/{doc.id}/submit", follow_redirects=False
        ).status_code
        == 303
    )
    r = logged_in_client.post(f"/exchange/{doc.id}/submit", follow_redirects=False)
    assert r.status_code == 409
    assert len([m for m in all_rows(repos) if m.document_id == doc.id]) == 1


def test_the_exchange_page_labels_are_chinese_and_the_nav_has_the_new_pages(
    logged_in_client,
):
    for path in ("/exchange", "/lots"):
        r = logged_in_client.get(path)
        assert (
            'lang="zh-Hant"' in r.text
            and "這裡不符合實際" in r.text
            and 'href="/lots"' in r.text
            and 'href="/exchange"' in r.text
        )
    assert (
        "<h1>換貨</h1>" in logged_in_client.get("/exchange").text
        and "<h1>批號查詢</h1>" in logged_in_client.get("/lots").text
    )


# =========================================================== races (file-backed SQLite, one session per request)




def first_movement_id(filedb, lot="L1"):
    with filedb.maker() as s:
        return s.scalars(
            select(Movement.id).where(Movement.lot == lot).order_by(Movement.id)
        ).first()


def reversal_pairs(filedb):
    with filedb.maker() as s:
        return sorted(
            (m.reverses_id, m.id)
            for m in s.scalars(
                select(Movement).where(Movement.reverses_id.is_not(None))
            )
        )


@pytest.mark.parametrize("attempt", range(3))
def test_a_reversal_and_a_reversal_of_it_raced_in_two_waves_each_write_exactly_one(
    filedb, attempt
):
    mid = first_movement_id(filedb)
    codes = posts(filedb, [("POST", f"/movements/{mid}/reverse", {})] * 6)
    clean(codes)
    assert sorted(codes) == [303] + [409] * 5
    ((_, rid),) = reversal_pairs(filedb)
    codes = posts(filedb, [("POST", f"/movements/{rid}/reverse", {})] * 6)
    clean(codes)
    assert sorted(codes) == [303] + [409] * 5
    assert len(reversal_pairs(filedb)) == 2


def test_reversals_racing_a_loan_submit_never_500_and_leave_the_ledger_equal_to_its_rows(
    filedb,
):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        loan = loans.start_loan(repos, COMPANY, "林口長庚", "S1", user)
        loan_id = loan.id
        base_ids = [m.id for m in repos.movements.by_lot("L1")]
    jobs = [("POST", f"/loans/{loan_id}/submit", {})] + [
        ("POST", f"/movements/{i}/reverse", {}) for i in base_ids
    ] * 2
    codes = posts(filedb, jobs)
    clean(codes)
    assert codes[0] in (303, 409)
    with filedb.maker() as s:
        repos = Repositories(s)
        rows = list(s.scalars(select(Movement)))
        reversed_ids = [m.reverses_id for m in rows if m.reverses_id]
        assert len(reversed_ids) == len(set(reversed_ids))  # never twice
        net = {}
        for m in rows:
            net[(m.from_wh, m.from_tray)] = net.get((m.from_wh, m.from_tray), 0) - m.qty
            net[(m.to_wh, m.to_tray)] = net.get((m.to_wh, m.to_tray), 0) + m.qty
        assert sum(net.values()) == 0
        assert current(inventory.trace_lot(repos, "L1")) == replay(repos, "L1")


def test_two_exchange_submits_of_one_draft_move_the_stock_once(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        from app.services.catalog import resolve_scan

        doc = documents.create_exchange(repos, CO1, user)
        documents.add_line(repos, doc, resolve_scan(repos, "(01)04719886972191(10)L1"))
        doc_id = doc.id
    codes = posts(filedb, [("POST", f"/exchange/{doc_id}/submit", {})] * 6)
    clean(codes)
    assert sorted(codes) == [303] + [409] * 5
    with filedb.maker() as s:
        assert (
            s.scalar(
                select(text("count(*)"))
                .select_from(Movement)
                .where(Movement.document_id == doc_id)
            )
            == 1
        )


def test_exchange_numbers_are_unique_when_forms_are_posted_at_once(filedb):
    codes = posts(
        filedb,
        [("POST", "/exchange", {"from_wh": CO1})] * 5
        + [("POST", "/exchange", {"from_wh": CO2})] * 5,
    )
    clean(codes)
    assert codes == [303] * 10
    with filedb.maker() as s:
        numbers = [
            d.number
            for d in documents.list_documents(Repositories(s), "exchange_out", 50)
        ]
    assert sorted(numbers) == [f"EXC-{i:04d}" for i in range(1, 11)]


# =========================================================== migration 0004


def alembic_cfg(url):
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def insert_movement(engine, mid, reverses=None):
    with engine.begin() as c:
        c.exec_driver_sql(
            "insert into movements (id, item_code, lot, qty, from_wh, to_wh, reverses_id, created_by, created_at)"
            f" values ({mid}, 'A1', 'L', 1, '冠亞倉', '冠亞暫存倉', {reverses if reverses else 'null'}, 1, '2026-12-15 00:00:00')"
        )


def seed_base(engine):
    with engine.begin() as c:
        c.exec_driver_sql(
            "insert into users (id, username, display_name, password_hash, session_version) values (1,'u','U','',0)"
        )
        c.exec_driver_sql(
            "insert into items (code, name, spec, registered) values ('A1','x','',1)"
        )


def test_migration_0004_adds_a_unique_index_and_downgrade_removes_it_keeping_every_row(
    tmp_path,
):
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = alembic_cfg(url)
    command.upgrade(cfg, "0003")
    engine = make_engine(url)
    seed_base(engine)
    insert_movement(engine, 1)
    insert_movement(engine, 2, reverses=1)
    insert_movement(
        engine, 3, reverses=1
    )  # a duplicate reversal written while no unique index existed
    with pytest.raises(Exception):
        command.upgrade(
            cfg, "head"
        )  # existing duplicates stop the migration: nothing is deleted or hidden
    with engine.connect() as c:
        assert c.exec_driver_sql("select count(*) from movements").scalar() == 3
        names = {r[1] for r in c.exec_driver_sql("pragma index_list(movements)")}
        assert "uq_movements_reverses_id" not in names
    with engine.begin() as c:
        c.exec_driver_sql("delete from movements where id = 3")
    command.upgrade(cfg, "head")
    with engine.connect() as c:
        idx = [
            r
            for r in c.exec_driver_sql("pragma index_list(movements)")
            if r[1] == "uq_movements_reverses_id"
        ]
        assert idx and idx[0][2] == 1  # unique
        assert c.exec_driver_sql("select count(*) from movements").scalar() == 2
    with pytest.raises(Exception):
        insert_movement(engine, 9, reverses=1)
    insert_movement(engine, 10)  # many NULL reverses_id are fine
    insert_movement(engine, 11)
    command.downgrade(cfg, "0003")
    with engine.connect() as c:
        assert "uq_movements_reverses_id" not in {
            r[1] for r in c.exec_driver_sql("pragma index_list(movements)")
        }
        assert c.exec_driver_sql("select count(*) from movements").scalar() == 4
        assert c.exec_driver_sql("select count(*) from warehouses").scalar() == 9
    command.upgrade(cfg, "head")
    engine.dispose()


def test_the_migrated_schema_has_no_drift_against_the_models_and_head_is_0004(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    command.upgrade(alembic_cfg(url), "head")
    engine = make_engine(url)
    with engine.connect() as c:
        assert (
            c.exec_driver_sql("select version_num from alembic_version").scalar()
            == "0004"
        )
        diff = compare_metadata(MigrationContext.configure(c), Base.metadata)
    engine.dispose()
    assert diff == [], diff


def test_create_all_and_the_migration_make_the_same_unique_index(tmp_path, session):
    assert any(
        i["name"] == "uq_movements_reverses_id" and i["unique"]
        for i in __import__("sqlalchemy")
        .inspect(session.get_bind())
        .get_indexes("movements")
    )


def test_the_seed_after_0004_is_unchanged(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    command.upgrade(alembic_cfg(url), "head")
    with make_engine(url).connect() as c:
        assert c.exec_driver_sql("select count(*) from warehouses").scalar() == 9


# =========================================================== Global constraints: append-only, layering, language


def test_the_movement_repository_still_has_no_way_to_change_or_remove_a_movement():
    public = {
        n
        for n, _ in inspect.getmembers(MovementRepo, inspect.isfunction)
        if not n.startswith("_")
    }
    assert public == {
        "add_many",
        "by_document",
        "get",
        "sums",
        "trays",
        "warehouse_item_totals",
        "by_lot",
        "reversals_of",
        "add_reversal",
    }
    for name in ("by_lot", "reversals_of"):
        src = inspect.getsource(getattr(MovementRepo, name))
        for forbidden in (
            "update(",
            "delete(",
            "insert(",
            ".merge(",
            ".add(",
            "flush",
            "commit",
        ):
            assert forbidden not in src, (name, forbidden)
    src = (APP / "repositories" / "movements.py").read_text()
    for forbidden in (
        "update(",
        "delete(",
        "insert(",
        ".merge(",
        "session.delete",
        "session.merge",
    ):
        assert forbidden not in src
    add_src = inspect.getsource(MovementRepo.add_reversal)
    assert (
        add_src.count(".add(") == 1
        and "delete" not in add_src
        and "update" not in add_src
    )


def test_reverse_never_assigns_to_an_existing_movement():
    tree = ast.parse(inspect.getsource(inventory.reverse))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                assert not isinstance(t, ast.Attribute), ast.dump(
                    t
                )  # no `original.x = ...`


@pytest.mark.parametrize("name", ["inventory.py", "documents.py"])
def test_services_still_do_not_import_sqlalchemy_or_touch_the_session(name):
    tree = ast.parse((APP / "services" / name).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("sqlalchemy"), node.module
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("sqlalchemy") for a in node.names)
        if isinstance(node, ast.Attribute) and node.attr == "session":
            raise AssertionError(f"{name} touches .session")


@pytest.mark.parametrize("name", ["lot_routes.py", "exchange_routes.py"])
def test_the_new_routes_call_services_only(name):
    src = (APP / "web" / name).read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "sqlalchemy"
        ):
            assert node.module == "sqlalchemy.orm" and [a.name for a in node.names] == [
                "Session"
            ]
    assert not re.search(
        r"repos\.(movements|documents|warehouses|items|users|gtins)\.", src
    )
    assert (
        "select(" not in src and ".execute(" not in src and "session.query" not in src
    )


def test_service_operations_of_the_new_code_take_repos_first():
    for fn in (
        inventory.trace_lot,
        inventory.lot_history,
        inventory.get_movement,
        inventory.reverse,
        documents.create_exchange,
        documents.paired_supplier,
    ):
        assert list(inspect.signature(fn).parameters)[0] == "repos", fn.__name__
    assert list(inspect.signature(inventory.clean_lot).parameters) == ["text"]
    assert (
        inspect.signature(inventory.reverse).return_annotation
        is not inspect.Signature.empty
    )


def test_reconcile_service_exposes_trace_lot_as_the_plan_lists_it():
    assert reconcile_service.trace_lot is inventory.trace_lot


def test_the_new_templates_are_all_traditional_chinese_without_english_labels():
    for path in (
        APP / "templates" / "lots.html",
        APP / "templates" / "exchange" / "index.html",
    ):
        text_only = re.sub(
            r"\{[{%#].*?[}%#]\}|<[^>]+>|&\w+;", " ", path.read_text(), flags=re.S
        )
        words = re.findall(r"[A-Za-z]{4,}", text_only)
        assert not words, (path.name, words)


def test_the_export_carries_reverses_id_so_the_researcher_can_see_corrections(
    logged_in_client, repos, shipped
):
    first = all_rows(repos)[0]
    inventory.reverse(repos, first.id, repos.users.get(first.created_by))
    names, rows = repos.export.rows("movements")
    col = names.index("reverses_id")
    assert [r[col] for r in rows if r[col]] == [first.id]


def test_a_second_user_can_see_both_the_movement_and_its_reversal_in_one_trace(
    repos, user, shipped
):
    first = all_rows(repos)[0]
    inventory.reverse(repos, first.id, user)
    trace = inventory.trace_lot(repos, "J1")
    assert (
        len(
            [
                m
                for m in trace.movements
                if m.id == first.id or m.reverses_id == first.id
            ]
        )
        == 2
    )


# =========================================================== re-verification after 4b2c9de: partial reversals


@pytest.fixture
def shipped3(repos, user, bound_item, scan):
    """Tray S1 = J1, J2, J3 (one piece each), loaned to 林口長庚 (three loan movements)."""
    put_in_tray(repos, user, scan, ["J1", "J2", "J3"], tray_no="S1")
    loan = loans.start_loan(repos, CO1, H1, "S1", user)
    loans.submit_loan(repos, loan, user)
    return loan


def loan_move(repos, loan, lot):
    return next(m for m in all_rows(repos) if m.document_id == loan.id and m.lot == lot)


def ret_lines(ret):
    return sorted((ln.lot, ln.qty) for ln in ret.lines)


def test_reversing_one_of_several_loan_lines_leaves_the_others_on_the_return(repos, user, shipped3):
    inventory.reverse(repos, loan_move(repos, shipped3, "J2").id, user)
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): 1, ("A1", "J3"): 1}
    ret = returns.start_return(repos, shipped3.id, user)
    assert ret_lines(ret) == [("J1", 1), ("J3", 1)]  # what is really at the hospital
    returns.set_used(repos, next(ln for ln in ret.lines if ln.lot == "J1"), 1)
    returns.submit_return(repos, ret, user)
    assert tray_of(repos, H1, "S1") == {}  # the hospital tray is empty, not negative
    assert tray_of(repos, CO1, "S1") == {("A1", "J2"): 1, ("A1", "J3"): 1}
    assert [(lot, q) for _, _, lot, q in returns.replenishment_list(repos, ret)] == [("J1", 1)]
    assert current(inventory.trace_lot(repos, "J2")) == replay(repos, "J2")


def test_reversing_one_of_two_movements_of_the_same_lot_in_a_loan_keeps_the_other_quantity(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["J1"], tray_no="S1")
    put_in_tray(repos, user, scan, ["J1"], tray_no="S2")
    loan = loans.start_loan(repos, CO1, H1, "S1", user)
    loans.add_loan_scan(repos, loan, scan("J1"))  # confirms the prefilled piece
    loans.add_loan_scan(repos, loan, scan("J1"), source_tray="S2")  # a borrowed piece
    loans.submit_loan(repos, loan, user)
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): 2}
    borrowed = next(m for m in all_rows(repos) if m.document_id == loan.id and m.from_tray == "S2")
    inventory.reverse(repos, borrowed.id, user)
    ret = returns.start_return(repos, loan.id, user)
    assert ret_lines(ret) == [("J1", 1)]
    returns.submit_return(repos, ret, user)
    assert tray_of(repos, H1, "S1") == {} and tray_of(repos, CO1, "S1") == {("A1", "J1"): 1}


def test_reversing_a_loan_movement_after_the_return_started_but_for_another_lot_does_not_change_other_lines(repos, user, shipped3):
    ret = returns.start_return(repos, shipped3.id, user)
    assert ret_lines(ret) == [("J1", 1), ("J2", 1), ("J3", 1)]
    inventory.reverse(repos, loan_move(repos, shipped3, "J3").id, user)
    assert ret_lines(ret) == [("J1", 1), ("J2", 1), ("J3", 1)]  # a draft is a snapshot (see the stale-draft tests)


def test_reversing_one_of_several_consumption_lines_removes_only_that_lot_from_the_replenishment_list(repos, user, shipped3):
    ret = returns.start_return(repos, shipped3.id, user)
    for line in ret.lines:
        returns.set_used(repos, line, 1)
    returns.submit_return(repos, ret, user)
    assert [(lot, q) for _, _, lot, q in returns.replenishment_list(repos, ret)] == [("J1", 1), ("J2", 1), ("J3", 1)]
    inventory.reverse(repos, next(m for m in all_rows(repos) if m.document_id == ret.id and m.lot == "J2").id, user)
    assert [(lot, q) for _, _, lot, q in returns.replenishment_list(repos, ret)] == [("J1", 1), ("J3", 1)]
    assert tray_of(repos, H1, "S1") == {("A1", "J2"): 1}  # the unconsumed piece is back at the hospital


def test_a_reversal_of_a_consumption_that_is_reversed_back_is_listed_again_and_never_twice(repos, user, shipped):
    ret = returns.start_return(repos, shipped.id, user)
    for line in ret.lines:
        returns.set_used(repos, line, 1)
    returns.submit_return(repos, ret, user)
    used = next(m for m in all_rows(repos) if m.document_id == ret.id and m.lot == "J2")
    r1 = inventory.reverse(repos, used.id, user)
    assert [lot for _, _, lot, _ in returns.replenishment_list(repos, ret)] == ["J1"]
    inventory.reverse(repos, r1.id, user)
    assert sorted((lot, q) for _, _, lot, q in returns.replenishment_list(repos, ret)) == [("J1", 1), ("J2", 1)]


def test_the_replenishment_list_equals_what_the_ledger_holds_in_used_for_every_reversal_pattern(repos, user, bound_item, scan):
    """Property: after any set of reversals of the return's own movements, the list per lot equals the net 已使用 stock."""
    checked = 0
    for seed in range(8):
        rng = random.Random(seed)
        tray = f"P{seed}"
        lots = [f"P{seed}L{i}" for i in range(4)]
        put_in_tray(repos, user, scan, [lot for lot in lots for _ in range(2)], tray_no=tray)
        loan = loans.start_loan(repos, CO1, H1, tray, user)
        loans.submit_loan(repos, loan, user)
        for m in [m for m in all_rows(repos) if m.document_id == loan.id]:
            if rng.random() < 0.3:
                inventory.reverse(repos, m.id, user)
        ret = returns.start_return(repos, loan.id, user)
        for line in ret.lines:
            returns.set_used(repos, line, rng.randint(0, line.qty))
        returns.submit_return(repos, ret, user) if ret.lines else None
        if not ret.lines:
            continue
        for m in [m for m in all_rows(repos) if m.document_id == ret.id]:
            if rng.random() < 0.4:
                inventory.reverse(repos, m.id, user)
        listed = {lot: q for _, _, lot, q in returns.replenishment_list(repos, ret)}
        in_used = {b.lot: b.qty for b in repos.movements.sums(warehouse=USED) if b.lot in lots}
        assert listed == {k: v for k, v in in_used.items() if v > 0}, seed
        checked += 1
    assert checked >= 5


def test_a_loan_with_every_line_reversed_cannot_be_returned_at_all(repos, user, shipped):
    for m in [m for m in all_rows(repos) if m.document_id == shipped.id]:
        inventory.reverse(repos, m.id, user)
    ret = returns.start_return(repos, shipped.id, user)
    assert ret.lines == []
    with pytest.raises(EmptyDocument):
        returns.submit_return(repos, ret, user)


# ----------------------------------------------------------------- stale drafts (judged in the plan)


def test_a_draft_return_made_before_the_loan_was_reversed_is_stale_and_cannot_be_replaced(repos, user, shipped):
    """Observation (medium-low): the draft keeps old lines, a loan takes one return only, so it cannot be redone."""
    ret = returns.start_return(repos, shipped.id, user)
    for m in [m for m in all_rows(repos) if m.document_id == shipped.id]:
        inventory.reverse(repos, m.id, user)
    with pytest.raises(Exception) as e:
        returns.start_return(repos, shipped.id, user)
    assert "已建立退回單" in str(e.value)
    assert ret_lines(ret) == [("J1", 1), ("J2", 1)]  # the old snapshot
    returns.submit_return(repos, ret, user)  # accepted, and the books go wrong in the open: negative at the hospital
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): -1, ("A1", "J2"): -1}
    assert current(inventory.trace_lot(repos, "J1")) == replay(repos, "J1")  # still visible, still reversible
    for m in [m for m in all_rows(repos) if m.document_id == ret.id]:
        inventory.reverse(repos, m.id, user)
    assert tray_of(repos, H1, "S1") == {}


def test_a_draft_loan_made_before_a_baseline_reversal_ships_a_piece_the_tray_no_longer_has(repos, user, bound_item, scan):
    """Observation: a draft loan is a snapshot of the tray too; the company tray goes negative, nothing is refused."""
    put_in_tray(repos, user, scan, ["J1", "J2"], tray_no="S1")
    loan = loans.start_loan(repos, CO1, H1, "S1", user)
    base = next(m for m in all_rows(repos) if m.lot == "J2")
    inventory.reverse(repos, base.id, user)
    loans.submit_loan(repos, loan, user)
    assert tray_of(repos, CO1, "S1") == {("A1", "J2"): -1}
    assert tray_of(repos, H1, "S1") == {("A1", "J1"): 1, ("A1", "J2"): 1}


# ----------------------------------------------------------------- readers: independent re-audit


def test_every_reader_of_movements_agrees_with_the_replay_after_arbitrary_reversals(repos, user, two_items, scan):
    """sums, trays, warehouse_item_totals, content, tray_content and the trace all equal a plain replay."""
    rng = random.Random(7)
    inbound(repos, user, scan, ["Z1", "Z1", "Z2"])
    inbound(repos, user, scan, ["Z1"], gtin=GTIN_B)
    put_in_tray(repos, user, scan, ["Z1", "Z2"], tray_no="T1")
    put_in_tray(repos, user, scan, ["Z1"], tray_no="T2", company=CO2)
    loan = loans.start_loan(repos, CO1, H1, "T1", user)
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    exchange(repos, user, scan, ["Z1"])
    for m in rng.sample(all_rows(repos), 9):
        inventory.reverse(repos, m.id, user)
    ref = replay(repos)  # {(item, wh, tray): qty}
    by_wh_item = {}
    for (item, wh, _tray), q in ref.items():
        by_wh_item[(wh, item)] = by_wh_item.get((wh, item), 0) + q
    totals = {(t.warehouse, t.item_code): t.qty for t in repos.movements.warehouse_item_totals([CO1, CO2, H1])}
    assert totals == {k: v for k, v in by_wh_item.items() if k[0] in (CO1, CO2, H1) and v}
    tray_ref = {}
    for (item, wh, tray), q in ref.items():
        if tray is not None:
            tray_ref[(wh, tray)] = tray_ref.get((wh, tray), 0) + q
    # `trays` nets per lot first and then sums, so compare only where every lot is non-negative
    for t in repos.movements.trays():
        assert t.qty == tray_ref[(t.warehouse, t.tray_no)] or any(q < 0 for (_, w, tr), q in ref.items() if (w, tr) == (t.warehouse, t.tray_no))
    for wh in (CO1, CO2, H1, SUP1, USED, OPENING):
        got = {}
        for b in repos.movements.sums(warehouse=wh):
            got[(b.item_code, b.lot)] = got.get((b.item_code, b.lot), 0) + b.qty
        want = {}
        for m in all_rows(repos):
            for key, sign, w in (((m.item_code, m.lot), -1, m.from_wh), ((m.item_code, m.lot), 1, m.to_wh)):
                if w == wh:
                    want[key] = want.get(key, 0) + sign * m.qty
        assert got == {k: v for k, v in want.items() if v}, wh
    for lot in ("Z1", "Z2"):
        assert current(inventory.trace_lot(repos, lot)) == replay(repos, lot)


def test_shortfall_and_open_loans_after_reversing_a_whole_loan_and_its_return(repos, user, shipped):
    ret = returns.start_return(repos, shipped.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    assert [d.number for d in loans.open_loans(repos)] == []
    for m in [m for m in all_rows(repos) if m.document_id in (shipped.id, ret.id)]:
        inventory.reverse(repos, m.id, user)
    assert [d.number for d in loans.open_loans(repos)] == []  # the loan still has its submitted return document
    assert loans.shortfall(repos, CO1, "S1") == []
    assert tray_of(repos, CO1, "S1") == {("A1", "J1"): 1, ("A1", "J2"): 1}


# ----------------------------------------------------------------- race: reversal vs return


def loan_and_draft_return(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        loan = loans.start_loan(repos, COMPANY, "林口長庚", "S1", user)
        loans.submit_loan(repos, loan, user)
        ret = returns.start_return(repos, loan.id, user)
        returns.set_used(repos, ret.lines[0], 1)
        loan_mid = next(m.id for m in repos.movements.by_document(loan.id))
        return loan.id, ret.id, loan_mid


def ledger_ok(filedb):
    with filedb.maker() as s:
        rows = list(s.scalars(select(Movement)))
        targets = [m.reverses_id for m in rows if m.reverses_id]
        assert len(targets) == len(set(targets))
        net = {}
        for m in rows:
            net[(m.from_wh, m.from_tray)] = net.get((m.from_wh, m.from_tray), 0) - m.qty
            net[(m.to_wh, m.to_tray)] = net.get((m.to_wh, m.to_tray), 0) + m.qty
        assert sum(net.values()) == 0
        return rows


@pytest.mark.parametrize("attempt", range(4))
def test_a_loan_reversal_racing_the_return_submit_never_500s_and_the_books_stay_a_valid_ledger(filedb, attempt):
    loan_id, ret_id, loan_mid = loan_and_draft_return(filedb)
    codes = posts(filedb, [("POST", f"/returns/{ret_id}/submit", {}), ("POST", f"/movements/{loan_mid}/reverse", {})] * 3)
    clean(codes)
    assert sorted(codes).count(303) >= 2 and set(codes) <= {303, 409}, codes
    rows = ledger_ok(filedb)
    assert len([m for m in rows if m.document_id == ret_id]) in (0, 2)  # the return is all or nothing
    with filedb.maker() as s:
        assert Repositories(s).documents.get(ret_id).status in ("draft", "submitted")


@pytest.mark.parametrize("attempt", range(3))
def test_a_consumption_reversal_racing_the_replenishment_list_and_a_second_reversal(filedb, attempt):
    loan_id, ret_id, loan_mid = loan_and_draft_return(filedb)
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        returns.submit_return(repos, repos.documents.get(ret_id), user)
        used_mid = next(m.id for m in repos.movements.by_document(ret_id) if m.to_wh == "已使用")
    codes = posts(
        filedb,
        [("POST", f"/movements/{used_mid}/reverse", {}), ("GET", f"/returns/{ret_id}/replenishment", None)] * 3,
    )
    clean(codes)
    assert sorted(codes) == [200] * 3 + [303] + [409] * 2, codes
    ledger_ok(filedb)
    with filedb.maker() as s:
        repos = Repositories(s)
        assert returns.replenishment_list(repos, repos.documents.get(ret_id)) == []


def test_a_reversal_racing_the_creation_of_the_return(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        loan = loans.start_loan(repos, COMPANY, "林口長庚", "S1", user)
        loans.submit_loan(repos, loan, user)
        loan_id, loan_mid = loan.id, next(m.id for m in repos.movements.by_document(loan.id))
    codes = posts(filedb, [("POST", "/returns", {"loan_id": str(loan_id)}), ("POST", f"/movements/{loan_mid}/reverse", {})] * 3)
    clean(codes)
    ledger_ok(filedb)
    with filedb.maker() as s:
        repos = Repositories(s)
        doc = repos.documents.return_for(loan_id)
        assert doc is not None
        lines = [(ln.lot, ln.qty) for ln in doc.lines]
        hospital = {b.lot: b.qty for b in inventory.tray_content(repos, "林口長庚", "S1")}
        # either the return was made before the reversal (stale snapshot, observation) or after (nothing offered)
        assert lines in ([("L1", 2)], [])
        assert hospital in ({"L1": 2}, {})
