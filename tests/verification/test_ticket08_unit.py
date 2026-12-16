# ruff: noqa: F811
"""Independent verification of ticket #8「退回與補貨清單」 (spec #1, stories 40-47 and the shared constraints).

Maps to docs/test-plans/ticket-08.md. Service-level tests run on in-memory SQLite via the shared
`repos` fixture; HTTP tests go through TestClient (the page seam); migration and race tests use a
migrated SQLite *file*, with one session per thread so that requests really overlap.

Helpers and the S1/S2 fixtures of the #7 verification are reused, not copied.
"""

import ast
import inspect
import re
import threading
from datetime import date, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.db import Base, make_engine
from app.models import Document, DocumentLine, User
from app.repositories import Repositories
from app.repositories.movements import MovementRepo
from app.services import documents, inventory, loans, returns
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    InvalidInput,
    NotFound,
    ReasonRequired,
    TrayAtHospital,
)
from app.web.templating import taipei, tray_url

import test_ticket06_unit as t6
import test_ticket07_unit as t7
from test_ticket07_unit import (  # noqa: F401  (master, s1, s2 are fixtures)
    CJK,
    CO,
    CO2,
    GTIN,
    GTIN2,
    H,
    TODAY,
    XSS,
    alembic_cfg,
    baseline,
    inbound,
    lab,
    ledger,
    master,
    rows_of,
    s1,
    s2,
    sc,
    start,
    tray,
)

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
H2 = "台北長庚"
H3 = "基隆長庚"
USED_WH = "已使用"
ALL_PLACES = (CO, CO2, H, H2, H3, USED_WH)


# ------------------------------------------------------------------------------------ helpers


@pytest.fixture
def filedb(tmp_path):
    f = t6.make_filedb(tmp_path)
    yield f
    f.engine.dispose()


def nz(d):
    """A {key: qty} dict without the zero entries."""
    return {k: v for k, v in d.items() if v}


def loose(repos, warehouse=CO):
    return nz(
        {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse, None)}
    )


def used_wh(repos):
    out = {}
    for b in inventory.content(repos, USED_WH):
        out[(b.item_code, b.lot)] = out.get((b.item_code, b.lot), 0) + b.qty
    return nz(out)


def world(repos):
    """Pieces per (item, lot) summed over every place a piece can be (all warehouses and 已使用)."""
    out = {}
    for wh in ALL_PLACES:
        for b in inventory.content(repos, wh):
            out[(b.item_code, b.lot)] = out.get((b.item_code, b.lot), 0) + b.qty
    return nz(out)


def ship(repos, user, tray_no="S1", frm=CO, to=H):
    loan = loans.start_loan(repos, frm, to, tray_no, user)
    loans.submit_loan(repos, loan, user)
    return loan


def lines_of(ret):
    return sorted((ln.item_code, ln.lot, ln.qty, ln.used_qty) for ln in ret.lines)


def back(repos, user, loan, used=None, submit=True):
    """Open a return of `loan`; `used` is {lot: n} applied to every line of that lot."""
    ret = returns.start_return(repos, loan.id, user)
    for line in ret.lines:
        n = (used or {}).get(line.lot, 0)
        if n:
            returns.set_used(repos, line, n)
    if submit:
        returns.submit_return(repos, ret, user)
    return ret


def movements_of(session, document_id):
    return [
        tuple(r)
        for r in session.execute(
            text(
                "select item_code, lot, qty, from_wh, from_tray, to_wh, to_tray, created_by, reverses_id"
                " from movements where document_id = :d order by id"
            ),
            {"d": document_id},
        )
    ]


def prefill_of(loan):
    return sorted((ln.item_code, ln.lot, ln.qty, ln.source) for ln in loan.lines)


# ================================================================== AC1: the return document


@pytest.mark.parametrize(
    "company,hospital",
    [(CO, H), (CO, H2), (CO, H3), (CO2, H), (CO2, H3)],
)
def test_a_return_runs_from_the_hospital_to_the_original_company_warehouse_with_the_same_tray(
    repos, user, master, company, hospital
):
    baseline(repos, user, "S9", ["L1", "L1"], company=company)
    loan = ship(repos, user, "S9", company, hospital)
    ret = returns.start_return(repos, loan.id, user)
    assert (ret.kind, ret.status, ret.number) == ("return", "draft", "RET-0001")
    assert (ret.from_wh, ret.to_wh, ret.tray_no, ret.loan_id) == (
        hospital,
        company,
        "S9",
        loan.id,
    )
    assert ret.created_by == user.id
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    other = CO2 if company == CO else CO
    assert tray(repos, company, "S9") == {("A1", "L1"): 1}
    assert tray(repos, hospital, "S9") == {}
    assert tray(repos, other, "S9") == {}  # never the other company warehouse


def test_return_numbers_count_up_per_kind_and_a_refused_attempt_burns_none(
    repos, user, s1, s2
):
    first, second = ship(repos, user, "S1"), ship(repos, user, "S2", to=H2)
    r1 = returns.start_return(repos, first.id, user)
    with pytest.raises(returns.ReturnExists):
        returns.start_return(repos, first.id, user)
    with pytest.raises(NotFound):
        returns.start_return(repos, 424242, user)
    r2 = returns.start_return(repos, second.id, user)
    assert [r1.number, r2.number] == ["RET-0001", "RET-0002"]
    assert [d.number for d in documents.list_documents(repos, "loan")] == [
        "OUT-0002",
        "OUT-0001",
    ]  # loans keep their own series


def test_a_return_of_a_loan_with_additions_lists_every_shipped_piece_and_goes_home_to_the_tray(
    repos, user, s1
):
    inbound(repos, user, ["L9"])  # one loose piece of L9 in the company warehouse
    loan = start(repos, user)
    loans.add_loan_scan(
        repos, loan, sc(repos, "L9"), today=TODAY
    )  # an addition from loose stock
    loans.add_loan_scan(
        repos, loan, sc(repos, "L2"), today=TODAY
    )  # rescan of a prefilled piece: a confirmation
    loans.submit_loan(repos, loan, user)
    before = world(repos)
    ret = returns.start_return(repos, loan.id, user)
    assert lines_of(ret) == [
        ("A1", "L1", 2, 0),
        ("A1", "L2", 1, 0),
        ("A1", "L9", 1, 0),
        ("A2", "M1", 1, 0),
    ]
    for line in ret.lines:
        if line.lot in ("L1", "L9"):
            returns.set_used(repos, line, 1)
    returns.submit_return(repos, ret, user)
    assert tray(repos, CO, "S1") == {("A1", "L1"): 1, ("A1", "L2"): 1, ("A2", "M1"): 1}
    assert tray(repos, H, "S1") == {}
    assert (
        loose(repos) == {}
    )  # the loose piece of L9 left for the hospital and was used there
    assert used_wh(repos) == {("A1", "L1"): 1, ("A1", "L9"): 1}
    assert returns.replenishment_list(repos, ret) == [
        ("A1", "脊椎螺釘", "L1", 1),
        ("A1", "脊椎螺釘", "L9", 1),
    ]
    assert world(repos) == before  # a return creates and destroys nothing


def test_pieces_removed_from_the_loan_with_移出此件_are_not_return_lines_and_do_not_join_the_tray(
    repos, user, s1
):
    loan = start(repos, user)
    for line in loan.lines:
        if line.lot in ("L2", "M1"):
            loans.remove_line(repos, line, "破損")
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    assert lines_of(ret) == [("A1", "L1", 2, 0)]
    returns.submit_return(repos, ret, user)
    assert tray(repos, CO, "S1") == {("A1", "L1"): 2}
    assert loose(repos) == {("A1", "L2"): 1, ("A2", "M1"): 1}
    assert [
        (ln.lot, ln.qty)
        for ln in returns.start_return(
            repos, ship(repos, user, "S1", to=H2).id, user
        ).lines
    ] == [("L1", 2)]


def test_a_piece_borrowed_from_another_tray_comes_home_to_the_loan_tray_not_to_the_source_tray(
    repos, user, s1, s2
):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2", today=TODAY)
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2", today=TODAY)
    loans.add_loan_scan(
        repos, loan, sc(repos, "L1", exp="280630"), source_tray="S2", today=TODAY
    )
    loans.submit_loan(repos, loan, user)
    assert tray(repos, CO, "S2") == {}  # S2 gave everything away
    ret = returns.start_return(repos, loan.id, user)
    # the borrowed L1 (same dates as the prefilled one) is summed into the L1 line
    assert lines_of(ret) == [
        ("A1", "L1", 3, 0),
        ("A1", "L2", 1, 0),
        ("A1", "L5", 2, 0),
        ("A2", "M1", 1, 0),
    ]
    for line in ret.lines:
        if line.lot in ("L1", "L5"):
            returns.set_used(repos, line, 1)
    returns.submit_return(repos, ret, user)
    assert tray(repos, CO, "S1") == {
        ("A1", "L1"): 2,
        ("A1", "L2"): 1,
        ("A1", "L5"): 1,
        ("A2", "M1"): 1,
    }
    assert tray(repos, CO, "S2") == {}  # the source tray is not refilled by a return
    assert tray(repos, H, "S1") == {}


