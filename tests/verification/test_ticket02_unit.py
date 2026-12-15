"""Independent verification of ticket #2 (login skeleton): unit / HTTP-level cases.

Complements the implementer's tests; see docs/test-plans/ticket-02.md for the mapping.
"""
import ast
import hashlib
import inspect
import re
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Base, get_session, make_engine
from app.main import create_app
from app.seed import WAREHOUSES

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
NAV = ["首頁", "入庫", "期初", "換貨", "借出", "退回", "品項", "對帳", "批號查詢", "匯出", "登出"]
NAV_HREFS = ["/", "/inbound", "/baseline", "/exchange", "/loans", "/returns",
             "/items", "/reconcile", "/lots", "/export"]


# --------------------------------------------------------------- migration / seed


@pytest.fixture
def migrated_url(tmp_path):
    url = f"sqlite:///{tmp_path}/v.db"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    return url


def test_migration_seeds_exactly_the_specified_warehouses_with_kinds_and_pairing(migrated_url):
    with make_engine(migrated_url).connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.exec_driver_sql(
            "select code, kind, paired_with from warehouses")}
    assert rows == {
        "冠亞倉": ("supplier", "冠亞暫存倉"),
        "天誠倉": ("supplier", "天誠寄存倉"),
        "冠亞暫存倉": ("company", None),
        "天誠寄存倉": ("company", None),
        "林口長庚": ("hospital", None),
        "台北長庚": ("hospital", None),
        "基隆長庚": ("hospital", None),
        "已使用": ("consumed", None),
        "期初": ("opening", None),
    }


def test_migration_creates_every_model_table_and_column(migrated_url):
    insp = sa_inspect(make_engine(migrated_url))
    for table in Base.metadata.sorted_tables:
        assert insp.has_table(table.name), table.name
        cols = {c["name"] for c in insp.get_columns(table.name)}
        assert cols == {c.name for c in table.columns}, table.name


def test_migration_is_reversible_and_repeatable(tmp_path):
    url = f"sqlite:///{tmp_path}/r.db"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")  # idempotent at head
    command.downgrade(cfg, "base")
    assert not sa_inspect(make_engine(url)).has_table("users")
    command.upgrade(cfg, "head")
    with make_engine(url).connect() as c:
        assert c.exec_driver_sql("select count(*) from warehouses").scalar() == 9


def test_migration_session_version_defaults_to_zero(migrated_url):
    with make_engine(migrated_url).begin() as c:
        c.exec_driver_sql("insert into users (username, display_name, password_hash) values ('u','U','h')")
        assert c.exec_driver_sql("select session_version from users").scalar() == 0


def test_seed_list_matches_spec():
    assert len(WAREHOUSES) == 9
    assert sum(1 for _, k, _ in WAREHOUSES if k == "hospital") == 3
    assert sum(1 for _, k, _ in WAREHOUSES if k == "company") == 2
    assert sum(1 for _, k, _ in WAREHOUSES if k == "supplier") == 2


# --------------------------------------------------------------- accounts / CLI / scrypt


def test_stored_hash_is_scrypt_with_per_user_salt(repos):
    from app.services.accounts import create_user

    a = create_user(repos, "u1", "U1", "same-password")
    b = create_user(repos, "u2", "U2", "same-password")
    for u in (a, b):
        scheme, n, r, p, salt, digest = u.password_hash.split("$")
        assert scheme == "scrypt" and len(bytes.fromhex(salt)) >= 16 and len(bytes.fromhex(digest)) == 32
        assert "same-password" not in u.password_hash
    assert a.password_hash != b.password_hash
    # digest really is scrypt(password, salt) with the recorded parameters
    scheme, n, r, p, salt, digest = a.password_hash.split("$")
    expect = hashlib.scrypt(b"same-password", salt=bytes.fromhex(salt), n=int(n), r=int(r),
                            p=int(p), dklen=32, maxmem=64 * 1024 * 1024)
    assert expect.hex() == digest


def test_verify_password_uses_constant_time_compare(monkeypatch):
    from app import auth

    seen = []
    real = auth.hmac.compare_digest
    monkeypatch.setattr(auth.hmac, "compare_digest", lambda a, b: (seen.append(1), real(a, b))[1])
    assert auth.verify_password("pw", auth.hash_password("pw"))
    assert seen


