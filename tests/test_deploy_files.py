"""The files that make a Render deploy work, read as data: render.yaml and .env.example.

Nothing is deployed and nothing talks to Render or Supabase. Every secret used here is a dummy.
"""

import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
SECRETS = {"DATABASE_URL", "SECRET_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_KEY"}
DUMMY_SECRETS = {
    "DATABASE_URL": "postgresql://postgres.dummy:dummy@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres?sslmode=require",
    "SECRET_KEY": "k" * 48,
    "SUPABASE_URL": "https://dummy.supabase.co",
    "SUPABASE_SERVICE_KEY": "dummy-service-key",
}


@pytest.fixture(scope="module")
def service() -> dict:
    blueprint = yaml.safe_load((ROOT / "render.yaml").read_text())
    (web,) = blueprint["services"]
    return web


@pytest.fixture(scope="module")
def env_vars(service) -> dict[str, dict]:
    return {v["key"]: v for v in service["envVars"]}


def _env_example() -> dict[str, str]:
    values = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


# ---- render.yaml ---------------------------------------------------------------------------------


def test_render_blueprint_is_one_python_web_service(service):
    assert service["type"] == "web"
    assert service["runtime"] == "python"


def test_build_installs_the_locked_dependencies_with_uv(service):
    build = service["buildCommand"]
    assert "uv sync" in build
    assert "--frozen" in build  # exactly what uv.lock says
    assert "--no-dev" in build  # no pytest or playwright on the server


def test_start_runs_the_migrations_and_then_the_server_behind_the_proxy(service):
    start = service["startCommand"]
    assert "alembic upgrade head" in start
    assert "uvicorn app.main:app" in start
    assert start.index("alembic upgrade head") < start.index("uvicorn")
    assert "&&" in start.split("uvicorn")[0]  # a failed migration stops the start
    assert "--proxy-headers" in start  # else the app sees http and the CSRF origin check refuses every POST
    assert "--forwarded-allow-ips" in start
    assert "--host 0.0.0.0" in start
    assert "--port $PORT" in start


def test_render_polls_the_health_endpoint(service):
    assert service["healthCheckPath"] == "/healthz"


def test_secrets_are_declared_but_never_given_a_value(env_vars):
    for name in SECRETS:
        assert env_vars[name].get("sync") is False, name
        assert "value" not in env_vars[name], name
        assert "generateValue" not in env_vars[name], name


def test_the_plain_settings_are_fixed_in_the_file(env_vars):
    assert env_vars["ENV"]["value"] == "prod"
    assert env_vars["PHOTO_BACKEND"]["value"] == "supabase"
    assert env_vars["SUPABASE_BUCKET"]["value"] == "photos"


def test_every_setting_the_app_reads_is_handled_by_the_blueprint(env_vars):
    # PHOTO_DIR only belongs to the local photo backend, which prod refuses.
    handled = set(env_vars) | {"PHOTO_DIR"}
    assert {name.upper() for name in Settings.model_fields} <= handled


def test_the_blueprint_holds_nothing_but_known_settings_and_no_secret_looking_value(service, env_vars):
    assert set(env_vars) <= {name.upper() for name in Settings.model_fields} | {"PYTHON_VERSION"}
    # comments may show the shape of an address; no value may hold one
    values = " ".join(str(v.get("value", "")) for v in env_vars.values()) + service["buildCommand"] + service["startCommand"]
    for needle in ("supabase.co", "postgresql://", "postgres://", "eyJ"):
        assert needle not in values


def test_the_python_version_matches_the_project(env_vars):
    pinned = (ROOT / ".python-version").read_text().strip()
    assert str(env_vars["PYTHON_VERSION"]["value"]).startswith(pinned)


def test_prod_starts_from_the_blueprint_values_plus_dummy_secrets(env_vars):
    plain = {k: v["value"] for k, v in env_vars.items() if "value" in v and k in {n.upper() for n in Settings.model_fields}}
    settings = Settings(_env_file=None, **{**plain, **DUMMY_SECRETS})
    assert settings.env == "prod"
    assert settings.database_url.startswith("postgresql+psycopg://")  # as Supabase shows it, read as psycopg 3
    app = create_app(settings)
    https = TestClient(app, base_url="https://wms.onrender.com")
    assert https.get("/healthz").json() == {"status": "ok"}
    login = https.get("/login")
    assert login.status_code == 200
    assert "wms.onrender.com" not in login.text and "dummy" not in login.text


def test_prod_from_the_blueprint_refuses_to_start_without_a_strong_secret(env_vars):
    plain = {k: v["value"] for k, v in env_vars.items() if "value" in v and k in {n.upper() for n in Settings.model_fields}}
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(Settings(_env_file=None, **{**plain, **DUMMY_SECRETS, "SECRET_KEY": "short"}))


# ---- .env.example --------------------------------------------------------------------------------


def test_env_example_lists_every_setting():
    assert {name.upper() for name in Settings.model_fields} <= set(_env_example())


def test_env_example_is_readable_by_settings_and_describes_a_dev_setup():
    settings = Settings(_env_file=ROOT / ".env.example")
    assert settings.env == "dev"
    assert settings.photo_backend == "local"
    assert settings.database_url.startswith("sqlite")


def test_env_example_holds_no_working_secret():
    values = _env_example()
    assert values["SECRET_KEY"] in {"dev", "change-me"} or "change" in values["SECRET_KEY"]
    assert values["SUPABASE_SERVICE_KEY"] == ""
    # copying the file to prod unchanged must not start
    with pytest.raises(RuntimeError):
        create_app(Settings(_env_file=ROOT / ".env.example", env="prod"))


def test_env_is_git_ignored_and_the_example_is_not():
    def ignored(path: str) -> bool:
        return subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode == 0

    assert ignored(".env")
    assert not ignored(".env.example")
