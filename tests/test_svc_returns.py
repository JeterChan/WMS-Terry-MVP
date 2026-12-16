import pytest

from app.services import documents, inventory, loans, returns
from app.services.errors import AlreadySubmitted, InvalidInput, NotFound, ReasonRequired

from test_svc_loans import COMPANY, loose, put_in_tray, tray, tray_s1  # noqa: F401  (tray_s1 is a fixture)

HOSPITAL = "林口長庚"


@pytest.fixture
def shipped_loan(repos, user, tray_s1):
    """Tray S1 (A1/L1 x2) loaned from 冠亞暫存倉 to 林口長庚."""
    loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
    loans.submit_loan(repos, loan, user)
    return loan


def lines_of(ret):
    return [(l.item_code, l.lot, l.qty, l.used_qty) for l in ret.lines]


def test_a_return_is_numbered_from_ret_0001_and_runs_hospital_to_company_with_the_same_tray(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    assert (ret.kind, ret.number, ret.status) == ("return", "RET-0001", "draft")
    assert (ret.from_wh, ret.to_wh, ret.tray_no, ret.loan_id) == (HOSPITAL, COMPANY, "S1", shipped_loan.id)


def test_return_lines_sum_what_the_loan_shipped_by_item_and_lot_and_leave_out_removed_lines(
    repos, user, scan, tray_s1
):
    put_in_tray(repos, user, scan, ["L2", "L2"], tray_no="S2")
    loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
    loans.remove_line(repos, loan.lines[0], "破損")  # the prefilled L1 x2 stays in the company
    for lot, source_tray in (("L2", "S2"), ("L2", "S2"), ("L1", None)):
        loans.add_loan_scan(repos, loan, scan(lot), source_tray=source_tray)
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    assert sorted(lines_of(ret)) == [("A1", "L1", 1, 0), ("A1", "L2", 2, 0)]


def test_a_loan_that_is_not_submitted_or_does_not_exist_cannot_be_returned(repos, user, tray_s1):
    draft = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
    with pytest.raises(InvalidInput):
        returns.start_return(repos, draft.id, user)
    with pytest.raises(NotFound):
        returns.start_return(repos, 9999, user)
    baseline = documents.list_documents(repos, "baseline")[0]
    with pytest.raises(NotFound):  # a document that is not a loan
        returns.start_return(repos, baseline.id, user)
    assert documents.list_documents(repos, "return") == []


def test_a_loan_takes_only_one_return_even_while_the_first_is_a_draft(repos, user, shipped_loan):
    first = returns.start_return(repos, shipped_loan.id, user)
    with pytest.raises(returns.ReturnExists) as e:
        returns.start_return(repos, shipped_loan.id, user)
    assert str(e.value) == "此借出單已建立退回單"
    returns.submit_return(repos, first, user)
    with pytest.raises(returns.ReturnExists):
        returns.start_return(repos, shipped_loan.id, user)
    assert [d.number for d in documents.list_documents(repos, "return")] == ["RET-0001"]


def test_the_split_between_returned_and_used_goes_back_to_the_same_tray_and_to_the_used_location(
    repos, user, shipped_loan
):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    assert ret.status == "submitted"
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 1}
    assert tray(repos, HOSPITAL, "S1") == {}
    assert {(b.item_code, b.lot): b.qty for b in inventory.content(repos, "已使用")} == {("A1", "L1"): 1}


def test_a_return_with_nothing_used_restores_the_tray_and_consumes_nothing(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.submit_return(repos, ret, user)
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 2}
    assert tray(repos, HOSPITAL, "S1") == {}
    assert inventory.content(repos, "已使用") == []
    assert returns.replenishment_list(repos, ret) == []