def test_known_user_wrong_password_also_runs_one_hash_verification(repos, user_with_password, monkeypatch):
    from app.services import accounts

    calls = []
    real = accounts.verify_password
    monkeypatch.setattr(accounts, "verify_password", lambda p, h: (calls.append(p), real(p, h))[1])
    assert accounts.authenticate(repos, "alice", "bad") is None
    assert len(calls) == 1


def test_dummy_hash_is_a_well_formed_scrypt_hash_with_same_cost_as_real_hashes():
    from app.auth import hash_password
    from app.services.accounts import DUMMY_HASH

    assert DUMMY_HASH.split("$")[:4] == hash_password("x").split("$")[:4]


def test_cli_against_real_migrated_database_via_database_url(migrated_url, monkeypatch):
    from app.auth import main
    from app.repositories import Repositories
    from app.services.accounts import authenticate

    monkeypatch.setenv("DATABASE_URL", migrated_url)
    answers = iter(["pw-1", "pw-1"])
    assert main(["create-user", "carol", "Carol"], read_password=lambda p: next(answers)) == 0
    with Session(make_engine(migrated_url)) as s:
        user = authenticate(Repositories(s), "carol", "pw-1")
        assert user is not None and user.display_name == "Carol"
        assert user.password_hash.startswith("scrypt$")


def test_cli_duplicate_username_fails_nonzero(session, user_with_password):
    from app.auth import main

    answers = iter(["x", "x"])
    assert main(["create-user", "alice", "Dup"], session=session,
                read_password=lambda p: next(answers)) != 0


def test_cli_empty_password_rejected(session, repos):
    from app.auth import main

    assert main(["create-user", "eve", "Eve"], session=session, read_password=lambda p: "") != 0
    assert repos.users.get_by_username("eve") is None


def test_revoke_sessions_bumps_version_each_time_and_ignores_unknown_user(repos, user_with_password):
    from app.services.accounts import revoke_sessions

    assert user_with_password.session_version == 0
    revoke_sessions(repos, user_with_password.id)
    revoke_sessions(repos, user_with_password.id)
    assert repos.users.get(user_with_password.id).session_version == 2
    revoke_sessions(repos, 99999)  # must not raise


# --------------------------------------------------------------- environment / secret / cookie


def test_settings_default_env_is_dev_and_rejects_unknown_env():
    assert Settings().env == "dev"
    with pytest.raises(Exception):
        Settings(env="staging")


def test_env_var_prod_without_secret_refuses_to_start(monkeypatch):
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError):
        create_app(Settings(_env_file=None))


def test_env_var_prod_with_strong_secret_starts(monkeypatch):
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("SECRET_KEY", "k" * 40)
    monkeypatch.setenv("PHOTO_BACKEND", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "k")
    create_app(Settings(_env_file=None))


def _use(session):
    def dep():
        yield session

    return dep


def _login_response(app, session, scheme="http"):
    from app.services.accounts import create_user
    from app.repositories import Repositories

    create_user(Repositories(session), "alice", "Alice", "pw")
    app.dependency_overrides[get_session] = _use(session)
    c = TestClient(app, base_url=f"{scheme}://testserver", headers={"Origin": f"{scheme}://testserver"})
    return c.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)


def test_dev_session_cookie_flags(app, session):
    r = _login_response(app, session)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert "max-age=43200" in cookie
    assert "secure" not in cookie


def test_prod_session_cookie_is_secure(session):
    prod = create_app(
        Settings(env="prod", secret_key="p" * 40, database_url="sqlite://", photo_backend="supabase", supabase_url="https://x.supabase.co", supabase_service_key="k")
    )
    r = _login_response(prod, session, scheme="https")
    cookie = r.headers["set-cookie"].lower()
    assert "secure" in cookie and "samesite=lax" in cookie and "max-age=43200" in cookie and "httponly" in cookie


def test_session_cookie_does_not_contain_password_or_hash(client, user_with_password):
    client.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)
    raw = client.cookies.get("session")
    import base64, json
    payload = raw.split(".")[0]
    decoded = base64.b64decode(payload + "=" * (-len(payload) % 4)).decode()
    assert "scrypt" not in decoded and "pw" not in json.loads(decoded).values()


# --------------------------------------------------------------- HTTP: login / session


