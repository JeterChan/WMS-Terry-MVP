"""Return drafts: content that no longer matches what the loan shipped is refused, a draft can be discarded."""

import pytest

from app.services import inventory, returns
from app.services.errors import AlreadySubmitted, StaleDraft

from test_svc_loans import tray, tray_s1  # noqa: F401  (tray_s1 is a fixture)
from test_svc_returns import HOSPITAL, shipped_loan  # noqa: F401  (shipped_loan is a fixture)


def correct_the_loan(repos, user, loan):
    """One shipped piece was recorded wrongly and is reversed."""
    inventory.reverse(repos, repos.movements.by_document(loan.id)[0], user)


def test_a_return_draft_whose_loan_was_corrected_since_it_was_opened_is_refused(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    correct_the_loan(repos, user, shipped_loan)
    before = tray(repos, HOSPITAL, "S1")

    with pytest.raises(StaleDraft, match="丟棄草稿"):
        returns.submit_return(repos, ret, user)

    assert returns.get_return(repos, ret.id).status == "draft"
    assert tray(repos, HOSPITAL, "S1") == before


def test_a_discarded_draft_takes_no_more_writes_and_the_loan_can_be_returned_again(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)

    returns.discard_draft(repos, ret)

    assert ret.status == "discarded"
    assert returns.draft_returns(repos) == []
    assert [d.number for d in returns.open_loans(repos)] == [shipped_loan.number]
    for write in (
        lambda: returns.set_used(repos, ret.lines[0], 1),
        lambda: returns.flag_physical_check(repos, ret, "看不清楚"),
        lambda: returns.submit_return(repos, ret, user),
        lambda: returns.discard_draft(repos, ret),
    ):
        with pytest.raises(AlreadySubmitted, match="丟棄"):
            write()
    again = returns.start_return(repos, shipped_loan.id, user)
    assert again.number == "RET-0002"
    with pytest.raises(returns.ReturnExists):
        returns.start_return(repos, shipped_loan.id, user)


def test_a_submitted_return_cannot_be_discarded(repos, user, shipped_loan):
    ret = returns.start_return(repos, shipped_loan.id, user)
    returns.submit_return(repos, ret, user)

    with pytest.raises(AlreadySubmitted, match="已送出"):
        returns.discard_draft(repos, ret)
