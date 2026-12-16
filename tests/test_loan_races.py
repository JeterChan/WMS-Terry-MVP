"""Overlapping loan requests must not crash or ship twice (file-backed SQLite, one session per thread)."""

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
from app.models import Movement, User
from app.repositories import Repositories
from app.services import documents, inventory, loans
from app.services.accounts import create_user as create_account
from app.services.catalog import EcRow, bind_gtin, import_items, resolve_scan

ROOT = Path(__file__).resolve().parents[1]
GTIN = "04719886972191"
COMPANY = "冠亞暫存倉"


def scan(repos, lot):
    return resolve_scan(repos, f"(01){GTIN}(10){lot}")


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
        base = documents.create_baseline(repos, COMPANY, "S1", user)
        for lot in ("L1", "L1"):
            documents.add_line(repos, base, scan(repos, lot))
        documents.submit_simple(repos, base, user)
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


def new_draft(filedb, to="林口長庚"):
    with filedb.maker() as s:
        repos = Repositories(s)
        return loans.start_loan(repos, COMPANY, to, "S1", s.get(User, filedb.user_id)).id


def loan_movements(filedb):
    with filedb.maker() as s:
        return list(s.scalars(select(Movement).where(Movement.to_tray == "S1", Movement.to_wh != COMPANY)))


def test_simultaneous_loan_creates_all_succeed_with_unique_numbers(filedb):
    clients = [filedb.client() for _ in range(8)]
    start = threading.Barrier(8, timeout=30)

    def go(c):
        def job():
            start.wait()
            return c.post(
                "/loans", data={"from_wh": COMPANY, "to_wh": "林口長庚", "tray_no": "S1"}, follow_redirects=False
            ).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert codes == [303] * 8, codes
    with filedb.maker() as s:
        numbers = [d.number for d in documents.list_documents(Repositories(s), "loan")]
    assert sorted(numbers) == [f"OUT-{i:04d}" for i in range(1, 9)]


def test_simultaneous_submits_of_one_loan_ship_once(filedb):
    loan_id = new_draft(filedb)
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(6, timeout=30)

    def go(c):
        def job():
            start.wait()
            return c.post(f"/loans/{loan_id}/submit", follow_redirects=False).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert 500 not in codes and not [c for c in codes if isinstance(c, Exception)], codes
    assert sorted(codes).count(303) == 1 and set(codes) <= {303, 409}, codes
    assert [m.qty for m in loan_movements(filedb)] == [2]


@pytest.mark.parametrize("attempt", range(5))
def test_simultaneous_submits_of_two_loans_for_one_tray_ship_it_only_once(filedb, attempt):
    drafts = [new_draft(filedb, "林口長庚"), new_draft(filedb, "台北長庚")]
    clients = [filedb.client() for _ in drafts]
    start = threading.Barrier(2, timeout=30)

    def go(c, loan_id):
        def job():
            start.wait()
            r = c.post(f"/loans/{loan_id}/submit", follow_redirects=False)
            return r.status_code, r.text

        return job

    outcomes = run_in_threads([go(c, d) for c, d in zip(clients, drafts)])
    assert not [o for o in outcomes if isinstance(o, Exception)], outcomes
    codes = sorted(code for code, _ in outcomes)
    assert codes == [303, 409], codes
    refused = next(text for code, text in outcomes if code == 409)
    assert "出貨盤 S1 目前在" in refused
    assert sum(m.qty for m in loan_movements(filedb)) == 2  # shipped once, not twice
    with filedb.maker() as s:
        repos = Repositories(s)
        assert {b.lot: b.qty for b in inventory.tray_content(repos, COMPANY, "S1")} == {}
        statuses = sorted(documents.get_document(repos, d, "loan").status for d in drafts)
    assert statuses == ["draft", "submitted"]


def test_simultaneous_rescans_never_confirm_more_than_was_prefilled(filedb):
    loan_id = new_draft(filedb)
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(6, timeout=30)
    raw = f"(01){GTIN}(10)L1"

    def go(c):
        def job():
            start.wait()
            return c.post(f"/loans/{loan_id}/scan", data={"raw": raw}, follow_redirects=False).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert codes == [303] * 6, codes
    with filedb.maker() as s:
        lines = documents.get_document(Repositories(s), loan_id, "loan").lines
    prefill = [l for l in lines if l.source == "prefill"]
    assert [(l.qty, l.confirmed_qty) for l in prefill] == [(2, 2)]
    assert sum(l.qty for l in lines if l.source == "scan") == 4  # the other four are real extra pieces