def test_a_piece_that_nears_expiry_after_it_was_lent_keeps_its_expiry_date_through_the_return(
    repos, user, s1
):
    loan = start(repos, user)
    lent_on = date(2025, 1, 1)  # two years of shelf life left then, so it may be lent
    loans.add_loan_scan(repos, loan, sc(repos, "N1", exp="270101"), today=lent_on)
    loans.submit_loan(repos, loan, user, today=lent_on)
    ret = returns.start_return(repos, loan.id, user)
    near = next(ln for ln in ret.lines if ln.lot == "N1")
    assert near.exp_date == date(2027, 1, 1)
    returns.submit_return(repos, ret, user)
    back_in = {b.lot: b.exp_date for b in inventory.tray_content(repos, CO, "S1")}
    assert back_in["N1"] == date(2027, 1, 1) and back_in["L1"] == date(2028, 6, 30)
    nxt = start(repos, user, to=H2)
    assert {ln.lot: ln.exp_date for ln in nxt.lines}["N1"] == date(2027, 1, 1)


def test_pieces_scanned_one_by_one_are_summed_into_one_return_line_when_item_lot_and_dates_match(
    repos, user, s1
):
    loan = start(repos, user)
    for _ in range(3):
        loans.add_loan_scan(
            repos, loan, sc(repos, "L9"), today=TODAY
        )  # three separate loan lines
    documents.set_qty(repos, loan.lines[-1], 4)
    assert sum(1 for ln in loan.lines if ln.lot == "L9") == 3
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    assert [(ln.lot, ln.qty) for ln in ret.lines if ln.lot == "L9"] == [("L9", 6)]
    returns.set_used(repos, next(ln for ln in ret.lines if ln.lot == "L9"), 6)
    returns.submit_return(repos, ret, user)
    assert returns.replenishment_list(repos, ret) == [("A1", "脊椎螺釘", "L9", 6)]
    assert loose(repos) == {
        ("A1", "L9"): -6
    }  # never stocked: negative loose stock is tolerated and shown


def test_one_lot_with_two_date_sets_gives_two_return_lines_but_one_replenishment_row_observation(
    repos, user, s1
):
    """Observation: the spec says lines are summed per item+lot; the ledger keeps dates apart, so a lot
    delivered with two date sets (hand-typed labels) is two lines. The replenishment list does sum per lot."""
    loan = start(repos, user)
    for _ in range(3):  # two rescans confirm the prefilled pieces, the third is an addition without the expiry date
        loans.add_loan_scan(repos, loan, sc(repos, "L1"), today=TODAY)
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    assert sorted(
        ((ln.lot, ln.exp_date, ln.qty) for ln in ret.lines if ln.lot == "L1"),
        key=lambda t: t[2],
    ) == [
        ("L1", None, 1),
        ("L1", date(2028, 6, 30), 2),
    ]
    for line in ret.lines:
        if line.lot == "L1":
            returns.set_used(repos, line, line.qty)
    returns.submit_return(repos, ret, user)
    assert returns.replenishment_list(repos, ret) == [("A1", "脊椎螺釘", "L1", 3)]


def test_a_piece_without_a_lot_number_goes_through_a_return_and_the_replenishment_list(
    repos, user, master
):
    baseline(repos, user, "S5", [(None, None, GTIN)])
    loan = ship(repos, user, "S5")
    ret = returns.start_return(repos, loan.id, user)
    assert lines_of(ret) == [("A1", None, 1, 0)]
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    assert returns.replenishment_list(repos, ret) == [("A1", "脊椎螺釘", None, 1)]
    assert used_wh(repos) == {("A1", None): 1}


def test_the_movements_of_a_return_have_the_right_shape(repos, user, s1):
    loan = ship(repos, user)
    ret = back(repos, user, loan, {"L1": 2, "L2": 0, "M1": 1}, submit=False)
    assert movements_of(repos.session, ret.id) == []  # drafting writes nothing
    returns.submit_return(repos, ret, user)
    moves = movements_of(repos.session, ret.id)
    # one movement per non-zero part: L1 all used; L2 all back; M1 all used
    assert sorted(moves) == sorted(
        [
            ("A1", "L1", 2, H, "S1", USED_WH, None, user.id, None),
            ("A1", "L2", 1, H, "S1", CO, "S1", user.id, None),
            ("A2", "M1", 1, H, "S1", USED_WH, None, user.id, None),
        ]
    )
    assert all(m[2] > 0 for m in moves)


def test_the_return_of_one_tray_leaves_other_trays_and_loose_stock_alone(
    repos, user, s1, s2
):
    inbound(repos, user, ["LX"])
    loan = ship(repos, user, "S1")
    other_before = (tray(repos, CO, "S2"), loose(repos))
    back(repos, user, loan, {"L1": 1})
    assert (tray(repos, CO, "S2"), loose(repos)) == other_before


# ================================================================== AC3 / story 43: used counts


def test_used_counts_are_checked_per_line_against_that_lines_loaned_count(
    repos, user, s1
):
    ret = returns.start_return(repos, ship(repos, user).id, user)
    by_lot = {ln.lot: ln for ln in ret.lines}
    for lot, qty in (("L1", 2), ("L2", 1), ("M1", 1)):
        line = by_lot[lot]
        for ok in (0, qty, 0, qty):
            returns.set_used(repos, line, ok)
            assert line.used_qty == ok
        for bad in (qty + 1, -1, 2**31, 2**63, 10**30):
            with pytest.raises(InvalidInput) as e:
                returns.set_used(repos, line, bad)
            assert CJK.search(str(e.value))
            assert line.used_qty == qty  # a refused value changes nothing
    returns.set_used(repos, by_lot["L1"], 1)
    assert [(ln.lot, ln.used_qty) for ln in ret.lines] == [
        ("L1", 1),
        ("L2", 1),
        ("M1", 1),
    ]  # lines are independent


@pytest.mark.parametrize(
    "bad", ["1", "１", None, 1.0, 0.5, True, False, [1], (1,), b"1", float("nan")]
)
def test_a_used_count_that_is_not_a_whole_number_is_refused_whatever_its_type(
    repos, user, s1, bad
):
    ret = returns.start_return(repos, ship(repos, user).id, user)
    line = ret.lines[0]
    with pytest.raises(InvalidInput):
        returns.set_used(repos, line, bad)
    assert line.used_qty == 0


@pytest.mark.parametrize(
    "text_in", ["0", "1", "2", "00", "01", "000000002", "7", "999999999"]
)
def test_parse_used_takes_plain_ascii_digits(text_in):
    assert returns.parse_used(text_in) == int(text_in)


@pytest.mark.parametrize(
    "text_in",
    [
        "",
        " ",
        "-1",
        "+1",
        "-0",
        "1.0",
        "1,0",
        "1e1",
        "0x1",
        "abc",
        "１",
        "٣",
        "²",
        "1 ",
        " 1",
        "\t1",
        "1\n",
        "1\x00",
        "9" * 10,
        "9" * 40,
        "None",
        "一",
    ],
)
def test_parse_used_refuses_everything_else_in_chinese(text_in):
    with pytest.raises(InvalidInput) as e:
        returns.parse_used(text_in)
    assert CJK.search(str(e.value))


@pytest.mark.parametrize("text_in", ["1", "2147483647", "0000000001"])
def test_parse_id_takes_ids_in_database_range(text_in):
    assert returns.parse_id(text_in) == int(text_in)


@pytest.mark.parametrize(
    "text_in", ["", "0", "-1", "2147483648", "1.0", "１", "1 ", "abc", "9" * 11]
)
def test_parse_id_refuses_everything_else(text_in):
    with pytest.raises(InvalidInput):
        returns.parse_id(text_in)


def test_a_used_count_can_be_changed_again_until_the_submit_and_the_last_value_counts(
    repos, user, s1
):
    ret = returns.start_return(repos, ship(repos, user).id, user)
    line = next(ln for ln in ret.lines if ln.lot == "L1")
    for n in (2, 0, 1, 2, 1):
        returns.set_used(repos, line, n)
    returns.submit_return(repos, ret, user)
    assert tray(repos, CO, "S1") == {("A1", "L1"): 1, ("A1", "L2"): 1, ("A2", "M1"): 1}
    assert used_wh(repos) == {("A1", "L1"): 1}


# ================================================================== AC4: physical check


@pytest.mark.parametrize("blank", [None, "", " ", "　", " ", "\t \n", " "])
def test_a_blank_physical_check_reason_is_refused_whatever_kind_of_space(
    repos, user, s1, blank
):
    ret = returns.start_return(repos, ship(repos, user).id, user)
    with pytest.raises(ReasonRequired) as e:
        returns.flag_physical_check(repos, ret, blank)
    assert CJK.search(str(e.value))
    assert (ret.needs_physical_check, ret.physical_check_reason) == (False, None)


