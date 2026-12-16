"""Overlapping requests on returns stay consistent and never 500 (file-backed SQLite, one session per thread)."""

import threading

import pytest
from sqlalchemy import select

from app.models import Document, DocumentLine, Movement, User
from app.repositories import Repositories
from app.services import documents, inventory, loans, returns

from test_loan_races import COMPANY, GTIN, filedb, new_draft, run_in_threads, scan  # noqa: F401  (filedb is a fixture)

HOSPITAL = "林口長庚"


def posts(filedb, jobs):
    """Run (method, path, data) requests at the same moment, one client each; returns the status codes."""
    clients = [filedb.client() for _ in jobs]
    start = threading.Barrier(len(jobs), timeout=30)

    def go(c, method, path, data):
        def job():
            start.wait()
            if method == "GET":
                return c.get(path, follow_redirects=False).status_code
            return c.post(path, data=data, follow_redirects=False).status_code

        return job

    return run_in_threads([go(c, *job) for c, job in zip(clients, jobs)])


def clean(codes):
    assert not [c for c in codes if isinstance(c, Exception)] and 500 not in codes, codes


def ship(filedb):
    """Submit a loan of S1 to the hospital; returns its id."""
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
        loans.submit_loan(repos, loan, user)
        return loan.id


def new_return(filedb, loan_id):
    with filedb.maker() as s:
        return returns.start_return(Repositories(s), loan_id, s.get(User, filedb.user_id)).id


def where(filedb):
    """(company S1 content, hospital S1 content, 已使用 content) as {lot: qty}."""
    with filedb.maker() as s:
        repos = Repositories(s)
        lots = lambda bs: {b.lot: b.qty for b in bs}  # noqa: E731
        return (
            lots(inventory.tray_content(repos, COMPANY, "S1")),
            lots(inventory.tray_content(repos, HOSPITAL, "S1")),
            lots(inventory.content(repos, "已使用")),
        )


def return_docs(filedb):
    with filedb.maker() as s:
        return [(d.number, d.status) for d in s.scalars(select(Document).where(Document.kind == "return"))]


@pytest.mark.parametrize("attempt", range(3))
def test_simultaneous_returns_for_one_loan_create_exactly_one(filedb, attempt):
    loan_id = ship(filedb)
    codes = posts(filedb, [("POST", "/returns", {"loan_id": str(loan_id)})] * 8)
    clean(codes)
    assert sorted(codes) == [303] + [409] * 7, codes
    assert return_docs(filedb) == [("RET-0001", "draft")]


def test_simultaneous_returns_for_different_loans_all_succeed_with_unique_numbers(filedb):
    first = ship(filedb)
    with filedb.maker() as s:  # a second tray, shipped to another hospital
        repos, user = Repositories(s), s.get(User, filedb.user_id)
        base = documents.create_baseline(repos, COMPANY, "S2", user)
        documents.add_line(repos, base, scan(repos, "L9"))
        documents.submit_simple(repos, base, user)
        other = loans.start_loan(repos, COMPANY, "台北長庚", "S2", user)
        loans.submit_loan(repos, other, user)
        other_id = other.id
    codes = posts(filedb, [("POST", "/returns", {"loan_id": str(i)}) for i in (first, other_id)])
    assert codes == [303, 303], codes
    assert sorted(n for n, _ in return_docs(filedb)) == ["RET-0001", "RET-0002"]


@pytest.mark.parametrize("attempt", range(3))
def test_simultaneous_submits_of_one_return_move_the_tray_once(filedb, attempt):
    ret_id = new_return(filedb, ship(filedb))
    codes = posts(filedb, [("POST", f"/returns/{ret_id}/submit", {})] * 6)
    clean(codes)
    assert sorted(codes) == [303] + [409] * 5, codes
    assert where(filedb) == ({"L1": 2}, {}, {})