def test_everything_used_leaves_the_tray_empty_in_both_warehouses(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.set_used(repos, ret.lines[0], 2)
    returns.submit_return(repos, ret, user)
    assert tray(repos, COMPANY, "S1") == {} and tray(repos, HOSPITAL, "S1") == {}
    assert {(b.item_code, b.lot): b.qty for b in inventory.content(repos, "已使用")} == {("A1", "L1"): 2}


@pytest.mark.parametrize("bad", [-1, 3, True, "1", 1.0, None])
def test_the_used_count_must_be_a_whole_number_between_zero_and_the_loaned_count(repos, user, shipped_loan, bad):
    ret = returns.start_return(repos, shipped_loan.id, user)
    with pytest.raises(InvalidInput):
        returns.set_used(repos, ret.lines[0], bad)
    assert ret.lines[0].used_qty == 0


@pytest.mark.parametrize("ok", [0, 1, 2])
def test_the_used_count_may_be_anything_from_zero_to_the_loaned_count(repos, user, shipped_loan, ok):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.set_used(repos, ret.lines[0], ok)
    assert ret.lines[0].used_qty == ok


def test_the_replenishment_list_names_item_name_lot_and_the_consumed_count(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    assert returns.replenishment_list(repos, ret) == [("A1", "脊椎螺釘", "L1", 1)]


def test_the_replenishment_list_sums_per_item_and_lot_across_lines(repos, user, scan, tray_s1):
    put_in_tray(repos, user, scan, ["L2", "L2", "L3"], tray_no="S2")
    loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S2", user)
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    for line in ret.lines:
        returns.set_used(repos, line, line.qty)
    returns.submit_return(repos, ret, user)
    assert returns.replenishment_list(repos, ret) == [("A1", "脊椎螺釘", "L2", 2), ("A1", "脊椎螺釘", "L3", 1)]


def test_a_draft_return_has_no_replenishment_list_yet(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    with pytest.raises(returns.NotSubmitted):
        returns.replenishment_list(repos, ret)


def test_nothing_moves_before_the_return_is_submitted(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    assert tray(repos, HOSPITAL, "S1") == {("A1", "L1"): 2}
    assert tray(repos, COMPANY, "S1") == {}


def test_physical_check_needs_a_reason_and_keeps_it(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    for blank in (None, "", "   "):
        with pytest.raises(ReasonRequired):
            returns.flag_physical_check(repos, ret, blank)
    assert ret.needs_physical_check is False
    returns.flag_physical_check(repos, ret, "  照片看不清楚  ")
    assert (ret.needs_physical_check, ret.physical_check_reason) == (True, "照片看不清楚")
    with pytest.raises(InvalidInput):
        returns.flag_physical_check(repos, ret, "bad\x00reason")


def test_a_submitted_return_is_locked_and_cannot_be_submitted_again(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.submit_return(repos, ret, user)
    for act in (
        lambda: returns.submit_return(repos, ret, user),
        lambda: returns.set_used(repos, ret.lines[0], 1),
        lambda: returns.flag_physical_check(repos, ret, "x"),
    ):
        with pytest.raises(AlreadySubmitted):
            act()
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 2}  # moved exactly once


def test_the_loan_leaves_the_open_list_once_its_return_is_submitted(repos, user, shipped_loan):
    assert [d.id for d in loans.open_loans(repos)] == [shipped_loan.id]
    ret = returns.start_return(repos, shipped_loan.id, user)
    assert [d.id for d in loans.open_loans(repos)] == [shipped_loan.id]  # a draft does not return it
    returns.submit_return(repos, ret, user)
    assert loans.open_loans(repos) == []


def test_the_next_loan_of_the_tray_is_prefilled_with_what_the_return_left_in_it(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)
    nxt = loans.start_loan(repos, COMPANY, "台北長庚", "S1", user)
    assert [(l.item_code, l.lot, l.qty, l.source) for l in nxt.lines] == [("A1", "L1", 1, "prefill")]


def test_a_return_line_of_another_document_cannot_be_set(repos, user, shipped_loan):
    loan_line = shipped_loan.lines[0]
    with pytest.raises(InvalidInput):
        returns.set_used(repos, loan_line, 1)