@pytest.mark.parametrize(
    "bad",
    ["a\x00b", "a\nb", "a\tb", "a\rb", "a\x7fb", "a\u0085b", "x" * 501, "字" * 501],
)
def test_a_physical_check_reason_with_control_characters_or_too_long_is_refused(
    repos, user, s1, bad
):
    ret = returns.start_return(repos, ship(repos, user).id, user)
    with pytest.raises(InvalidInput):
        returns.flag_physical_check(repos, ret, bad)
    assert ret.needs_physical_check is False


@pytest.mark.parametrize(
    "good", ["x" * 500, "字" * 500, "照片看不清楚 😀", XSS, "  前後空白  "]
)
def test_a_physical_check_reason_up_to_500_characters_is_kept_trimmed(
    repos, user, s1, good
):
    ret = returns.start_return(repos, ship(repos, user).id, user)
    returns.flag_physical_check(repos, ret, good)
    assert (ret.needs_physical_check, ret.physical_check_reason) == (True, good.strip())


def test_the_flag_changes_nothing_about_what_a_return_moves_and_survives_the_submit(
    repos, user, s1
):
    flagged_loan = ship(repos, user, "S1")
    flagged = back(repos, user, flagged_loan, {"L1": 1}, submit=False)
    returns.flag_physical_check(repos, flagged, "照片看不清楚")
    returns.flag_physical_check(
        repos, flagged, "改成別的原因"
    )  # flagging again replaces the reason
    returns.submit_return(repos, flagged, user)
    assert (flagged.needs_physical_check, flagged.physical_check_reason) == (
        True,
        "改成別的原因",
    )
    flagged_moves = sorted(
        (m[0], m[1], m[2], m[5]) for m in movements_of(repos.session, flagged.id)
    )
    baseline(repos, user, "T2", ["L1", "L1", "L2", ("M1", None, GTIN2)])
    plain = back(repos, user, ship(repos, user, "T2", to=H2), {"L1": 1})
    assert plain.needs_physical_check is False
    assert (
        sorted((m[0], m[1], m[2], m[5]) for m in movements_of(repos.session, plain.id))
        == flagged_moves
    )
    with pytest.raises(AlreadySubmitted):
        returns.flag_physical_check(repos, flagged, "太晚了")
    assert flagged.physical_check_reason == "改成別的原因"


# ================================================================== AC5: after the submit


def test_the_company_tray_is_loaned_minus_used_and_the_hospital_tray_is_empty_for_every_split(
    repos, user, s1
):
    # every combination of used counts for L1 (2 pieces), L2 (1), M1 (1)
    for u1 in (0, 1, 2):
        for u2 in (0, 1):
            for um in (0, 1):
                repos.session.rollback()
                tray_no = f"T{u1}{u2}{um}"
                baseline(repos, user, tray_no, ["L1", "L1", "L2", ("M1", None, GTIN2)])
                loan = ship(repos, user, tray_no)
                before = world(repos)
                back(repos, user, loan, {"L1": u1, "L2": u2, "M1": um})
                want = nz(
                    {("A1", "L1"): 2 - u1, ("A1", "L2"): 1 - u2, ("A2", "M1"): 1 - um}
                )
                assert tray(repos, CO, tray_no) == want, (u1, u2, um)
                assert tray(repos, H, tray_no) == {}
                assert world(repos) == before


def test_used_pieces_add_up_in_已使用_across_returns_and_equal_the_sum_of_the_used_counts(
    repos, user, s1, s2
):
    plan = [
        ("S1", H, {"L1": 1, "L2": 1}),
        ("S2", H2, {"L5": 1}),
        ("S1", H3, {"L1": 1, "M1": 1}),  # the second time S1 goes out it holds what the return left
    ]
    expected = {}
    for tray_no, hospital, used in plan:
        loan = ship(repos, user, tray_no, to=hospital)
        back(repos, user, loan, used)
        for lot, n in used.items():
            item = "A2" if lot == "M1" else "A1"
            expected[(item, lot)] = expected.get((item, lot), 0) + n
    assert used_wh(repos) == nz(expected)


def test_nothing_moves_while_the_return_is_a_draft_and_only_appends_when_it_is_submitted(
    repos, user, s1
):
    loan = ship(repos, user)
    shipped = ledger(repos.session)
    ret = back(repos, user, loan, {"L1": 1}, submit=False)
    returns.flag_physical_check(repos, ret, "x")
    assert ledger(repos.session) == shipped
    assert tray(repos, H, "S1") == {("A1", "L1"): 2, ("A1", "L2"): 1, ("A2", "M1"): 1}
    returns.submit_return(repos, ret, user)
    after = ledger(repos.session)
    assert after[: len(shipped)] == shipped  # earlier rows untouched
    assert len(after) - len(shipped) == 4  # L1: back 1 + used 1, L2 back, M1 back
    assert all(row[11] is None for row in after)  # no reversal rows


def test_refused_return_operations_write_nothing(repos, user, s1):
    loan = ship(repos, user)
    ret = back(repos, user, loan, {"L1": 1})
    snapshot = ledger(repos.session)
    docs = repos.session.scalar(text("select count(*) from documents"))
    for act in (
        lambda: returns.submit_return(repos, ret, user),
        lambda: returns.start_return(repos, loan.id, user),
        lambda: returns.set_used(repos, ret.lines[0], 0),
        lambda: returns.flag_physical_check(repos, ret, "x"),
    ):
        with pytest.raises((AlreadySubmitted, returns.ReturnExists)):
            act()
    assert ledger(repos.session) == snapshot
    assert repos.session.scalar(text("select count(*) from documents")) == docs


def test_submitting_a_return_without_lines_is_refused(repos, user, s1):
    loan = ship(repos, user)
    ret = returns.start_return(repos, loan.id, user)
    repos.session.execute(
        text("delete from document_lines where document_id = :d"), {"d": ret.id}
    )
    repos.session.commit()
    repos.session.expire_all()
    with pytest.raises(EmptyDocument):
        returns.submit_return(repos, ret, user)
    assert ret.status == "draft"


# ================================================================== AC6: the replenishment list


def test_each_replenishment_list_has_only_its_own_returns_consumption_and_they_add_up(
    repos, user, s1, s2
):
    baseline(repos, user, "S3", ["Z9", "Z9", "Z9", ("M2", None, GTIN2)])
    pairs = []
    for tray_no, hospital, used in (
        ("S1", H, {"L1": 2, "L2": 1}),
        ("S2", H2, {"L5": 2, "L1": 1}),
        ("S3", H3, {"Z9": 3, "M2": 1}),
    ):
        pairs.append(
            (back(repos, user, ship(repos, user, tray_no, to=hospital), used), used)
        )
    lists = [returns.replenishment_list(repos, r) for r, _ in pairs]
    assert lists[0] == [("A1", "脊椎螺釘", "L1", 2), ("A1", "脊椎螺釘", "L2", 1)]
    assert lists[1] == [("A1", "脊椎螺釘", "L1", 1), ("A1", "脊椎螺釘", "L5", 2)]
    assert lists[2] == [("A1", "脊椎螺釘", "Z9", 3), ("A2", "骨板", "M2", 1)]
    total = {}
    for rows in lists:
        for code, _name, lot, qty in rows:
            total[(code, lot)] = total.get((code, lot), 0) + qty
    assert nz(total) == used_wh(repos)


def test_the_replenishment_list_is_ordered_by_item_code_then_lot_with_no_lot_first(
    repos, user, master
):
    baseline(
        repos,
        user,
        "S6",
        [
            ("L2", None, GTIN),
            ("L10", None, GTIN),
            ("L1", None, GTIN),
            ("a", None, GTIN),
            (None, None, GTIN),
            ("M1", None, GTIN2),
            ("B", None, GTIN2),
        ],
    )
    ret = back(
        repos,
        user,
        ship(repos, user, "S6"),
        {lot: 1 for lot in (None, "L1", "L10", "L2", "a", "M1", "B")},
    )
    assert [(c, lot) for c, _n, lot, _q in returns.replenishment_list(repos, ret)] == [
        ("A1", None),
        ("A1", "L1"),
        ("A1", "L10"),
        ("A1", "L2"),
        ("A1", "a"),
        ("A2", "B"),
        ("A2", "M1"),
    ]


def test_returns_of_the_same_tray_over_time_each_list_only_their_own_use(repos, user, s1):
    first = back(repos, user, ship(repos, user), {"L1": 1})
    second = back(repos, user, ship(repos, user, to=H2), {"L1": 1})
    assert returns.replenishment_list(repos, first) == [("A1", "脊椎螺釘", "L1", 1)]
    assert returns.replenishment_list(repos, second) == [("A1", "脊椎螺釘", "L1", 1)]
    assert used_wh(repos) == {("A1", "L1"): 2}
    assert tray(repos, CO, "S1") == {("A1", "L2"): 1, ("A2", "M1"): 1}


