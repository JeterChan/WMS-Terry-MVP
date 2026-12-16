"""Loan drafts: stale content is refused at submit, a draft can be discarded, a scan can be undone."""

import pytest

from app.services import documents, inventory, loans
from app.services.errors import AlreadySubmitted, InvalidInput, StaleDraft
from tests.test_svc_loans import COMPANY, put_in_tray, start, stock_loose, tray


@pytest.fixture
def tray_s1(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["L1", "L1"])


def test_a_draft_whose_tray_changed_since_it_was_opened_is_refused(repos, user, scan, tray_s1):
    loan = start(repos, user)
    put_in_tray(repos, user, scan, ["L2"])  # the tray now holds more than the draft prefilled

    with pytest.raises(StaleDraft, match="丟棄草稿"):
        loans.submit_loan(repos, loan, user)

    assert documents.get_document(repos, loan.id, "loan").status == "draft"
    assert tray(repos, "林口長庚", "S1") == {}


def test_a_removed_line_does_not_make_a_draft_stale(repos, user, tray_s1):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, _scan(repos, "L9"))
    loans.remove_line(repos, loan.lines[0], "破損")

    loans.submit_loan(repos, loan, user)

    assert tray(repos, "林口長庚", "S1") == {("A1", "L9"): 1}


def _scan(repos, lot):
    from app.services.catalog import resolve_scan

    return resolve_scan(repos, f"(01)04719886972191(10){lot}")


def test_a_discarded_draft_takes_no_more_writes_and_leaves_the_draft_list(repos, user, scan, tray_s1):
    loan = start(repos, user)

    loans.discard_draft(repos, loan)

    assert loan.status == "discarded"
    assert loans.draft_loans(repos) == []
    for write in (
        lambda: loans.add_loan_scan(repos, loan, scan("L1")),
        lambda: loans.remove_line(repos, loan.lines[0], "破損"),
        lambda: loans.submit_loan(repos, loan, user),
        lambda: loans.discard_draft(repos, loan),
    ):
        with pytest.raises(AlreadySubmitted, match="丟棄"):
            write()
    assert start(repos, user).number == "OUT-0002"  # the number is not reused


def test_a_submitted_loan_cannot_be_discarded(repos, user, tray_s1):
    loan = start(repos, user)
    loans.submit_loan(repos, loan, user)

    with pytest.raises(AlreadySubmitted, match="已送出"):
        loans.discard_draft(repos, loan)


def test_undoing_a_rescan_takes_the_confirmation_back(repos, user, scan, tray_s1):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, scan("L1"))
    assert line.confirmed_qty == 1

    loans.undo_scan(repos, line)

    assert [(l.qty, l.confirmed_qty) for l in loan.lines] == [(2, 0)]
    with pytest.raises(InvalidInput):
        loans.undo_scan(repos, loan.lines[0])


def test_undoing_an_added_piece_deletes_its_line(repos, user, scan, tray_s1):
    stock_loose(repos, user, scan, ["L3"])
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, scan("L3"))

    loans.undo_scan(repos, line)

    assert [l.lot for l in loan.lines] == ["L1"]
