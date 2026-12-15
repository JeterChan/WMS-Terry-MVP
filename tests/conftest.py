import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import User
from app.repositories import Repositories
from app.seed import seed_warehouses
from app.services.accounts import create_user as create_account


@pytest.fixture
def session():
    # One shared in-memory SQLite database for the whole test, also usable
    # from the TestClient's worker threads.
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        seed_warehouses(s)
        yield s


@pytest.fixture
def repos(session):
    return Repositories(session)


@pytest.fixture
def user(session):
    u = User(username="tester", display_name="Tester")
    session.add(u)
    session.commit()
    return u


@pytest.fixture
def user_with_password(repos):
    return create_account(repos, "alice", "Alice", "pw")


@pytest.fixture
def app(session, tmp_path):
    from app.config import Settings
    from app.db import get_session
    from app.main import create_app

    application = create_app(Settings(secret_key="test-secret", database_url="sqlite://", photo_dir=str(tmp_path / "photos")))

    def use_test_session():
        yield session

    application.dependency_overrides[get_session] = use_test_session
    return application


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient

    # Browsers send Origin on POSTs; same-origin by default.
    return TestClient(app, headers={"Origin": "http://testserver"})


@pytest.fixture
def logged_in_client(client, user_with_password):
    r = client.post(
        "/login",
        data={"username": "alice", "password": "pw"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return client


GTIN = "04719886972191"


@pytest.fixture
def bound_item(repos, user):
    """Master item A1 whose GTIN 04719886972191 is already bound."""
    from app.services.catalog import EcRow, bind_gtin, import_items

    import_items(repos, [EcRow("A1", "脊椎螺釘", "6.0x50", {})])
    bind_gtin(repos, GTIN, "A1", user)
    return "A1"


@pytest.fixture
def scan(repos):
    """scan(lot, exp="YYMMDD"|None, gtin=GTIN) -> ScanResult, as the scanner gun would give it."""
    from app.services.catalog import resolve_scan

    def _scan(lot, exp=None, gtin=GTIN):
        label = f"(01){gtin}(10){lot}" + (f"(17){exp}" if exp else "")
        return resolve_scan(repos, label)

    return _scan
