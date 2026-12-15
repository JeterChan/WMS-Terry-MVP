"""Overlapping requests on the loan rules (移出此件, borrowing, expiry reasons) stay consistent and never 500."""

import threading

import pytest
from sqlalchemy import select

from app.models import DocumentLine, Movement
from app.repositories import Repositories
from app.services import documents

from test_loan_races import COMPANY, GTIN, filedb, new_draft, run_in_threads  # noqa: F401  (filedb is a fixture)


def posts(filedb, jobs):
    """Run (path, data) posts at the same moment, one client each; returns the status codes."""
    clients = [filedb.client() for _ in jobs]
    start = threading.Barrier(len(jobs), timeout=30)

    def go(c, path, data):
        def job():
            start.wait()
            return c.post(path, data=data, follow_redirects=False).status_code

        return job

    return run_in_threads([go(c, path, data) for c, (path, data) in zip(clients, jobs)])


def lines_of(filedb, loan_id):
    with filedb.maker() as s:
        return [
            (l.source, l.removed, l.qty, l.confirmed_qty, l.source_tray)
            for l in documents.get_document(Repositories(s), loan_id, "loan").lines
        ]


def shipped_to_hospital(filedb):
    with filedb.maker() as s:
        return sum(m.qty for m in s.scalars(select(Movement).where(Movement.to_wh != COMPANY, Movement.to_tray == "S1")))


def prefill_line_id(filedb, loan_id):
    with filedb.maker() as s:
        return s.scalars(select(DocumentLine).where(DocumentLine.document_id == loan_id)).first().id


def clean(codes):
    assert not [c for c in codes if isinstance(c, Exception)] and 500 not in codes, codes


def loose_removed(filedb):
    with filedb.maker() as s:
        return sum(
            m.qty for m in s.scalars(select(Movement).where(Movement.to_wh == COMPANY, Movement.to_tray.is_(None)))
        )


@pytest.mark.parametrize("attempt", range(4))
def test_a_removal_racing_a_submit_is_either_part_of_the_shipment_or_refused(filedb, attempt):
    loan_id = new_draft(filedb)
    line_id = prefill_line_id(filedb, loan_id)
    codes = posts(
        filedb,
        [(f"/loans/{loan_id}/submit", {}), (f"/loans/{loan_id}/lines/{line_id}/remove", {"reason": "破損"})],
    )
    clean(codes)
    submit, remove = codes
    removed = lines_of(filedb, loan_id)[0][1]
    assert removed == (remove == 303)
    if remove == 303:  # the removal came first: nothing is left to ship
        assert submit == 400 and shipped_to_hospital(filedb) == 0 and loose_removed(filedb) == 0
    else:  # the submit came first and shipped the line; the removal was refused
        assert (submit, remove) == (303, 409) and shipped_to_hospital(filedb) == 2


def test_a_removal_racing_a_submit_with_another_line_ships_exactly_what_was_left(filedb):
    loan_id = new_draft(filedb)
    line_id = prefill_line_id(filedb, loan_id)
    c = filedb.client()
    assert c.post(f"/loans/{loan_id}/scan", data={"raw": f"(01){GTIN}(10)EXTRA"}, follow_redirects=False).status_code == 303
    codes = posts(
        filedb,
        [(f"/loans/{loan_id}/submit", {}), (f"/loans/{loan_id}/lines/{line_id}/remove", {"reason": "其他"})],
    )
    clean(codes)
    submit, remove = codes
    assert submit == 303 and remove in (303, 409), codes
    removed = lines_of(filedb, loan_id)[0][1]
    assert removed == (remove == 303)
    assert shipped_to_hospital(filedb) == (1 if removed else 3)
    assert loose_removed(filedb) == (2 if removed else 0)


def test_two_removals_of_one_line_at_once_remove_it_once(filedb):
    loan_id = new_draft(filedb)
    line_id = prefill_line_id(filedb, loan_id)
    codes = posts(filedb, [(f"/loans/{loan_id}/lines/{line_id}/remove", {"reason": "破損"})] * 4)
    clean(codes)
    assert sorted(codes) == [303, 400, 400, 400], codes
    assert lines_of(filedb, loan_id)[0][1] is True


def test_rescans_racing_a_removal_either_confirm_the_line_or_become_added_pieces(filedb):
    loan_id = new_draft(filedb)
    line_id = prefill_line_id(filedb, loan_id)
    raw = f"(01){GTIN}(10)L1"
    codes = posts(
        filedb,
        [(f"/loans/{loan_id}/scan", {"raw": raw})] * 5 + [(f"/loans/{loan_id}/lines/{line_id}/remove", {"reason": "破損"})],
    )
    clean(codes)
    assert codes[:5] == [303] * 5 and codes[5] == 303, codes
    lines = lines_of(filedb, loan_id)
    prefill = next(l for l in lines if l[0] == "prefill")
    assert prefill[1] is True  # removed
    added = sum(l[2] for l in lines if l[0] == "scan")
    assert prefill[3] + added == 5  # every scan either confirmed the line before it went or was added
    assert prefill[3] <= 2


@pytest.mark.parametrize("attempt", range(3))
def test_borrowing_scans_racing_a_submit_are_all_shipped_or_all_refused(filedb, attempt):
    loan_id = new_draft(filedb)
    raw = f"(01){GTIN}(10)B1"
    codes = posts(
        filedb,
        [(f"/loans/{loan_id}/submit", {})] + [(f"/loans/{loan_id}/scan", {"raw": raw, "source_tray": "S2"})] * 4,
    )
    clean(codes)
    assert codes[0] == 303 and set(codes[1:]) <= {303, 409}, codes
    accepted = codes[1:].count(303)
    with filedb.maker() as s:
        from_s2 = sum(m.qty for m in s.scalars(select(Movement).where(Movement.from_tray == "S2")))
    assert from_s2 == accepted
    assert sum(l[2] for l in lines_of(filedb, loan_id) if l[4] == "S2") == accepted


def test_expiry_prompts_and_reasons_arriving_together_never_crash(filedb):
    loan_id = new_draft(filedb)
    raw = f"(01){GTIN}(10)E1(17)200101"
    codes = posts(
        filedb,
        [(f"/loans/{loan_id}/scan", {"raw": raw})] * 3 + [(f"/loans/{loan_id}/scan", {"raw": raw, "expiry_reason": "急件"})] * 3,
    )
    clean(codes)
    assert codes[:3] == [400] * 3 and codes[3:] == [303] * 3, codes
    added = [l for l in lines_of(filedb, loan_id) if l[0] == "scan"]
    assert sum(l[2] for l in added) == 3