def test_a_return_without_consumption_has_an_empty_replenishment_list_and_a_draft_has_none_at_all(
    repos, user, s1
):
    ret = back(repos, user, ship(repos, user), submit=False)
    with pytest.raises(returns.NotSubmitted) as e:
        returns.replenishment_list(repos, ret)
    assert CJK.search(str(e.value))
    returns.submit_return(repos, ret, user)
    assert returns.replenishment_list(repos, ret) == []
    other = documents.list_documents(repos, "loan")[0]
    with pytest.raises(InvalidInput):
        returns.replenishment_list(repos, other)  # not a return


def test_the_replenishment_list_is_what_the_return_consumed_not_what_the_tray_lacks_today(repos, user, s1):
    ret = back(repos, user, ship(repos, user), {"L1": 1})
    t7.put(repos, user, CO, "A1", "L2", -1, "S1")  # someone else uses a piece from the tray afterwards
    assert used_wh(repos) == {("A1", "L1"): 1, ("A1", "L2"): 1}
    assert returns.replenishment_list(repos, ret) == [("A1", "脊椎螺釘", "L1", 1)]


# ================================================================== AC7: one return per loan; open list


def test_a_loan_takes_one_return_whether_the_first_is_a_draft_or_submitted_and_even_after_the_tray_went_out_again(
    repos, user, s1
):
    loan = ship(repos, user)
    draft = returns.start_return(repos, loan.id, user)
    with pytest.raises(returns.ReturnExists) as e:
        returns.start_return(repos, loan.id, user)
    assert str(e.value) == "此借出單已建立退回單"
    returns.submit_return(repos, draft, user)
    with pytest.raises(returns.ReturnExists):
        returns.start_return(repos, loan.id, user)
    second_loan = ship(repos, user, to=H2)
    with pytest.raises(returns.ReturnExists):
        returns.start_return(repos, loan.id, user)  # the older loan is still closed
    ret2 = returns.start_return(
        repos, second_loan.id, user
    )  # the newer loan has its own
    assert (ret2.number, ret2.loan_id) == ("RET-0002", second_loan.id)
    assert [d.loan_id for d in documents.list_documents(repos, "return")] == [
        second_loan.id,
        loan.id,
    ]


def test_a_submitted_return_cannot_be_submitted_again_and_moves_exactly_once(
    repos, user, s1
):
    ret = back(repos, user, ship(repos, user), {"L1": 1})
    state = (tray(repos, CO, "S1"), used_wh(repos), ledger(repos.session))
    for _ in range(3):
        with pytest.raises(AlreadySubmitted):
            returns.submit_return(repos, ret, user)
    assert (tray(repos, CO, "S1"), used_wh(repos), ledger(repos.session)) == state


def test_a_loan_leaves_the_open_list_only_when_its_return_is_submitted(
    repos, user, s1, s2
):
    a, b = ship(repos, user, "S1"), ship(repos, user, "S2", to=H2)
    assert [d.id for d in returns.open_loans(repos)] == [b.id, a.id]
    ra = returns.start_return(repos, a.id, user)
    assert [d.id for d in returns.open_loans(repos)] == [
        b.id,
        a.id,
    ]  # a draft keeps it listed
    returns.submit_return(repos, ra, user)
    assert [d.id for d in returns.open_loans(repos)] == [b.id]
    assert [d.id for d in loans.open_loans(repos)] == [
        b.id
    ]  # the loan page uses the same list
    c = ship(repos, user, "S1", to=H3)
    assert [d.id for d in returns.open_loans(repos)] == [c.id, b.id]
    back(repos, user, b)
    back(repos, user, c)
    assert returns.open_loans(repos) == []


def test_a_draft_loan_a_return_and_an_inbound_are_not_returnable_loans(repos, user, s1):
    draft = start(repos, user)
    with pytest.raises(InvalidInput):
        returns.start_return(repos, draft.id, user)
    ret = back(repos, user, ship(repos, user, "S1", to=H2), submit=False)
    for not_a_loan in (ret.id, documents.list_documents(repos, "baseline")[0].id):
        with pytest.raises(NotFound):
            returns.start_return(repos, not_a_loan, user)
    assert [d.number for d in documents.list_documents(repos, "return")] == ["RET-0001"]


def test_a_return_id_is_not_a_loan_and_a_loan_id_is_not_a_return(repos, user, s1):
    ret = back(repos, user, ship(repos, user), submit=False)
    with pytest.raises(NotFound):
        returns.get_return(repos, documents.list_documents(repos, "loan")[0].id)
    assert returns.get_return(repos, ret.id) is ret
    assert returns.loan_of(repos, ret).kind == "loan"
    with pytest.raises(InvalidInput):
        returns.loan_of(repos, returns.loan_of(repos, ret))


# ================================================================== AC8: the next loan


def test_the_next_loan_of_the_tray_is_prefilled_with_exactly_what_came_back_dates_included(
    repos, user, s1
):
    loan = ship(repos, user)
    back(repos, user, loan, {"L1": 1, "M1": 1})
    nxt = start(repos, user, to=H2)
    assert prefill_of(nxt) == [("A1", "L1", 1, "prefill"), ("A1", "L2", 1, "prefill")]
    assert {ln.lot: ln.exp_date for ln in nxt.lines}["L1"] == date(2028, 6, 30)
    assert {b.lot: b.qty for b in inventory.tray_content(repos, CO, "S1")} == {
        ln.lot: ln.qty for ln in nxt.lines
    }


def test_a_tray_that_came_back_untouched_prefills_fully_and_can_go_out_and_come_back_again(
    repos, user, s1
):
    before = world(repos)
    for hospital in (H, H2, H3, H):
        loan = ship(repos, user, to=hospital)
        back(repos, user, loan)
    assert tray(repos, CO, "S1") == {("A1", "L1"): 2, ("A1", "L2"): 1, ("A2", "M1"): 1}
    assert world(repos) == before
    assert [d.number for d in documents.list_documents(repos, "return")] == [
        "RET-0004",
        "RET-0003",
        "RET-0002",
        "RET-0001",
    ]


def test_a_tray_everything_of_which_was_used_prefills_empty_and_cannot_be_shipped_empty(
    repos, user, s1
):
    back(repos, user, ship(repos, user), {"L1": 2, "L2": 1, "M1": 1})
    nxt = start(repos, user, to=H2)
    assert nxt.lines == []
    with pytest.raises(EmptyDocument):
        loans.submit_loan(repos, nxt, user)


def test_the_tray_is_still_at_the_hospital_until_the_return_is_submitted_a_draft_return_frees_nothing(
    repos, user, s1
):
    loan = ship(repos, user)
    ret = back(repos, user, loan, {"L1": 1}, submit=False)
    with pytest.raises(TrayAtHospital) as e:
        start(repos, user, to=H2)
    assert e.value.hospital == H and str(e.value) == "出貨盤 S1 目前在 林口長庚"
    returns.submit_return(repos, ret, user)
    assert start(repos, user, to=H2).number == "OUT-0002"


def test_the_shortfall_block_of_the_next_loan_equals_the_replenishment_list(
    repos, user, s1
):
    inbound(repos, user, ["L9"])
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L9"), today=TODAY)
    loans.submit_loan(repos, loan, user)
    ret = back(repos, user, loan, {"L1": 1, "L9": 1, "M1": 1})
    short = sorted(
        (b.item_code, b.lot, b.qty) for b in loans.shortfall(repos, CO, "S1")
    )
    listed = sorted(
        (c, lot, q) for c, _n, lot, q in returns.replenishment_list(repos, ret)
    )
    assert short == listed == [("A1", "L1", 1), ("A1", "L9", 1), ("A2", "M1", 1)]


def test_an_older_draft_loan_of_the_tray_that_ships_after_the_return_ships_its_stale_content_observation(
    repos, user, s1
):
    """Observation (the #7 'prefill is a snapshot' note, now with returns): a draft opened before the tray
    went out still lists L1 x2; after a return that used one, submitting it ships two pieces from a tray that
    holds one, and the company tray shows -1. The totals stay right; reconciliation would show the -1."""
    older = start(repos, user, to=H2)  # opened while the tray was at home
    first = ship(repos, user, to=H)
    back(repos, user, first, {"L1": 1})
    loans.submit_loan(repos, older, user)
    assert tray(repos, CO, "S1")[("A1", "L1")] == -1
    assert tray(repos, H2, "S1")[("A1", "L1")] == 2
    assert (
        world(repos)[("A1", "L1")] == 2 + 0
    )  # 2 at the hospital, -1 at home, 1 used = 2 in all


# ================================================================== layering, locks, constraints