@pytest.mark.parametrize("attempt", range(4))
def test_a_used_count_racing_the_submit_is_either_counted_or_refused(filedb, attempt):
    ret_id = new_return(filedb, ship(filedb))
    with filedb.maker() as s:
        line_id = s.scalars(select(DocumentLine).where(DocumentLine.document_id == ret_id)).first().id
    submit, used = posts(
        filedb, [("POST", f"/returns/{ret_id}/submit", {}), ("POST", f"/returns/{ret_id}/lines/{line_id}/used", {"used": "2"})]
    )
    assert submit == 303 and used in (303, 409), (submit, used)
    # whatever the line says afterwards is exactly what was moved
    with filedb.maker() as s:
        saved = s.get(DocumentLine, line_id).used_qty
    assert saved == (2 if used == 303 else 0)
    assert where(filedb) == (({"L1": 2 - saved} if saved < 2 else {}), {}, ({"L1": saved} if saved else {}))


@pytest.mark.parametrize("attempt", range(3))
def test_physical_check_racing_the_submit_never_errors(filedb, attempt):
    ret_id = new_return(filedb, ship(filedb))
    submit, flag = posts(
        filedb, [("POST", f"/returns/{ret_id}/submit", {}), ("POST", f"/returns/{ret_id}/physical-check", {"reason": "看不清楚"})]
    )
    assert submit == 303 and flag in (303, 409), (submit, flag)
    with filedb.maker() as s:
        assert s.get(Document, ret_id).needs_physical_check == (flag == 303)


@pytest.mark.parametrize("attempt", range(4))
def test_an_older_loan_draft_of_the_tray_racing_the_return_submit_ships_only_after_the_tray_is_home(filedb, attempt):
    older = new_draft(filedb, "台北長庚")  # prefilled L1 x2 while the tray was still at home
    loan_id = ship(filedb)  # a second loan ships first, so the older draft is blocked until the return
    ret_id = new_return(filedb, loan_id)
    submit_return, submit_loan = posts(
        filedb, [("POST", f"/returns/{ret_id}/submit", {}), ("POST", f"/loans/{older}/submit", {})]
    )
    assert submit_return == 303 and submit_loan in (303, 409), (submit_return, submit_loan)
    company, hospital, _ = where(filedb)
    if submit_loan == 409:  # refused: the tray came home and stayed there
        assert (company, hospital) == ({"L1": 2}, {})
    else:  # it went out again after the return: the tray is at the other hospital, never in both places
        assert company == {}
        with filedb.maker() as s:
            at_other = {b.lot: b.qty for b in inventory.tray_content(Repositories(s), "台北長庚", "S1")}
        assert hospital == {} and at_other == {"L1": 2}


@pytest.mark.parametrize("attempt", range(4))
def test_a_new_loan_of_the_tray_racing_the_return_submit_is_refused_or_prefilled_with_the_returned_content(
    filedb, attempt
):
    ret_id = new_return(filedb, ship(filedb))
    with filedb.maker() as s:
        line_id = s.scalars(select(DocumentLine).where(DocumentLine.document_id == ret_id)).first().id
    with filedb.maker() as s:
        returns.set_used(Repositories(s), s.get(DocumentLine, line_id), 1)
    submit, new_loan = posts(
        filedb,
        [("POST", f"/returns/{ret_id}/submit", {}), ("POST", "/loans", {"from_wh": COMPANY, "to_wh": "台北長庚", "tray_no": "S1"})],
    )
    assert submit == 303 and new_loan in (303, 409), (submit, new_loan)
    with filedb.maker() as s:
        new = [d for d in s.scalars(select(Document).where(Document.kind == "loan")) if d.number == "OUT-0002"]
        if new_loan == 409:
            assert new == []
        else:  # prefilled from the tray as the return left it
            assert [(l.lot, l.qty) for l in new[0].lines] == [("L1", 1)]
    assert where(filedb)[:2] == ({"L1": 1}, {})


def test_the_movements_of_a_return_always_balance_the_shipment(filedb):
    ret_id = new_return(filedb, ship(filedb))
    posts(filedb, [("POST", f"/returns/{ret_id}/submit", {})] * 4)
    with filedb.maker() as s:
        moved = s.scalars(select(Movement).where(Movement.document_id == ret_id)).all()
    assert sum(m.qty for m in moved) == 2
