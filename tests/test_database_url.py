"""Supabase hands out `postgresql://` (or the older `postgres://`) addresses; SQLAlchemy would then look for psycopg2.

The app installs psycopg 3 only, so `Settings` must turn those into `postgresql+psycopg://`.
No connection is made: only the chosen driver is checked.
"""

import pytest

from app.config import Settings
from app.db import make_engine

POOLER = "aws-0-ap-northeast-1.pooler.supabase.com:5432"


@pytest.mark.parametrize("scheme", ["postgresql", "postgres"])
def test_supabase_style_address_is_read_as_psycopg_3(scheme):
    url = Settings(database_url=f"{scheme}://postgres.abcd:pw@{POOLER}/postgres?sslmode=require").database_url
    assert url == f"postgresql+psycopg://postgres.abcd:pw@{POOLER}/postgres?sslmode=require"
    engine = make_engine(url)
    assert engine.dialect.driver == "psycopg"
    assert engine.dialect.name == "postgresql"


def test_an_explicit_driver_is_left_alone():
    url = f"postgresql+psycopg://u:p@{POOLER}/postgres"
    assert Settings(database_url=url).database_url == url


def test_sqlite_is_left_alone():
    assert Settings(database_url="sqlite:///./dev.db").database_url == "sqlite:///./dev.db"
    assert Settings().database_url == "sqlite:///./dev.db"


def test_the_password_is_not_changed_by_the_rewrite():
    # a password that itself contains the scheme text and URL-encoded characters
    raw = f"postgresql://u:postgresql%3A%2F%2Fp%40ss@{POOLER}/postgres"
    assert Settings(database_url=raw).database_url == f"postgresql+psycopg://u:postgresql%3A%2F%2Fp%40ss@{POOLER}/postgres"


def test_the_environment_variable_is_normalised_too(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@{POOLER}/postgres")
    assert Settings(_env_file=None).database_url.startswith("postgresql+psycopg://")

