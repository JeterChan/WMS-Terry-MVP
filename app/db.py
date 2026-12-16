from collections.abc import Iterator

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import Settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True)


_sessionmaker: sessionmaker[Session] | None = None


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = sessionmaker(make_engine(Settings().database_url))
    session = _sessionmaker()
    try:
        yield session
    finally:
        session.close()
