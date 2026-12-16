"""Launch check: the start command of render.yaml, run as written, serves the app behind a proxy.

Real uvicorn on a free port with ENV=prod and dummy secrets; the database is a migrated SQLite file
(the migration is part of the command), nothing is sent to Render or Supabase.
"""
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def prod_server(tmp_path_factory):
    (web,) = yaml.safe_load((ROOT / "render.yaml").read_text())["services"]
    # The command as written, except that the virtualenv of this test run (first on PATH) stands in for
    # the one `uv sync` builds on Render: `uv run --no-dev` here would try to reshape the developer's .venv.
    start = web["startCommand"].replace("uv run --frozen --no-dev ", "")
    assert start != web["startCommand"]
    assert "alembic upgrade head" in start and "--proxy-headers" in start
    db = tmp_path_factory.mktemp("launch") / "launch.db"
    plain = {v["key"]: v["value"] for v in web["envVars"] if "value" in v}
    port = _free_port()
    env = {
        **os.environ,
        **plain,
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "PORT": str(port),
        "DATABASE_URL": f"sqlite:///{db}",  # stands in for Supabase, which is not reachable from tests
        "SECRET_KEY": "launch-test-secret-" + "x" * 32,
        "SUPABASE_URL": "https://dummy.invalid",
        "SUPABASE_SERVICE_KEY": "dummy",
    }
    proc = subprocess.Popen(
        ["sh", "-c", start], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,  # the shell and the uvicorn it starts form one group, stopped together below
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
            if proc.poll() is not None:
                raise RuntimeError(f"start command exited early:\n{proc.stdout.read()}")
            try:
                if httpx.get(base + web["healthCheckPath"], timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            raise RuntimeError("start command did not come up")
        yield base, db
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)


def test_the_start_command_migrates_before_serving(prod_server):
    _, db = prod_server
    import sqlite3

    with sqlite3.connect(db) as c:
        assert c.execute("select count(*) from warehouses").fetchone()[0] == 9
        assert c.execute("select version_num from alembic_version").fetchone()[0].startswith("0004")


def test_health_check_answers_the_proxy_without_a_login(prod_server):
    base, _ = prod_server
    assert httpx.get(base + "/healthz", follow_redirects=False).json() == {"status": "ok"}


def test_a_post_forwarded_as_https_is_not_refused_as_cross_origin(prod_server):
    # What Render's proxy does: the browser talks https to the proxy, the proxy talks http to the app.
    base, _ = prod_server
    host = "wms-test.onrender.com"
    headers = {"Host": host, "X-Forwarded-Proto": "https", "Origin": f"https://{host}"}
    r = httpx.post(base + "/login", data={"username": "nobody", "password": "x"}, headers=headers, follow_redirects=False)
    assert r.status_code == 200  # the login form again (wrong account), not 403 Forbidden
    assert "帳號或密碼錯誤" in r.text


def test_without_the_forwarded_scheme_the_same_post_is_refused(prod_server):
    base, _ = prod_server
    host = "wms-test.onrender.com"
    r = httpx.post(base + "/login", data={"username": "nobody", "password": "x"},
                   headers={"Host": host, "Origin": f"https://{host}"}, follow_redirects=False)
    assert r.status_code == 403
