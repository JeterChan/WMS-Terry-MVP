import pytest

from app.models import Movement
from app.services import documents, inventory, loans, returns
from app.services.errors import AlreadyReversed, InvalidInput, NotFound

from test_svc_loans import COMPANY, put_in_tray, stock_loose, tray, tray_s1  # noqa: F401  (tray_s1 is a fixture)

HOSPITAL = "林口長庚"


@pytest.fixture
def shipped_loan(repos, user, tray_s1):
    """Tray S1 (A1/L1 x2) loaned from 冠亞暫存倉 to 林口長庚."""
    loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
    loans.submit_loan(repos, loan, user)
    return loan


def loan_movement(repos):
    return next(m for m in inventory.lot_history(repos, "L1") if m.document.kind == "loan")


def where(trace):
    return [(c.warehouse, c.tray_no, c.qty) for c in trace.current]


# ------------------------------------------------------------------ lot trace


def test_trace_lists_every_movement_of_the_lot_in_time_order_with_document_and_operator(repos, user, shipped_loan):
    trace = inventory.trace_lot(repos, "L1")
    assert [(m.document.number, m.from_wh, m.from_tray, m.to_wh, m.to_tray, m.qty) for m in trace.movements] == [
        ("BASE-0001", "期初", None, COMPANY, "S1", 1),  # one movement per scanned line
        ("BASE-0001", "期初", None, COMPANY, "S1", 1),
        ("OUT-0001", COMPANY, "S1", HOSPITAL, "S1", 2),
    ]
    assert {m.created_by for m in trace.movements} == {user.id}


def test_trace_shows_where_the_lot_is_now(repos, user, shipped_loan):
    trace = inventory.trace_lot(repos, "L1")
    # real stock first, then the virtual counter-balance the baseline left behind
    assert where(trace) == [(HOSPITAL, "S1", 2), ("期初", None, -2)]
    assert [(c.item_code, c.item_name, c.kind) for c in trace.current][0] == ("A1", "脊椎螺釘", "hospital")


def test_trace_follows_the_lot_through_return_and_consumption(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    trace = inventory.trace_lot(repos, "L1")
    assert (COMPANY, "S1", 1) in where(trace) and ("已使用", None, 1) in where(trace)
    assert not any(c.warehouse == HOSPITAL for c in trace.current)  # a zero balance is not a location
    assert [m.document.number for m in trace.movements] == ["BASE-0001", "BASE-0001", "OUT-0001", "RET-0001", "RET-0001"]


def test_trace_finds_loose_stock_supplier_warehouse_and_exchange_flow(repos, user, bound_item, scan):
    stock_loose(repos, user, scan, ["L9", "L9"])
    exc = documents.create_exchange(repos, COMPANY, user)
    documents.add_line(repos, exc, scan("L9"))
    documents.submit_simple(repos, exc, user)
    trace = inventory.trace_lot(repos, "L9")
    assert [m.document.number for m in trace.movements] == ["IN-0001", "IN-0001", "EXC-0001"]
    assert where(trace) == [(COMPANY, None, 1), ("冠亞倉", None, -1)]


def test_trace_of_an_unknown_lot_is_empty_and_changes_nothing(repos, user, shipped_loan, session):
    before = session.query(Movement).count()
    trace = inventory.trace_lot(repos, "NOPE")
    assert trace.movements == [] and trace.current == []
    assert session.query(Movement).count() == before


def test_trace_matches_the_lot_text_exactly_and_keeps_two_items_with_the_same_lot_apart(repos, user, bound_item, scan):
    from app.services.catalog import EcRow, bind_gtin, import_items

    import_items(repos, [EcRow("A2", "骨板", "", {})])
    bind_gtin(repos, "00000000000017", "A2", user)
    doc = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(repos, doc, scan("25M145"))
    documents.add_line(repos, doc, scan("25M145", gtin="00000000000017"))
    documents.add_line(repos, doc, scan("25M1456"))
    documents.submit_simple(repos, doc, user)
    trace = inventory.trace_lot(repos, "25M145")
    assert sorted((c.item_code, c.warehouse, c.qty) for c in trace.current) == [
        ("A1", "冠亞倉", -1), ("A1", "冠亞暫存倉", 1), ("A2", "冠亞倉", -1), ("A2", "冠亞暫存倉", 1),
    ]
    assert inventory.trace_lot(repos, "25m145").movements == []  # not a case-insensitive or partial match
    assert inventory.trace_lot(repos, "25M14").movements == []
    assert inventory.trace_lot(repos, "%").movements == [] and inventory.trace_lot(repos, "_").movements == []


@pytest.mark.parametrize("bad", ["", "   ", "L1\x00", "L\n1", "x" * 51, "​"])
def test_trace_refuses_an_empty_or_malformed_lot(repos, bad):
    with pytest.raises(InvalidInput):
        inventory.trace_lot(repos, bad)


def test_trace_trims_a_typed_lot(repos, user, shipped_loan):
    assert len(inventory.trace_lot(repos, "  L1 ").movements) == 3


# ------------------------------------------------------------------ reversal


def test_reverse_appends_an_opposite_movement_pointing_at_the_original(repos, user, shipped_loan, session):
    original = loan_movement(repos)
    before = [(m.id, m.qty, m.from_wh, m.to_wh) for m in inventory.lot_history(repos, "L1")]
    reversal = inventory.reverse(repos, original.id, user)
    assert (reversal.reverses_id, reversal.qty) == (original.id, original.qty)
    assert (reversal.from_wh, reversal.from_tray, reversal.to_wh, reversal.to_tray) == (
        original.to_wh, original.to_tray, original.from_wh, original.from_tray,
    )
    assert (reversal.item_code, reversal.lot, reversal.created_by) == (original.item_code, original.lot, user.id)
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 2}  # back in the company tray
    assert tray(repos, HOSPITAL, "S1") == {}
    after = inventory.lot_history(repos, "L1")
    assert [(m.id, m.qty, m.from_wh, m.to_wh) for m in after[:3]] == before  # history untouched
    assert len(after) == 4