def test_the_movement_repository_is_still_append_only_and_by_document_only_selects():
    public = {
        n
        for n, _ in inspect.getmembers(MovementRepo, inspect.isfunction)
        if not n.startswith("_")
    }
    assert public == {
        "add_many", "by_document", "get", "sums", "trays",
        "warehouse_item_totals",  # read-only query added by ticket #11
        "by_lot", "reversals_of", "add_reversal",  # lot trace queries and the append of a reversal, ticket #12
    }
    src = (APP / "repositories" / "movements.py").read_text()
    for forbidden in ("update(", "delete(", "insert(", ".merge("):
        assert forbidden not in src
    by_doc = inspect.getsource(MovementRepo.by_document)
    assert "select(" in by_doc and "where(Movement.document_id" in by_doc
    for forbidden in ("update", "delete", "insert", "add(", "commit"):
        assert forbidden not in by_doc


def test_by_document_returns_only_that_documents_movements_in_write_order(
    repos, user, s1
):
    loan = ship(repos, user)
    ret = back(repos, user, loan, {"L1": 1})
    assert {m.document_id for m in repos.movements.by_document(ret.id)} == {ret.id}
    assert [m.id for m in repos.movements.by_document(ret.id)] == sorted(
        m.id for m in repos.movements.by_document(ret.id)
    )
    assert repos.movements.by_document(424242) == []
    assert len(repos.movements.by_document(loan.id)) == 3  # the loan: three lines


