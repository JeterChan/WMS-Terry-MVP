import pytest

from app.config import Settings
from app.main import create_app


def test_prod_refuses_default_secret_key():
    with pytest.raises(RuntimeError):
        create_app(Settings(env="prod", secret_key="dev"))


def test_prod_refuses_short_secret_key():
    with pytest.raises(RuntimeError):
        create_app(Settings(env="prod", secret_key="x" * 31))


def test_prod_accepts_long_secret_key():
    create_app(Settings(env="prod", secret_key="x" * 32, photo_backend="supabase", supabase_url="https://x.supabase.co", supabase_service_key="k"))


def test_dev_allows_default_secret_key():
    create_app(Settings(env="dev", secret_key="dev"))