def test_a_movement_cannot_be_reversed_twice(repos, user, shipped_loan):
    original = loan_movement(repos)
    inventory.reverse(repos, original.id, user)
    with pytest.raises(AlreadyReversed):
        inventory.reverse(repos, original.id, user)
    assert len(inventory.lot_history(repos, "L1")) == 4
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 2}


def test_reverse_accepts_a_movement_object_and_marks_the_original_as_reversed_in_the_trace(repos, user, shipped_loan):
    original = loan_movement(repos)
    reversal = inventory.reverse(repos, original, user)
    trace = inventory.trace_lot(repos, "L1")
    assert trace.reversed_by == {original.id: reversal.id}
    assert len(trace.movements) == 4  # the trace keeps the original and the reversal
    assert where(trace) == [(COMPANY, "S1", 2), ("期初", None, -2)]


@pytest.mark.parametrize("bad", [0, -1, 999999])
def test_reverse_of_a_missing_movement_is_not_found(repos, user, shipped_loan, bad):
    with pytest.raises(NotFound):
        inventory.reverse(repos, bad, user)


def test_a_reversal_can_itself_be_reversed_once_to_restore_the_original_effect(repos, user, shipped_loan):
    original = loan_movement(repos)
    reversal = inventory.reverse(repos, original.id, user)
    again = inventory.reverse(repos, reversal.id, user)
    assert again.reverses_id == reversal.id
    assert tray(repos, HOSPITAL, "S1") == {("A1", "L1"): 2}
    with pytest.raises(AlreadyReversed):
        inventory.reverse(repos, reversal.id, user)


def test_the_database_itself_refuses_a_second_reversal_of_one_movement(repos, user, shipped_loan, session):
    original = loan_movement(repos)
    inventory.reverse(repos, original.id, user)
    again = Movement(
        item_code=original.item_code, lot=original.lot, qty=original.qty, from_wh=original.to_wh,
        to_wh=original.from_wh, reverses_id=original.id, created_by=user.id,
    )
    assert repos.movements.add_reversal(again) is None  # the unique index, even if the service check were skipped
    session.rollback()
    assert len([m for m in inventory.lot_history(repos, "L1") if m.reverses_id == original.id]) == 1


# ------------------------------------------------------------------ readers that sum a document's movements


def test_the_shortfall_hint_follows_the_ledger_after_the_loan_was_reversed(repos, user, shipped_loan):
    assert [(b.lot, b.qty) for b in loans.shortfall(repos, COMPANY, "S1")] == [("L1", 2)]  # shipped, tray empty
    for m in [m for m in inventory.lot_history(repos, "L1") if m.document.kind == "loan"]:
        inventory.reverse(repos, m.id, user)
    assert loans.shortfall(repos, COMPANY, "S1") == []  # the tray is full again
