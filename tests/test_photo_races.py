"""Photo uploads racing each other and the submit (file-backed SQLite, one session per thread).

Whatever the timing: an upload answered 303 is attached to the document and kept, one answered 409
(submitted first) or 400 (over the photo cap) leaves no photo and no stored file, and nothing is a 500.
"""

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
from app.models import Document, User
from app.repositories import Repositories
from app.services import documents, loans, photos
from app.services.accounts import create_user as create_account
from app.services.catalog import EcRow, bind_gtin, import_items, resolve_scan

ROOT = Path(__file__).resolve().parents[1]
GTIN = "04719886972191"
COMPANY = "冠亞暫存倉"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 40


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
        documents.add_line(repos, base, resolve_scan(repos, f"(01){GTIN}(10)L1"))
        documents.submit_simple(repos, base, user)
        user_id = user.id
    photo_dir = tmp_path / "photos"
    application = create_app(Settings(secret_key="test-secret", database_url=url, photo_dir=str(photo_dir)))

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

    yield SimpleNamespace(maker=maker, client=client, user_id=user_id, photo_dir=photo_dir)
    engine.dispose()


def run_in_threads(jobs):
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(job) for job in jobs]
        return [f.result(timeout=60) for f in futures]


def new_draft(filedb) -> int:
    with filedb.maker() as s:
        return loans.start_loan(Repositories(s), COMPANY, "林口長庚", "S1", s.get(User, filedb.user_id)).id


def attached(filedb, doc_id):
    with filedb.maker() as s:
        return sorted(p.key for p in Repositories(s).photos.for_document(doc_id))


def stored(filedb):
    return sorted(p.name for p in filedb.photo_dir.iterdir()) if filedb.photo_dir.exists() else []


def upload(client, doc_id, count=1):
    return client.post(
        f"/loans/{doc_id}/photos",
        files=[("photos", (f"{i}.jpg", JPEG, "image/jpeg")) for i in range(count)],
        follow_redirects=False,
    ).status_code


def test_simultaneous_uploads_all_succeed_and_every_file_has_a_row(filedb):
    doc_id = new_draft(filedb)
    clients = [filedb.client() for _ in range(8)]
    start = threading.Barrier(8, timeout=30)

    def go(c):
        def job():
            start.wait()
            return upload(c, doc_id, 2)

        return job

    assert run_in_threads([go(c) for c in clients]) == [303] * 8
    assert len(attached(filedb, doc_id)) == 16 and attached(filedb, doc_id) == stored(filedb)


def test_uploads_racing_the_submit_are_either_kept_or_refused_cleanly(filedb):
    doc_id = new_draft(filedb)
    clients = [filedb.client() for _ in range(7)]
    start = threading.Barrier(8, timeout=30)

    def uploader(c):
        def job():
            start.wait()
            return upload(c, doc_id)

        return job

    def submitter():
        start.wait()
        return filedb.client().post(f"/loans/{doc_id}/submit", follow_redirects=False).status_code

    *codes, submit_code = run_in_threads([uploader(c) for c in clients] + [submitter])
    assert submit_code == 303 and set(codes) <= {303, 409}, (codes, submit_code)
    assert len(attached(filedb, doc_id)) == codes.count(303)
    assert attached(filedb, doc_id) == stored(filedb)  # a refused upload left no file behind
    with filedb.maker() as s:
        assert s.get(Document, doc_id).status == "submitted"


def test_uploads_racing_for_the_last_slots_never_pass_the_cap(filedb):
    doc_id = new_draft(filedb)
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(6, timeout=30)

    def go(c):
        def job():
            start.wait()
            return upload(c, doc_id, 5)

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert sorted(codes) == [303] * 4 + [400] * 2, codes
    assert len(attached(filedb, doc_id)) == photos.MAX_PHOTOS_PER_DOCUMENT == len(stored(filedb))
