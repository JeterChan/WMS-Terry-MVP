"""Ticket #2 end-to-end: real uvicorn on a free port, real migrated SQLite file, real Chromium."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
NAV = ["首頁", "入庫", "期初", "換貨", "借出", "退回", "品項", "對帳", "批號查詢", "匯出", "登出"]
USERNAME, DISPLAY, PASSWORD = "e2e-user", "E2E 倉管", "correct horse battery"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    db = tmp_path_factory.mktemp("e2e") / "e2e.db"
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{db}",
        "ENV": "dev",
        "SECRET_KEY": "e2e-secret-key-not-for-prod",
    }
    run = lambda *args: subprocess.run(args, cwd=ROOT, env=env, check=True, capture_output=True, text=True)
    run(sys.executable, "-m", "alembic", "upgrade", "head")
    run(
        sys.executable, "-c",
        "from sqlalchemy.orm import Session\n"
        "from app.config import Settings\n"
        "from app.db import make_engine\n"
        "from app.repositories import Repositories\n"
        "from app.services.accounts import create_user\n"
        f"s = Session(make_engine(Settings().database_url))\n"
        f"create_user(Repositories(s), {USERNAME!r}, {DISPLAY!r}, {PASSWORD!r})\n",
    )
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError(f"uvicorn exited early:\n{proc.stdout.read()}")
            try:
                if httpx.get(base + "/login", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            raise RuntimeError("uvicorn did not come up")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _login(page: Page, base: str, password: str = PASSWORD, username: str = USERNAME):
    page.goto(base + "/login")
    page.fill("input[name=username]", username)
    page.fill("input[name=password]", password)
    page.click("button[type=submit]")


def test_anonymous_visit_is_sent_to_login_page(page: Page, live_server):
    page.goto(live_server + "/")
    expect(page).to_have_url(live_server + "/login")
    expect(page.get_by_role("heading", name="登入")).to_be_visible()
    expect(page.locator("input[name=username]")).to_be_visible()
    expect(page.locator("input[name=password]")).to_be_visible()
    expect(page.locator("nav")).to_have_count(0)


def test_wrong_password_stays_on_login_with_error(page: Page, live_server):
    _login(page, live_server, password="definitely wrong")
    expect(page).to_have_url(live_server + "/login")
    expect(page.locator(".error")).to_have_text("帳號或密碼錯誤")
    expect(page.locator("input[name=username]")).to_have_value(USERNAME)
    expect(page.locator("nav")).to_have_count(0)
    page.goto(live_server + "/")
    expect(page).to_have_url(live_server + "/login")


def test_unknown_user_gets_same_error(page: Page, live_server):
    _login(page, live_server, username="nobody")
    expect(page).to_have_url(live_server + "/login")
    expect(page.locator(".error")).to_have_text("帳號或密碼錯誤")


def test_login_shows_home_with_every_nav_item_and_logout_ends_session(page: Page, live_server):
    _login(page, live_server)
    expect(page).to_have_url(live_server + "/")
    expect(page.get_by_text(f"{DISPLAY}，您好")).to_be_visible()

    nav = page.locator("nav")
    expect(nav).to_be_visible()
    texts = [t.strip() for t in nav.locator("a, button").all_inner_texts()]
    assert texts == NAV
    for label in NAV[:-1]:
        expect(nav.get_by_role("link", name=label, exact=True)).to_be_visible()
    expect(nav.get_by_role("button", name="登出")).to_be_visible()

    # session survives a reload
    page.reload()
    expect(page).to_have_url(live_server + "/")

    # logout -> login page, home unreachable, also via back button + reload
    nav.get_by_role("button", name="登出").click()
    expect(page).to_have_url(live_server + "/login")
    expect(page.locator("nav")).to_have_count(0)
    page.goto(live_server + "/")
    expect(page).to_have_url(live_server + "/login")
    page.go_back()
    page.reload()
    expect(page).to_have_url(live_server + "/login")


def test_session_cookie_is_httponly_lax_and_copied_cookie_dies_after_logout(page: Page, live_server):
    _login(page, live_server)
    expect(page).to_have_url(live_server + "/")
    cookie = next(c for c in page.context.cookies() if c["name"] == "session")
    assert cookie["httpOnly"] is True and cookie["sameSite"] == "Lax"
    stolen = cookie["value"]
    assert httpx.get(live_server + "/", cookies={"session": stolen}, follow_redirects=False).status_code == 200

    page.get_by_role("button", name="登出").click()
    expect(page).to_have_url(live_server + "/login")
    r = httpx.get(live_server + "/", cookies={"session": stolen}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_two_browser_sessions_logout_of_one_revokes_the_other(browser, live_server):
    a, b = browser.new_context(), browser.new_context()
    try:
        pa, pb = a.new_page(), b.new_page()
        _login(pa, live_server)
        _login(pb, live_server)
        expect(pb).to_have_url(live_server + "/")
        pa.get_by_role("button", name="登出").click()
        pb.goto(live_server + "/")
        expect(pb).to_have_url(live_server + "/login")
    finally:
        a.close()
        b.close()


def test_cross_origin_post_to_live_server_is_forbidden(live_server):
    r = httpx.post(
        live_server + "/login",
        data={"username": USERNAME, "password": PASSWORD},
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert r.status_code == 403 and "set-cookie" not in r.headers
    # no Origin and no Referer at all
    assert httpx.post(live_server + "/login", data={"username": USERNAME, "password": PASSWORD}).status_code == 403


def test_static_htmx_loads_in_browser(page: Page, live_server):
    page.goto(live_server + "/login")
    assert page.evaluate("typeof window.htmx") == "object"
