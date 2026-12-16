"""Overlapping baseline requests must not crash or double-count (file-backed SQLite, one session per thread)."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import get_session, make_engine
from app.main import create_app
from app.models import User
from app.repositories import Repositories
from app.services import documents, inventory
from app.services.accounts import create_user as create_account
from app.services.catalog import EcRow, bind_gtin, import_items, resolve_scan

ROOT = Path(__file__).resolve().parents[1]
GTIN = "04719886972191"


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


def test_simultaneous_baseline_creates_all_succeed_with_unique_numbers(filedb):
    clients = [filedb.client() for _ in range(8)]
    start = threading.Barrier(8, timeout=30)

    def go(c, i):
        def job():
            start.wait()
            return c.post(
                "/baseline", data={"to_wh": "冠亞暫存倉", "tray_no": f"S{i}"}, follow_redirects=False
            ).status_code

        return job

    codes = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    assert codes == [303] * 8, codes
    with filedb.maker() as s:
        numbers = [d.number for d in documents.list_documents(Repositories(s), "baseline")]
    assert sorted(numbers) == [f"BASE-{i:04d}" for i in range(1, 9)]


def test_simultaneous_baseline_submits_fill_the_tray_exactly_once(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        doc = documents.create_baseline(repos, "冠亞暫存倉", "S1", user)
        for lot in ("L1", "L2"):
            documents.add_line(repos, doc, resolve_scan(repos, f"(01){GTIN}(10){lot}"))
        doc_id = doc.id
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(6, timeout=30)

    def go(c):
        def job():
            start.wait()
            return c.post(f"/baseline/{doc_id}/submit", follow_redirects=False).status_code

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert 500 not in codes and not [c for c in codes if isinstance(c, Exception)], codes
    assert sorted(codes).count(303) == 1 and set(codes) <= {303, 409}, codes
    with filedb.maker() as s:
        content = inventory.tray_content(Repositories(s), "冠亞暫存倉", "S1")
        assert {(b.lot): b.qty for b in content} == {"L1": 1, "L2": 1}
