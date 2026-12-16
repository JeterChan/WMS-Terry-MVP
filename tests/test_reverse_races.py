"""Overlapping reversals of one movement stay consistent and never 500 (file-backed SQLite, one session per thread)."""

import pytest
from sqlalchemy import select

from app.models import Movement, User
from app.repositories import Repositories
from app.services import inventory, loans

from test_loan_races import COMPANY, filedb  # noqa: F401  (filedb is a fixture)
from test_return_races import clean, posts

HOSPITAL = "林口長庚"


def shipped_movement(filedb):
    with filedb.maker() as s:
        repos, user = Repositories(s), s.get(User, filedb.user_id)
        loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
        loans.submit_loan(repos, loan, user)
        return next(m.id for m in inventory.lot_history(repos, "L1") if m.document.kind == "loan")


def reversals(filedb):
    with filedb.maker() as s:
        return [(m.reverses_id, m.from_wh, m.to_wh, m.qty) for m in s.scalars(select(Movement).where(Movement.reverses_id.is_not(None)))]


@pytest.mark.parametrize("attempt", range(3))
def test_simultaneous_reversals_of_one_movement_write_exactly_one(filedb, attempt):
    movement_id = shipped_movement(filedb)
    codes = posts(filedb, [("POST", f"/movements/{movement_id}/reverse", {})] * 8)
    clean(codes)
    assert sorted(codes) == [303] + [409] * 7, codes
    assert reversals(filedb) == [(movement_id, HOSPITAL, COMPANY, 2)]


def test_simultaneous_reversals_of_different_movements_all_succeed(filedb):
    shipped_movement(filedb)
    with filedb.maker() as s:
        ids = [m.id for m in inventory.lot_history(Repositories(s), "L1")]
    codes = posts(filedb, [("POST", f"/movements/{i}/reverse", {}) for i in ids])
    clean(codes)
    assert codes == [303] * len(ids), codes
    assert sorted(r[0] for r in reversals(filedb)) == sorted(ids)


def test_a_reversal_racing_a_lot_page_view_never_breaks_the_page(filedb):
    movement_id = shipped_movement(filedb)
    codes = posts(filedb, [("POST", f"/movements/{movement_id}/reverse", {}), ("GET", "/lots?lot=L1", None)] * 3)
    clean(codes)
    assert sorted(codes) == [200] * 3 + [303] + [409] * 2, codes
