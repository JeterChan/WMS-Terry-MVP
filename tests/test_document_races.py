"""Edits racing a submit on inbound and baseline documents (file-backed SQLite, one session per thread).

Whatever the timing: a request answered 303 is part of what the submit moved, one that is not is
answered 409, and nothing answers 500. The same lock covers loans (see test_loan_races.py).
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import get_session, make_engine
from app.main import create_app
from app.models import Document, Movement, User
from app.repositories import Repositories
from app.services import documents
from app.services.accounts import create_user as create_account
from app.services.catalog import EcRow, bind_gtin, import_items, resolve_scan
from app.services.errors import AlreadySubmitted, NotFound

ROOT = Path(__file__).resolve().parents[1]
GTIN = "04719886972191"
COMPANY = "冠亞暫存倉"


def label(lot):
    return f"(01){GTIN}(10){lot}"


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
        import_items(repos, [EcRow("A1", "脊椎螺釘", "", {})])
        bind_gtin(repos, GTIN, "A1", user)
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
        c = TestClient(application, headers={"Origin": "http://testserver"}, raise_server_exceptions=False)
        assert c.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False).status_code == 303
        return c

    yield SimpleNamespace(maker=maker, client=client, user_id=user_id)
    engine.dispose()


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


KINDS = [
    pytest.param("inbound", "/inbound", id="inbound"),
    pytest.param("baseline", "/baseline", id="baseline"),
]


def new_document(filedb, kind, lots=("L0",)):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        if kind == "inbound":
            doc = documents.create_inbound(repos, "冠亞倉", None, user)
        else:
            doc = documents.create_baseline(repos, COMPANY, "S1", user)
        for lot in lots:
            documents.add_line(repos, doc, resolve_scan(repos, label(lot)))
        return doc.id


def state(filedb, doc_id):
    """(status, lines per lot, moved per lot)"""
    with filedb.maker() as s:
        doc = s.get(Document, doc_id)
        lines, moved = {}, {}
        for ln in doc.lines:
            lines[ln.lot] = lines.get(ln.lot, 0) + ln.qty
        for m in s.scalars(select(Movement).where(Movement.document_id == doc_id)):
            moved[m.lot] = moved.get(m.lot, 0) + m.qty
        return doc.status, lines, moved


@pytest.mark.parametrize("attempt", range(4))
@pytest.mark.parametrize("kind,prefix", KINDS)
def test_scans_racing_a_submit_never_leave_a_line_that_was_not_moved(filedb, kind, prefix, attempt):
    doc_id = new_document(filedb, kind)
    clients = [filedb.client() for _ in range(5)]
    barrier = threading.Barrier(len(clients), timeout=30)

    def go(c, i):
        def job():
            barrier.wait()
            if i == 0:
                return [c.post(f"{prefix}/{doc_id}/submit", follow_redirects=False).status_code]
            return [
                c.post(f"{prefix}/{doc_id}/scan", data={"raw": label(f"N{i}-{j}")}, follow_redirects=False).status_code
                for j in range(5)
            ]

        return job

    outcomes = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    assert not [o for o in outcomes if isinstance(o, Exception)], outcomes
    flat = [code for o in outcomes for code in o]
    assert 500 not in flat and set(flat) <= {303, 409}, flat
    assert outcomes[0] == [303]
    status, lines, moved = state(filedb, doc_id)
    assert status == "submitted" and lines == moved, (lines, moved)
    accepted = sum(code == 303 for o in outcomes[1:] for code in o)
    assert accepted == len(lines) - 1  # every 303 scan (plus the original line) is in the document


@pytest.mark.parametrize("attempt", range(4))
@pytest.mark.parametrize("kind,prefix", KINDS)
def test_a_quantity_edit_or_delete_racing_a_submit_is_either_moved_or_refused(filedb, kind, prefix, attempt):
    doc_id = new_document(filedb, kind, lots=("L0", "L1"))
    with filedb.maker() as s:
        l0, l1 = [ln.id for ln in s.get(Document, doc_id).lines]
    clients = [filedb.client() for _ in range(3)]
    barrier = threading.Barrier(3, timeout=30)

    def go(c, i):
        def job():
            barrier.wait()
            if i == 0:
                return c.post(f"{prefix}/{doc_id}/submit", follow_redirects=False).status_code
            if i == 1:
                return c.post(f"{prefix}/{doc_id}/lines/{l0}/qty", data={"qty": "5"}, follow_redirects=False).status_code
            return c.post(f"{prefix}/{doc_id}/lines/{l1}/delete", follow_redirects=False).status_code

        return job

    submit, edit, delete = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    assert submit == 303 and edit in (303, 409) and delete in (303, 409), (submit, edit, delete)
    status, lines, moved = state(filedb, doc_id)
    assert status == "submitted" and lines == moved, (lines, moved)
    assert (lines.get("L0") == 5) == (edit == 303)
    assert ("L1" not in lines) == (delete == 303)


@pytest.mark.parametrize("kind,prefix", KINDS)
def test_a_stale_view_cannot_edit_or_scan_a_document_submitted_elsewhere(filedb, kind, prefix):
    doc_id = new_document(filedb, kind)
    with filedb.maker() as a, filedb.maker() as b:
        ra, rb = Repositories(a), Repositories(b)
        doc_a = documents.get_document(ra, doc_id, kind)
        line_a = doc_a.lines[0]
        _ = (doc_a.status, line_a.document.status, line_a.qty)  # A is looking at a draft
        documents.submit_simple(rb, documents.get_document(rb, doc_id, kind), b.get(User, filedb.user_id))
        with pytest.raises(AlreadySubmitted):
            documents.set_qty(ra, line_a, 5)
        with pytest.raises(AlreadySubmitted):
            documents.delete_line(ra, line_a)
        with pytest.raises(AlreadySubmitted):
            documents.add_line(ra, doc_a, resolve_scan(ra, label("NEW")))
        with pytest.raises(AlreadySubmitted):
            documents.submit_simple(ra, doc_a, a.get(User, filedb.user_id))
    assert state(filedb, doc_id) == ("submitted", {"L0": 1}, {"L0": 1})


@pytest.mark.parametrize("kind,prefix", KINDS)
def test_editing_a_line_another_request_deleted_is_a_clean_refusal(filedb, kind, prefix):
    doc_id = new_document(filedb, kind, lots=("L0", "L1", "L2"))
    for edit, victim in ((lambda r, ln: documents.set_qty(r, ln, 3), "L0"), (documents.delete_line, "L1")):
        # a refusal rolls the session back, so each stale view gets its own pair of sessions
        with filedb.maker() as a, filedb.maker() as b:
            ra, rb = Repositories(a), Repositories(b)
            stale = next(ln for ln in documents.get_document(ra, doc_id, kind).lines if ln.lot == victim)
            _ = stale.qty  # A has loaded the line
            gone = next(ln for ln in documents.get_document(rb, doc_id, kind).lines if ln.lot == victim)
            documents.delete_line(rb, gone)
            with pytest.raises(NotFound):
                edit(ra, stale)
    assert state(filedb, doc_id)[1] == {"L2": 1}