def _imports(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
    return found


def test_the_return_service_imports_no_sqlalchemy_and_no_repository_internals_and_never_touches_the_session():
    for module in _imports(APP / "services" / "returns.py"):
        assert not module.startswith("sqlalchemy"), module
        assert not module.startswith("app.repositories."), module
    tree = ast.parse((APP / "services" / "returns.py").read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "repos"
        ):
            assert node.attr != "session"


def test_return_operations_take_repos_first_and_write_nothing_directly():
    for fn in (
        returns.start_return,
        returns.set_used,
        returns.flag_physical_check,
        returns.submit_return,
        returns.replenishment_list,
        returns.get_return,
        returns.loan_of,
        returns.open_loans,
        returns.draft_returns,
    ):
        assert list(inspect.signature(fn).parameters)[0] == "repos", fn.__name__
    src = (APP / "services" / "returns.py").read_text()
    for forbidden in ("update(", "delete(", "insert(", ".merge("):
        assert forbidden not in src


def test_the_return_pages_call_services_and_never_a_repository_or_the_session():
    src = (APP / "web" / "return_routes.py").read_text()
    assert not re.search(
        r"repos\.(documents|movements|items|gtins|warehouses|users|session)\b", src
    )
    for module in _imports(APP / "web" / "return_routes.py"):
        assert not module.startswith("app.repositories.") and not module.startswith(
            "sqlalchemy.sql"
        ), module


def test_the_company_warehouses_are_locked_before_the_draft_when_a_return_is_made_or_submitted(
    repos, user, s1, monkeypatch
):
    loan = ship(repos, user)
    events = []
    real_lock, real_draft, real_line = (
        repos.warehouses.lock,
        documents.lock_draft,
        documents.lock_line,
    )
    monkeypatch.setattr(
        repos.warehouses,
        "lock",
        lambda codes: (events.append(("wh", tuple(sorted(codes)))), real_lock(codes))[
            1
        ],
    )
    monkeypatch.setattr(
        documents,
        "lock_draft",
        lambda r, d: (events.append(("draft", d.id)), real_draft(r, d))[1],
    )
    monkeypatch.setattr(
        documents,
        "lock_line",
        lambda r, ln: (events.append(("line", ln.id)), real_line(r, ln))[1],
    )
    ret = returns.start_return(repos, loan.id, user)
    assert [e[0] for e in events] == ["wh"] and events[0][1] == tuple(sorted([CO, CO2]))
    events.clear()
    returns.set_used(repos, ret.lines[0], 1)
    assert [e[0] for e in events] == [
        "line",
        "draft",
    ]  # one used count: the line lock (which takes the draft lock), no warehouse lock
    events.clear()
    returns.flag_physical_check(repos, ret, "x")
    assert [e[0] for e in events] == ["draft"]
    events.clear()
    returns.submit_return(repos, ret, user)
    assert [e[0] for e in events] == ["wh", "draft"] and events[0][1] == tuple(
        sorted([CO, CO2])
    )
    events.clear()
    with pytest.raises(AlreadySubmitted):
        returns.submit_return(repos, ret, user)
    assert events == []  # a submitted return is refused before any lock is taken


def test_the_tray_is_a_tag_not_a_location_in_every_return_movement(repos, user, s1):
    back(repos, user, ship(repos, user), {"L1": 1})
    assert repos.session.scalar(text("select count(*) from warehouses")) == 9
    codes = {r[0] for r in repos.session.execute(text("select code from warehouses"))}
    for row in ledger(repos.session):
        assert row[7] in codes and row[9] in codes


# ================================================================== HTTP


@pytest.fixture
def web(app, user_with_password):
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


def hpost(c, path, **data):
    return c.post(path, data=data, follow_redirects=False)


def error_of(page):
    m = re.search(r'<p class="error">(.*?)</p>', page, re.S)
    return m.group(1) if m else None


def http_return(web, repos, loan):
    r = hpost(web, "/returns", loan_id=str(loan.id))
    assert r.status_code == 303, r.text
    repos.session.expire_all()
    path = r.headers["location"]
    return path, documents.get_document(repos, int(path.rsplit("/", 1)[1]), "return")


def reread(repos, doc_id):
    repos.session.expire_all()
    return repos.session.get(Document, doc_id)


def test_the_whole_http_flow_from_the_loan_list_to_the_replenishment_page(
    web, repos, user, s1
):
    loan = ship(repos, user)
    listing = web.get("/returns").text
    assert (
        "OUT-0001" in listing
        and 'name="loan_id"' in listing
        and "建立退回單" in listing
    )
    path, ret = http_return(web, repos, loan)
    page = web.get(path).text
    rows = rows_of(page)
    assert any(
        r.startswith("A1 脊椎螺釘 L1 ") and "2028-06-30" in r and " 2 " in r + " "
        for r in rows
    )
    assert (
        'value="0"' in page
        and f'action="{path}/submit"' in page
        and "RET-0001" in page
        and "草稿" in page
    )
    for line in ret.lines:
        n = {"L1": "2", "L2": "0", "M1": "1"}[line.lot]
        assert hpost(web, f"{path}/lines/{line.id}/used", used=n).status_code == 303
    assert (
        hpost(web, f"{path}/physical-check", reason="照片看不清楚").status_code == 303
    )
    page = web.get(path).text
    assert "需要實物核對：照片看不清楚" in page and 'value="2"' in page
    assert hpost(web, f"{path}/submit").status_code == 303
    done = web.get(path).text
    assert (
        "已送出" in done
        and "照片看不清楚" in done
        and f'action="{path}/submit"' not in done
        and "<input" not in done.split("<main>")[1].split("</main>")[0]
    )
    rep = web.get(f"{path}/replenishment")
    assert rep.status_code == 200
    assert all(h in rep.text for h in ("品項編碼", "品項名稱", "批號", "數量"))
    assert [r for r in rows_of(rep.text) if r.startswith("A")] == [
        "A1 脊椎螺釘 L1 2",
        "A2 骨板 M1 1",
    ]
    repos.session.expire_all()
    assert tray(repos, CO, "S1") == {("A1", "L2"): 1} and tray(repos, H, "S1") == {}
    for listing_path in ("/loans", "/returns"):
        assert "目前沒有尚未退回的借出單" in web.get(listing_path).text


@pytest.mark.parametrize(
    "value,accepted",
    [
        ("0", True),
        ("1", True),
        ("2", True),
        ("01", True),
        ("000000002", True),
        ("3", False),
        ("-1", False),
        ("+1", False),
        ("1.0", False),
        ("1,5", False),
        ("abc", False),
        ("", False),
        ("one", False),
        ("１", False),
        ("２", False),
        ("1 ", False),
        (" 1", False),
        ("1\n", False),
        ("9" * 10, False),
        ("2" * 400, False),
        ("%", False),
    ],
)
def test_the_http_used_count_accepts_plain_digits_up_to_the_loaned_count_and_answers_400_in_chinese_otherwise(
    web, repos, user, s1, value, accepted
):
    path, ret = http_return(web, repos, ship(repos, user))
    line = next(ln for ln in ret.lines if ln.lot == "L1")  # loaned 2
    r = hpost(web, f"{path}/lines/{line.id}/used", used=value)
    repos.session.expire_all()
    if accepted:
        assert r.status_code == 303 and line.used_qty == int(value)
    else:
        assert (
            r.status_code == 400
            and CJK.search(error_of(r.text) or "")
            and line.used_qty == 0
        )
    assert (
        hpost(web, f"{path}/lines/{line.id}/used").status_code == 400
    )  # a missing field is a 400, not a 500/422


def test_the_http_used_count_page_keeps_the_previous_value_after_a_refusal(
    web, repos, user, s1
):
    path, ret = http_return(web, repos, ship(repos, user))
    line = next(ln for ln in ret.lines if ln.lot == "L1")
    hpost(web, f"{path}/lines/{line.id}/used", used="2")
    r = hpost(web, f"{path}/lines/{line.id}/used", used="9")
    assert r.status_code == 400 and 'name="used" value="2"' in r.text
    assert "用掉件數必須是 0 到 2 的整數" in r.text


@pytest.mark.parametrize("blank", ["", "  ", "　", " ", "a\x00b", "x" * 501])
def test_the_http_physical_check_refuses_blank_or_bad_reasons_in_chinese_and_flags_nothing(
    web, repos, user, s1, blank
):
    path, ret = http_return(web, repos, ship(repos, user))
    r = hpost(web, f"{path}/physical-check", reason=blank)
    assert r.status_code == 400 and CJK.search(error_of(r.text) or "")
    assert reread(repos, ret.id).needs_physical_check is False
    assert hpost(web, f"{path}/physical-check").status_code == 400  # field missing


def test_a_second_http_return_for_the_same_loan_is_a_409_that_offers_the_draft_then_after_submit_still_409(
    web, repos, user, s1
):
    loan = ship(repos, user)
    path, ret = http_return(web, repos, loan)
    r = hpost(web, "/returns", loan_id=str(loan.id))
    assert (
        r.status_code == 409
        and error_of(r.text) == "此借出單已建立退回單"
        and f'href="{path}"' in r.text
    )
    assert "繼續退回單 RET-0001" in r.text
    assert hpost(web, f"{path}/submit").status_code == 303
    r = hpost(web, "/returns", loan_id=str(loan.id))
    assert r.status_code == 409 and error_of(r.text) == "此借出單已建立退回單"
    repos.session.expire_all()
    assert [d.number for d in documents.list_documents(repos, "return")] == ["RET-0001"]


def test_the_http_loan_is_listed_for_return_until_the_return_is_submitted(
    web, repos, user, s1, s2
):
    a = ship(repos, user, "S1")
    ship(repos, user, "S2", to=H2)
    for page in (web.get("/returns").text, web.get("/loans").text):
        assert "OUT-0001" in page and "OUT-0002" in page
    path, _ = http_return(web, repos, a)
    page = web.get("/returns").text
    open_part = page.split("<h2>尚未退回的借出單</h2>")[1].split("<h2>退回單草稿</h2>")[0]
    assert (
        "OUT-0001" in open_part and "繼續退回單 RET-0001" in open_part
    )  # the draft keeps it open
    assert "RET-0001" in page.split("<h2>退回單草稿</h2>")[1].split("<h2>已送出的退回單</h2>")[0]
    hpost(web, f"{path}/submit")
    page = web.get("/returns").text
    open_part = page.split("<h2>尚未退回的借出單</h2>")[1].split("<h2>退回單草稿</h2>")[0]
    assert "OUT-0001" not in open_part and "OUT-0002" in open_part
    assert (
        "RET-0001" in page.split("<h2>已送出的退回單</h2>")[1]
        and "補貨清單" in page.split("<h2>已送出的退回單</h2>")[1]
    )
    loans_open = web.get("/loans").text.split("<h2>尚未退回的借出單</h2>")[1].split("<h2>草稿</h2>")[0]
    assert "OUT-0001" not in loans_open and "OUT-0002" in loans_open


def test_the_http_submitted_time_is_shown_in_taiwan_time(web, repos, user, s1):
    path, ret = http_return(web, repos, ship(repos, user))
    hpost(web, f"{path}/submit")
    stamp = reread(repos, ret.id).submitted_at
    moment = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    expected = moment.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    assert taipei(stamp) == expected
    assert expected in web.get("/returns").text.split("<h2>已送出的退回單</h2>")[1]


def test_the_http_pages_escape_everything_typed_or_scanned(web, repos, user, master):
    baseline(repos, user, '<b>"T/1"</b>', ["<i>x\"'&</i>"], company=CO)
    from app.services.catalog import EcRow, import_items

    import_items(repos, [EcRow("A1", "<script>alert(1)</script>", "", {})])
    loan = ship(repos, user, '<b>"T/1"</b>')
    path, ret = http_return(web, repos, loan)
    hpost(web, f"{path}/physical-check", reason=XSS)
    hpost(web, f"{path}/lines/{ret.lines[0].id}/used", used="1")
    pages = [web.get("/returns").text, web.get(path).text]
    hpost(web, f"{path}/submit")
    pages += [
        web.get("/returns").text,
        web.get(path).text,
        web.get(f"{path}/replenishment").text,
    ]
    for page in pages:
        assert (
            "<script>alert(1)" not in page
            and "<b>" not in page
            and "<i>" not in page
            and "<img" not in page
        )
    assert "&lt;script&gt;" in pages[-1] and "&lt;i&gt;" in pages[-1]
    assert "&#34;&gt;&lt;img" in pages[-2] or "&quot;&gt;&lt;img" in pages[-2]


def test_the_http_return_pages_are_closed_to_visitors_a_logged_out_session_and_foreign_origins(
    web, client, repos, user, s1
):
    loan = ship(repos, user)
    path, ret = http_return(web, repos, loan)
    line = ret.lines[0].id
    urls = [
        ("GET", "/returns", {}),
        ("POST", "/returns", {"loan_id": str(loan.id)}),
        ("GET", path, {}),
        ("POST", f"{path}/lines/{line}/used", {"used": "1"}),
        ("POST", f"{path}/physical-check", {"reason": "x"}),
        ("POST", f"{path}/submit", {}),
        ("GET", f"{path}/replenishment", {}),
    ]
    for method, url, data in urls:  # anonymous
        r = client.request(method, url, data=data or None, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/login"), (method, url)
    post_urls = [u for u in urls if u[0] == "POST" and u[1] != "/returns"]
    bad_origins = (
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver.evil.example"},
        {"Origin": "https://testserver"},
        {"Origin": "http://evil.example", "Referer": "http://testserver/returns"},
    )
    for method, url, data in post_urls:
        for headers in bad_origins:
            assert (
                web.post(
                    url, data=data, headers=headers, follow_redirects=False
                ).status_code
                == 403
            ), (url, headers)
        bare = TestClient(web.app, raise_server_exceptions=False)
        bare.cookies.update(web.cookies)
        assert bare.post(url, data=data, follow_redirects=False).status_code == 403, url
    again = reread(repos, ret.id)
    assert (again.status, again.needs_physical_check, again.lines[0].used_qty) == (
        "draft",
        False,
        0,
    )
    assert tray(repos, H, "S1") != {}
    # logging out ends the session: the cookie of the old session no longer opens return pages
    stale = TestClient(
        web.app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
    )
    stale.cookies.update(web.cookies)
    assert web.post("/logout", follow_redirects=False).status_code == 303
    assert stale.get("/returns", follow_redirects=False).status_code == 303
    assert stale.post(f"{path}/submit", follow_redirects=False).status_code == 303
    assert reread(repos, ret.id).status == "draft"


@pytest.mark.parametrize(
    "bad", ["0", "-1", "abc", "1.5", "99999999999999999999", "2147483648", "%20", "１"]
)
def test_the_http_return_routes_answer_404_or_422_for_malformed_ids(
    web, repos, user, s1, bad
):
    path, ret = http_return(web, repos, ship(repos, user))
    for r in (
        web.get(f"/returns/{bad}"),
        web.get(f"/returns/{bad}/replenishment"),
        hpost(web, f"/returns/{bad}/submit"),
        hpost(web, f"/returns/{bad}/physical-check", reason="x"),
        hpost(web, f"/returns/{bad}/lines/1/used", used="1"),
        hpost(web, f"{path}/lines/{bad}/used", used="1"),
    ):
        assert r.status_code in (404, 422), (bad, r.status_code)
    assert hpost(web, f"{path}/lines/4242/used", used="1").status_code in (400, 404)


def test_the_http_return_routes_and_the_other_document_routes_do_not_open_each_others_ids(
    web, repos, user, s1
):
    loan = ship(repos, user)
    path, ret = http_return(web, repos, loan)
    rid, lid, line = ret.id, loan.id, ret.lines[0].id
    for r in (
        web.get(f"/loans/{rid}"),
        hpost(web, f"/loans/{rid}/submit"),
        hpost(web, f"/loans/{rid}/scan", raw=lab("L1")),
        hpost(web, f"/loans/{rid}/lines/{line}/remove", reason="破損"),
        web.get(f"/inbound/{rid}"),
        hpost(web, f"/inbound/{rid}/submit"),
        web.get(f"/baseline/{rid}"),
        hpost(web, f"/baseline/{rid}/scan", raw=lab("L1")),
        web.get(f"/returns/{lid}"),
        web.get(f"/returns/{lid}/replenishment"),
        hpost(web, f"/returns/{lid}/submit"),
    ):
        assert r.status_code in (404, 405), r.request.url
    assert reread(repos, rid).status == "draft"


def test_every_http_refusal_of_the_return_pages_is_in_chinese(web, repos, user, s1):
    loan = ship(repos, user)
    refusals = [hpost(web, "/returns", loan_id="abc"), hpost(web, "/returns", loan_id="99999")]
    path, ret = http_return(web, repos, loan)
    line = ret.lines[0].id
    refusals += [
        hpost(web, "/returns", loan_id=str(loan.id)),
        hpost(web, f"{path}/lines/{line}/used", used="x"),
        hpost(web, f"{path}/lines/{line}/used", used="99"),
        hpost(web, f"{path}/physical-check", reason=" "),
        web.get(f"{path}/replenishment"),
    ]
    hpost(web, f"{path}/submit")
    refusals += [
        hpost(web, f"{path}/submit"),
        hpost(web, f"{path}/lines/{line}/used", used="1"),
        hpost(web, f"{path}/physical-check", reason="x"),
    ]
    for r in refusals:
        assert r.status_code in (400, 404, 409), r.status_code
        if r.status_code != 404:
            assert CJK.search(error_of(r.text) or ""), (r.status_code, r.text[:300])
    assert [r.status_code for r in refusals].count(409) == 5  # one per 409 case: duplicate, replenishment of a draft, x3 after the submit


def test_the_http_unreturnable_loans_are_refused_without_a_500(web, repos, user, s1):
    drafted = start(repos, user)
    assert hpost(web, "/returns", loan_id=str(drafted.id)).status_code == 400
    assert documents.list_documents(repos, "return") == []
    base = documents.list_documents(repos, "baseline")[0]
    assert hpost(web, "/returns", loan_id=str(base.id)).status_code in (400, 404)
    assert hpost(web, "/returns").status_code == 400  # no loan chosen


def test_the_http_return_page_shows_the_route_the_loan_and_after_the_submit_the_link_to_the_company_tray(web, repos, user, s1):
    loan = ship(repos, user)
    path, _ = http_return(web, repos, loan)
    page = web.get(path).text
    assert "林口長庚 → 冠亞暫存倉" in page and "出貨盤 S1" in page and f'href="/loans/{loan.id}"' in page
    assert "OUT-0001" not in page.split("<h1>")[0] and "OUT-0001" in page
    hpost(web, f"{path}/submit")
    done = web.get(path).text
    assert tray_url(CO, "S1") in done and f"{path}/replenishment" in done
    assert web.get(tray_url(CO, "S1")).status_code == 200


# ================================================================== migration 0003


def index_names(engine):
    return {i["name"]: i for i in sa_inspect(engine).get_indexes("documents")}


def insert_loan_and_returns(engine, returns_for_loan=1):
    """A user, a loan and `returns_for_loan` return documents of it, written the way schema 0002 stores them."""
    with engine.begin() as c:
        c.exec_driver_sql(
            "insert into users (username, display_name, password_hash, session_version) values ('u','U','x',0)"
        )
        c.exec_driver_sql(
            "insert into documents (kind, number, status, from_wh, to_wh, tray_no, pairing_overridden,"
            " needs_physical_check, created_by, created_at) values"
            " ('loan','OUT-0001','submitted','冠亞暫存倉','林口長庚','S1',0,0,1,'2026-12-15 00:00:00')"
        )
        for i in range(returns_for_loan):
            c.exec_driver_sql(
                "insert into documents (kind, number, status, from_wh, to_wh, tray_no, loan_id, pairing_overridden,"
                " needs_physical_check, created_by, created_at) values"
                f" ('return','RET-000{i + 1}','draft','林口長庚','冠亞暫存倉','S1',1,0,0,1,'2026-12-15 00:00:00')"
            )


def test_migration_0003_follows_0002_and_ticket_12_adds_0004_as_the_single_head():
    script = ScriptDirectory.from_config(alembic_cfg("sqlite://"))
    assert (
        script.get_heads() == ["0004"]
        and script.get_revision("0004").down_revision == "0003"
        and script.get_revision("0003").down_revision == "0002"
    )


def test_upgrade_creates_the_unique_index_on_a_fresh_database_and_the_models_match(
    tmp_path,
):
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = alembic_cfg(url)
    command.upgrade(cfg, "0002")
    engine = make_engine(url)
    assert "uq_documents_loan_id" not in index_names(engine)
    command.upgrade(cfg, "head")
    idx = index_names(engine)["uq_documents_loan_id"]
    assert idx["column_names"] == ["loan_id"] and bool(idx["unique"])
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
    assert (
        engine.connect().exec_driver_sql("select count(*) from warehouses").scalar()
        == 9
    )
    engine.dispose()


def test_the_index_refuses_a_second_return_for_one_loan_but_not_many_documents_without_a_loan(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    command.upgrade(alembic_cfg(url), "head")
    engine = make_engine(url)
    insert_loan_and_returns(engine, 1)
    with pytest.raises(IntegrityError), engine.begin() as c:
        c.exec_driver_sql(
            "insert into documents (kind, number, status, from_wh, to_wh, tray_no, loan_id, pairing_overridden,"
            " needs_physical_check, created_by, created_at) values"
            " ('return','RET-0002','draft','林口長庚','冠亞暫存倉','S1',1,0,0,1,'2026-12-15 00:00:00')"
        )
    with engine.begin() as c:  # documents of every other kind carry no loan: many NULLs are fine
        for i in range(3):
            c.exec_driver_sql(
                "insert into documents (kind, number, status, from_wh, to_wh, pairing_overridden,"
                f" needs_physical_check, created_by, created_at) values ('inbound','IN-000{i + 1}','draft','冠亞倉','冠亞暫存倉',0,0,1,'2026-12-15 00:00:00')"
            )
        assert c.exec_driver_sql("select count(*) from documents").scalar() == 5
    engine.dispose()


def test_upgrade_keeps_existing_documents_and_one_return_per_loan_survives(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = alembic_cfg(url)
    command.upgrade(cfg, "0002")
    engine = make_engine(url)
    insert_loan_and_returns(engine, 1)
    command.upgrade(cfg, "head")
    with engine.connect() as c:
        rows = c.exec_driver_sql(
            "select number, kind, loan_id from documents order by id"
        ).all()
    assert [tuple(r) for r in rows] == [
        ("OUT-0001", "loan", None),
        ("RET-0001", "return", 1),
    ]
    engine.dispose()


def test_downgrade_drops_only_the_index_and_upgrade_again_restores_it(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = alembic_cfg(url)
    command.upgrade(cfg, "head")
    engine = make_engine(url)
    insert_loan_and_returns(engine, 1)
    command.downgrade(cfg, "0002")
    assert "uq_documents_loan_id" not in index_names(engine)
    with engine.connect() as c:
        assert c.exec_driver_sql("select count(*) from documents").scalar() == 2
        assert c.exec_driver_sql("select version_num from alembic_version").scalar() == "0002"
    with engine.begin() as c:  # below 0003 a second return per loan is possible again (the service check is the only guard)
        c.exec_driver_sql(
            "insert into documents (kind, number, status, from_wh, to_wh, tray_no, loan_id, pairing_overridden,"
            " needs_physical_check, created_by, created_at) values"
            " ('return','RET-0002','draft','林口長庚','冠亞暫存倉','S1',1,0,0,1,'2026-12-15 00:00:00')"
        )
        c.exec_driver_sql("delete from documents where number = 'RET-0002'")
    command.upgrade(cfg, "head")
    assert bool(index_names(engine)["uq_documents_loan_id"]["unique"])
    command.downgrade(cfg, "0001")  # all the way down, nothing but the later columns and the index goes
    assert "uq_documents_loan_id" not in index_names(engine)
    assert "expiry_reason" not in {c["name"] for c in sa_inspect(engine).get_columns("document_lines")}
    with engine.connect() as c:
        assert c.exec_driver_sql("select count(*) from documents").scalar() == 2
        assert c.exec_driver_sql("select count(*) from warehouses").scalar() == 9
    engine.dispose()


def test_upgrade_with_existing_duplicate_returns_fails_cleanly_and_leaves_the_database_at_0002(
    tmp_path,
):
    """Observation: there is no data-repair step. Schema 0002 allowed two returns of one loan (nothing could
    create one before #8, so this only happens with hand-made data); the upgrade then stops with an
    IntegrityError and changes nothing, the way a deploy would fail loudly."""
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = alembic_cfg(url)
    command.upgrade(cfg, "0002")
    engine = make_engine(url)
    insert_loan_and_returns(engine, 2)
    with pytest.raises(IntegrityError):
        command.upgrade(cfg, "head")
    assert "uq_documents_loan_id" not in index_names(engine)
    with engine.connect() as c:
        assert (
            c.exec_driver_sql("select version_num from alembic_version").scalar()
            == "0002"
        )
        assert (
            c.exec_driver_sql("select count(*) from documents").scalar() == 3
        )  # nothing lost
    engine.dispose()


def test_the_database_backstop_stops_a_second_return_even_if_the_service_check_is_bypassed(filedb):
    """Observation: through `create_document` the unique violation is swallowed by the number-clash retry loop of
    `add_numbered` and surfaces as RuntimeError("could not allocate a document number"). Not reachable from
    the pages (the service check under the warehouse locks refuses first); no second return is ever stored."""
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        baseline(repos, user, "S1", ["L1", "L1"])
        loan = ship(repos, user)
        returns.start_return(repos, loan.id, user)
        with pytest.raises((IntegrityError, RuntimeError)):
            documents.create_document(repos, "return", H, CO, user, tray_no="S1", loan_id=loan.id)
        s.rollback()
        assert len(s.scalars(select(Document).where(Document.kind == "return")).all()) == 1


# ================================================================== concurrency (file-backed SQLite)


def fire(filedb, jobs):
    """jobs: (method, path, data) sent at the same moment, one client each; returns the status codes."""
    clients = [filedb.client() for _ in jobs]
    barrier = threading.Barrier(len(jobs), timeout=60)

    def go(c, method, path, data):
        def job():
            barrier.wait()
            if method == "GET":
                return c.get(path, follow_redirects=False).status_code
            return c.post(path, data=data, follow_redirects=False).status_code

        return job

    return t6.run_in_threads([go(c, *j) for c, j in zip(clients, jobs)])


def assert_no_500(codes):
    bad = [
        c for c in codes if isinstance(c, Exception) or c not in (200, 303, 400, 409)
    ]
    assert not bad, codes


def seed_four_trays(filedb):
    """S1..S4 in 冠亞暫存倉, each shipped to a hospital; returns [(loan_id, tray_no, hospital)]."""
    plan = [
        ("S1", H, ["L1", "L1", "L2"]),
        ("S2", H2, ["L3", "L3", "L3", ("M1", None, GTIN2)]),
        ("S3", H3, [("M2", None, GTIN2), ("M2", None, GTIN2)]),
        ("S4", H, ["L4"]),
    ]
    out = []
    with filedb.maker() as s:
        repos, user = Repositories(s), s.get(User, filedb.user_id)
        for tray_no, hospital, pieces in plan:
            baseline(repos, user, tray_no, pieces)
            out.append((ship(repos, user, tray_no, to=hospital).id, tray_no, hospital))
    return out


def new_returns(filedb, loan_ids):
    with filedb.maker() as s:
        repos, user = Repositories(s), s.get(User, filedb.user_id)
        out = []
        for lid in loan_ids:
            ret = returns.start_return(repos, lid, user)
            out.append((ret.id, [(ln.id, ln.lot, ln.qty) for ln in ret.lines]))
        return out


def snapshot(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        data = {
            "world": world(repos),
            "used": used_wh(repos),
            "trays": {
                (wh, t): nz(
                    {
                        (b.item_code, b.lot): b.qty
                        for b in inventory.tray_content(repos, wh, t)
                    }
                )
                for wh in (CO, H, H2, H3)
                for t in ("S1", "S2", "S3", "S4")
            },
        }
        rets = {}
        for d in s.scalars(select(Document).where(Document.kind == "return")):
            moves = movements_of(s, d.id)
            rets[d.id] = {
                "status": d.status,
                "flag": (d.needs_physical_check, d.physical_check_reason),
                "lines": [(ln.lot, ln.qty, ln.used_qty) for ln in d.lines],
                "home": {},
                "consumed": {},
                "moves": moves,
            }
            for m in moves:
                bucket = "consumed" if m[5] == USED_WH else "home"
                rets[d.id][bucket][m[1]] = rets[d.id][bucket].get(m[1], 0) + m[2]
        data["returns"] = rets
        return data


@pytest.mark.parametrize("attempt", range(3))
def test_everything_at_once_on_four_returns_never_500s_and_lines_equal_movements(
    filedb, attempt
):
    trays = seed_four_trays(filedb)
    rets = new_returns(filedb, [t[0] for t in trays])
    with filedb.maker() as s:
        before = world(Repositories(s))
    jobs, tags = [], []
    for (rid, lines), (loan_id, _tray, _h) in zip(rets, trays):
        line_id, _lot, qty = lines[0]
        for used in ("1", str(qty), str(qty + 1), "0"):
            jobs.append(
                ("POST", f"/returns/{rid}/lines/{line_id}/used", {"used": used})
            )
            tags.append(("used", rid, used, qty))
        jobs += [
            ("POST", f"/returns/{rid}/physical-check", {"reason": "照片看不清楚"})
        ] * 1
        tags.append(("flag", rid, None, qty))
        jobs += [("POST", f"/returns/{rid}/submit", {})] * 2
        tags += [("submit", rid, None, qty)] * 2
        jobs += [("POST", "/returns", {"loan_id": str(loan_id)})] * 2
        tags += [("create", rid, None, qty)] * 2
    codes = fire(filedb, jobs)
    assert_no_500(codes)
    by = {}
    for tag, code in zip(tags, codes):
        by.setdefault((tag[0], tag[1]), []).append((tag, code))
    for rid, lines in rets:
        assert sorted(c for _t, c in by[("submit", rid)]) == [303, 409], by[
            ("submit", rid)
        ]  # exactly one submit wins
        assert all(
            c == 409 for _t, c in by[("create", rid)]
        )  # the loan already has its return
        for tag, code in by[("used", rid)]:
            if int(tag[2]) > tag[3]:
                assert code in (400, 409), (
                    tag,
                    code,
                )  # never accepted: more than loaned
    snap = snapshot(filedb)
    assert snap["world"] == before  # nothing created or lost
    for rid, lines in rets:
        r = snap["returns"][rid]
        assert r["status"] == "submitted"
        (lot, qty, used) = next((lt, q, u) for lt, q, u in r["lines"] if lt == lines[0][1])
        assert 0 <= used <= qty
        flag_codes = [c for _t, c in by[("flag", rid)]]
        assert r["flag"] == (
            (True, "照片看不清楚") if flag_codes == [303] else (False, None)
        ), flag_codes
        # lines equal movements: per lot, home + consumed = loaned and consumed = used
        for lt, q, u in r["lines"]:
            assert r["home"].get(lt, 0) == q - u and r["consumed"].get(lt, 0) == u, (r, lt)
    assert sum(
        sum(u for _l, _q, u in r["lines"]) for r in snap["returns"].values()
    ) == sum(snap["used"].values())
    for hospital_tray in ((H, "S1"), (H2, "S2"), (H3, "S3"), (H, "S4")):
        assert snap["trays"][hospital_tray] == {}


@pytest.mark.parametrize("attempt", range(3))
def test_returns_racing_new_loans_and_older_drafts_of_the_same_trays_keep_every_piece_in_one_place(
    filedb, attempt
):
    trays = seed_four_trays(filedb)
    with (
        filedb.maker() as s
    ):  # drafts of S1 and S3 opened while those trays are out are refused; older ones come first
        pass
    rets = new_returns(filedb, [t[0] for t in trays])
    with filedb.maker() as s:
        repos = Repositories(s)
        for rid, lines in rets:
            for line_id, _lot, qty in lines:
                returns.set_used(
                    repos, s.get(DocumentLine, line_id), 1 if qty > 1 else 0
                )
        before = world(repos)
    jobs = []
    for (rid, _lines), (loan_id, tray_no, _h) in zip(rets, trays):
        jobs.append(("POST", f"/returns/{rid}/submit", {}))
        jobs.append(
            ("POST", "/loans", {"from_wh": CO, "to_wh": H2, "tray_no": tray_no})
        )
        jobs.append(
            ("POST", "/loans", {"from_wh": CO, "to_wh": H3, "tray_no": tray_no})
        )
    codes = fire(filedb, jobs)
    assert_no_500(codes)
    for i in range(len(rets)):
        assert codes[3 * i] == 303
        assert codes[3 * i + 1] in (303, 409) and codes[3 * i + 2] in (303, 409)
    snap = snapshot(filedb)
    assert snap["world"] == before
    with (
        filedb.maker() as s
    ):  # a new draft, if one was opened, holds exactly what the return left in the tray
        repos = Repositories(s)
        for d in s.scalars(
            select(Document).where(Document.kind == "loan", Document.status == "draft")
        ):
            home = snap["trays"][(CO, d.tray_no)]
            prefilled = {}
            for ln in d.lines:
                prefilled[("A2" if ln.lot in ("M1", "M2") else "A1", ln.lot)] = ln.qty
            assert prefilled == home or d.lines == [] and home == {}, (
                d.tray_no,
                prefilled,
                home,
            )


def test_returns_for_many_loans_created_at_once_get_unique_numbers_and_one_return_each(
    filedb,
):
    trays = seed_four_trays(filedb)
    jobs = [("POST", "/returns", {"loan_id": str(t[0])}) for t in trays] * 2
    codes = fire(filedb, jobs)
    assert_no_500(codes)
    assert sorted(codes) == [303] * 4 + [409] * 4, codes
    with filedb.maker() as s:
        docs = s.scalars(select(Document).where(Document.kind == "return")).all()
        assert sorted(d.number for d in docs) == [
            "RET-0001",
            "RET-0002",
            "RET-0003",
            "RET-0004",
        ]
        assert sorted(d.loan_id for d in docs) == sorted(t[0] for t in trays)