def test_login_page_renders_form_without_nav(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert 'name="username"' in r.text and 'name="password"' in r.text
    assert "<nav" not in r.text


def test_wrong_password_shows_error_keeps_username_and_gives_no_session(client, user_with_password):
    r = client.post("/login", data={"username": "alice", "password": "nope"}, follow_redirects=False)
    assert r.status_code == 200
    assert "帳號或密碼錯誤" in r.text
    assert 'value="alice"' in r.text
    assert "set-cookie" not in r.headers or "user_id" not in client.cookies


def test_unknown_user_and_wrong_password_look_identical(client, user_with_password):
    a = client.post("/login", data={"username": "alice", "password": "nope"})
    b = client.post("/login", data={"username": "ghost", "password": "nope"})
    assert a.status_code == b.status_code == 200
    assert "帳號或密碼錯誤" in a.text and "帳號或密碼錯誤" in b.text
    strip = lambda t: re.sub(r'value="[^"]*"', "", t)
    assert strip(a.text) == strip(b.text)


def test_login_echoes_username_html_escaped(client):
    r = client.post("/login", data={"username": '"><script>alert(1)</script>', "password": "x"})
    assert "<script>alert(1)</script>" not in r.text


def test_login_missing_fields_is_rejected_without_session(client):
    assert client.post("/login", data={"username": "alice"}).status_code == 422
    assert client.get("/", follow_redirects=False).status_code == 303


def test_home_greets_with_display_name_and_nav_in_order(logged_in_client):
    r = logged_in_client.get("/")
    assert r.status_code == 200 and "Alice" in r.text
    positions = [r.text.index(label) for label in NAV]
    assert positions == sorted(positions)
    assert 'action="/logout"' in r.text and 'method="post"' in r.text
    assert 'lang="zh-Hant"' in r.text


def test_logout_is_post_only(logged_in_client):
    assert logged_in_client.get("/logout", follow_redirects=False).status_code in (404, 405)
    assert logged_in_client.get("/", follow_redirects=False).status_code == 200


def test_logout_when_anonymous_is_harmless(client):
    r = client.post("/logout", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_again_after_logout_works_and_old_cookie_stays_dead(client, user_with_password):
    creds = {"username": "alice", "password": "pw"}
    client.post("/login", data=creds, follow_redirects=False)
    old = client.cookies.get("session")
    client.post("/logout", follow_redirects=False)
    client.post("/login", data=creds, follow_redirects=False)
    assert client.get("/", follow_redirects=False).status_code == 200
    client.cookies.clear()
    client.cookies.set("session", old)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_logout_in_one_client_revokes_all_cookies_of_that_user(app, user_with_password):
    c1 = TestClient(app, headers={"Origin": "http://testserver"})
    c2 = TestClient(app, headers={"Origin": "http://testserver"})
    for c in (c1, c2):
        c.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)
    assert c2.get("/", follow_redirects=False).status_code == 200
    c1.post("/logout", follow_redirects=False)
    assert c2.get("/", follow_redirects=False).status_code == 303


def test_tampered_session_cookie_is_treated_as_anonymous(client, user_with_password):
    client.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)
    good = client.cookies.get("session")
    client.cookies.clear()
    client.cookies.set("session", good[:-4] + "AAAA")
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_cookie_signed_with_other_key_is_rejected(app, session, user_with_password):
    other = create_app(Settings(secret_key="other-secret", database_url="sqlite://"))
    other.dependency_overrides[get_session] = _use(session)
    c = TestClient(other, headers={"Origin": "http://testserver"})
    c.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)
    forged = c.cookies.get("session")
    victim = TestClient(app)
    victim.cookies.set("session", forged)
    assert victim.get("/", follow_redirects=False).status_code == 303


def test_session_of_deleted_user_is_rejected(client, session, repos, user_with_password):
    client.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)
    session.delete(repos.users.get(user_with_password.id))
    session.commit()
    assert client.get("/", follow_redirects=False).status_code == 303


def test_anonymous_never_gets_page_content_from_any_nav_target(client):
    # Pages for later tickets do not exist yet (404); what matters is that an
    # anonymous visitor never receives a 200 page, and the existing page redirects.
    for href in NAV_HREFS:
        r = client.get(href, follow_redirects=False)
        assert r.status_code != 200, href
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


