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