@pytest.mark.xfail(
    reason="Nav targets other than '/' are pages of later tickets and currently 404 for anonymous "
    "visitors instead of redirecting to /login. Observation, not a #2 defect.",
    strict=False,
)
def test_anonymous_any_nav_target_redirects_to_login(client):
    """Acceptance: 'unauthenticated browsing of ANY page goes to the login page'."""
    for href in NAV_HREFS:
        r = client.get(href, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", (href, r.status_code)


# --------------------------------------------------------------- CSRF (Origin / Referer)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_unsafe_methods_without_origin_or_referer_are_forbidden(client, method):
    client.headers.pop("Origin", None)
    assert client.request(method, "/login").status_code == 403


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_safe_methods_are_not_checked(client, method):
    client.headers.pop("Origin", None)
    assert client.request(method, "/login").status_code != 403


@pytest.mark.parametrize("origin", [
    "http://testserver:8000",   # different port
    "https://testserver",       # different scheme
    "http://testserver.evil.example",
    "null",
    "",
])
def test_lookalike_or_malformed_origin_is_forbidden(client, user_with_password, origin):
    r = client.post("/login", data={"username": "alice", "password": "pw"},
                    headers={"Origin": origin}, follow_redirects=False)
    assert r.status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 303


def test_cross_origin_logout_does_not_end_session(logged_in_client):
    r = logged_in_client.post("/logout", headers={"Origin": "https://evil.example"},
                              follow_redirects=False)
    assert r.status_code == 403
    assert logged_in_client.get("/", follow_redirects=False).status_code == 200


def test_origin_wins_over_referer_when_both_present(client, user_with_password):
    r = client.post("/login", data={"username": "alice", "password": "pw"},
                    headers={"Origin": "https://evil.example", "Referer": "http://testserver/login"},
                    follow_redirects=False)
    assert r.status_code == 403


# --------------------------------------------------------------- layering (static)

BANNED_SQLA_NAMES = {"select", "insert", "update", "delete", "text", "func", "and_", "or_",
                     "case", "exists", "union", "join", "outerjoin", "literal"}
BANNED_CALLS = {"execute", "scalar", "scalars", "query", "exec_driver_sql"}


def _py_files(sub):
    return sorted((APP / sub).rglob("*.py")) if sub else sorted(APP.glob("*.py"))


def _outside_repo_files():
    return [p for p in APP.rglob("*.py")
            if "repositories" not in p.parts and p.name not in {"models.py", "db.py"}]


def test_only_repositories_use_sqlalchemy_query_api():
    offenders = []
    for path in _outside_repo_files():
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("sqlalchemy"):
                bad = {a.name for a in node.names} & BANNED_SQLA_NAMES
                if bad:
                    offenders.append((path.name, bad))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in BANNED_CALLS:
                offenders.append((path.name, node.func.attr))
    assert not offenders, offenders


def test_page_layer_never_reaches_into_repositories_directly():
    # Pages only call service functions; they may build Repositories to hand to them,
    # but must not call repos.<repo>.<method>() themselves.
    offenders = []
    for path in _py_files("web"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) \
                    and node.value.attr in {"users", "warehouses", "movements", "documents", "items"}:
                offenders.append((path.name, node.lineno))
    assert not offenders, offenders


def test_page_layer_does_not_import_models_session_queries_or_repo_modules():
    for path in _py_files("web"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("app.repositories.") , (path.name, node.module)


def test_service_functions_take_repos_first():
    import app.services.accounts as accounts

    for name, fn in inspect.getmembers(accounts, inspect.isfunction):
        if fn.__module__ != accounts.__name__ or name.startswith("_"):
            continue
        first = next(iter(inspect.signature(fn).parameters.values()))
        assert first.name == "repos", name


def test_repositories_composite_exposes_users_and_warehouses_and_commit(session):
    from app.repositories import Repositories

    r = Repositories(session)
    assert r.users is not None and r.warehouses is not None and callable(r.commit)


# --------------------------------------------------------------- misc


def test_vendored_htmx_is_non_trivial_javascript(client):
    r = client.get("/static/htmx.min.js")
    assert r.status_code == 200 and len(r.content) > 10_000
    assert "javascript" in r.headers["content-type"]


def test_post_login_redirect_target_is_home_only(client, user_with_password):
    r = client.post("/login?next=https://evil.example", data={"username": "alice", "password": "pw"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
