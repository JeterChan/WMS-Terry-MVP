"""Learning evidence over HTTP (#10): browsing is logged, feedback is sent, the export downloads."""

import io
import re
from datetime import datetime, timedelta, timezone

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.services import evidence

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 40
SHEETS = [
    "movements", "documents", "document_lines", "items",
    "gtin_bindings", "photos", "activity_log", "feedback",
]


def logged(repos):
    return [(a.method, a.path, a.status_code, a.user_id) for a in repos.activity.list_activity()]


# ---- the activity log ----------------------------------------------------------------------------


def test_a_page_view_by_a_logged_in_user_is_logged(logged_in_client, repos, user_with_password):
    before = len(logged(repos))
    assert logged_in_client.get("/").status_code == 200
    assert logged(repos)[before:] == [("GET", "/", 200, user_with_password.id)]
    entry = repos.activity.list_activity()[-1]
    assert abs((entry.at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()) < 60


def test_posts_unknown_pages_and_refusals_are_logged_with_their_status(logged_in_client, repos, user_with_password):
    logged_in_client.get("/no-such-page")
    logged_in_client.post("/feedback", data={"screen": "/", "text": "x"}, headers={"Origin": "http://evil.example"})
    logged_in_client.get("/loans/abc")
    uid = user_with_password.id
    assert logged(repos)[-3:] == [
        ("GET", "/no-such-page", 404, uid),
        ("POST", "/feedback", 403, uid),
        ("GET", "/loans/abc", 422, uid),
    ]


def test_the_query_string_and_the_body_are_not_logged(logged_in_client, repos):
    logged_in_client.get("/items?q=secret-term")
    logged_in_client.post("/feedback", data={"screen": "/", "text": "私密內容 secret-body"})
    dump = repr([(a.method, a.path, a.status_code) for a in repos.activity.list_activity()])
    assert "secret" not in dump and "私密" not in dump
    assert ("GET", "/items") in {(a.method, a.path) for a in repos.activity.list_activity()}


def test_anonymous_requests_are_not_logged(client, repos):
    client.get("/")  # redirected to the login page
    client.get("/login")
    client.post("/login", data={"username": "nobody", "password": "x"})
    client.get("/static/htmx.min.js")
    client.get("/photos/" + "a" * 32 + ".jpg")
    client.get("/export")
    assert logged(repos) == []


def test_logging_in_is_not_logged_but_logging_out_is_and_the_old_cookie_is_anonymous_afterwards(
    client, repos, user_with_password
):
    client.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)
    assert logged(repos) == []  # the login request came from an anonymous visitor
    cookie = client.cookies.get("session")
    client.post("/logout")
    assert logged(repos) == [("POST", "/logout", 303, user_with_password.id)]
    stale = TestClient(client.app, headers={"Origin": "http://testserver"})
    stale.cookies.set("session", cookie)
    stale.get("/loans")
    assert len(logged(repos)) == 1  # a revoked session is not a logged-in visitor


def test_static_files_and_photos_are_not_logged_but_every_other_path_is(logged_in_client, repos):
    logged_in_client.get("/static/htmx.min.js")
    logged_in_client.get("/static/nothing.js")
    logged_in_client.get("/photos/" + "a" * 32 + ".jpg")
    logged_in_client.get("/photos/not-a-key")
    assert logged(repos) == []
    logged_in_client.get("/photosx")
    logged_in_client.get("/staticx")
    assert [p for _, p, _, _ in logged(repos)] == ["/photosx", "/staticx"]


def test_a_served_feedback_photo_is_not_logged(logged_in_client, repos, app):
    logged_in_client.post("/feedback", files={"photos": ("a.jpg", JPEG, "image/jpeg")}, data={"screen": "/", "text": "x"})
    key = repos.activity.list_feedback()[0].photo_key
    before = len(logged(repos))
    r = logged_in_client.get(f"/photos/{key}")
    assert r.status_code == 200 and r.content == JPEG
    assert len(logged(repos)) == before


def test_a_path_with_control_characters_is_logged_escaped(logged_in_client, repos):
    logged_in_client.get("/a%00b%01c%7F")
    assert logged(repos)[-1][1] == "/a%00b%01c%7F"


def test_a_failing_log_never_breaks_or_changes_the_page(logged_in_client, repos, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(evidence, "log_request", boom)
    r = logged_in_client.get("/")
    assert r.status_code == 200 and "批號追蹤" in r.text
    assert logged_in_client.get("/no-such-page").status_code == 404
    monkeypatch.undo()
    assert logged_in_client.get("/").status_code == 200
    assert logged(repos)[-1][1] == "/"  # the session was left usable


def test_a_failing_user_lookup_for_the_log_never_breaks_the_page(logged_in_client, repos, monkeypatch):
    monkeypatch.setattr("app.web.activity.resolve_user_id", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert logged_in_client.get("/").status_code == 200


def test_a_crashing_page_is_logged_as_500_and_the_error_still_reaches_the_server(app, repos, logged_in_client):
    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    crashing = TestClient(app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False)
    crashing.cookies.set("session", logged_in_client.cookies.get("session"))
    assert crashing.get("/boom").status_code == 500
    assert logged(repos)[-1][:3] == ("GET", "/boom", 500)


# ---- the 「這裡不符合實際」 button and form --------------------------------------------------------


def test_every_logged_in_page_has_the_button_pointing_at_the_current_screen(logged_in_client):
    for path, encoded in (("/", "%2F"), ("/items", "%2Fitems"), ("/warehouses", "%2Fwarehouses")):
        page = logged_in_client.get(path).text
        assert f'class="feedback-button" href="/feedback?screen={encoded}">這裡不符合實際</a>' in page


def test_the_button_carries_the_query_and_escapes_it(logged_in_client):
    page = logged_in_client.get('/items?q="><script>alert(1)</script>').text
    assert "<script>alert(1)" not in page
    assert "/feedback?screen=%2Fitems%3Fq%3D" in page


def test_the_login_page_has_no_feedback_button(client):
    assert "這裡不符合實際" not in client.get("/login").text


def test_the_form_page_shows_the_screen_and_needs_login(client, logged_in_client):
    assert logged_in_client is client
    anonymous = TestClient(client.app)
    r = anonymous.get("/feedback?screen=/loans/1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    page = logged_in_client.get("/feedback", params={"screen": "/loans/1"}).text
    assert 'name="screen" value="/loans/1"' in page and 'name="text"' in page and 'name="photos"' in page


def test_a_bad_screen_in_the_link_falls_back_to_home_and_is_escaped(logged_in_client):
    for bad in ("//evil.example", "http://evil.example", '"><script>x</script>', "javascript:alert(1)", "/\\evil"):
        page = logged_in_client.get("/feedback", params={"screen": bad}).text
        assert "<script>x" not in page
        assert 'name="screen" value="/"' in page


def test_sending_feedback_saves_screen_text_and_reporter_and_shows_a_thank_you(
    logged_in_client, repos, user_with_password
):
    r = logged_in_client.post(
        "/feedback", data={"screen": "/loans/7", "text": "這盤現場是另一種"}, follow_redirects=False
    )
    assert r.status_code == 303
    [f] = repos.activity.list_feedback()
    assert (f.screen, f.text, f.user_id, f.photo_key) == ("/loans/7", "這盤現場是另一種", user_with_password.id, None)
    page = logged_in_client.get(r.headers["location"]).text
    assert "已收到" in page and 'href="/loans/7"' in page


def test_feedback_with_a_photo_uses_the_photo_path_of_ticket_9(logged_in_client, repos, app):
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/loans/7", "text": "照片"},
        files={"photos": ("../../etc/passwd.exe", JPEG + b"x", "text/html")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    [f] = repos.activity.list_feedback()
    assert re.fullmatch(r"[0-9a-f]{32}\.jpg", f.photo_key)  # a server-made key, never the client's file name
    served = logged_in_client.get(f"/photos/{f.photo_key}")
    assert served.content == JPEG + b"x" and served.headers["x-content-type-options"] == "nosniff"
    assert served.headers["cache-control"] == "private, no-store"
    anonymous = TestClient(app)
    assert anonymous.get(f"/photos/{f.photo_key}", follow_redirects=False).status_code == 303


def test_a_feedback_without_text_is_sent_back_with_the_form_filled_in(logged_in_client, repos):
    r = logged_in_client.post("/feedback", data={"screen": "/loans/7", "text": "  "})
    assert r.status_code == 400 and "請填寫" in r.text and 'name="screen" value="/loans/7"' in r.text
    r = logged_in_client.post("/feedback", data={"screen": "/loans/7", "text": "x" * 1001})
    assert r.status_code == 400 and "x" * 1001 in r.text  # what was typed is kept
    assert repos.activity.list_feedback() == []


def test_feedback_refusals_leave_nothing_behind(logged_in_client, repos, app):
    bad = [
        ({"screen": "//evil.example", "text": "x"}, None),
        ({"screen": "/a\x00b", "text": "x"}, None),
        ({"screen": "/", "text": "a\x00b"}, None),
        ({"screen": "/", "text": "x"}, ("a.jpg", b"GIF89a" + b"g" * 30, "image/jpeg")),
        ({"screen": "/", "text": "x"}, ("a.jpg", b"", "image/jpeg")),
    ]
    for data, file in bad:
        files = {"photos": file} if file else {"unused": ("", b"")}
        r = logged_in_client.post("/feedback", data=data, files=files)
        assert r.status_code == 400, data
    assert repos.activity.list_feedback() == []
    photo_dir = app.state.photo_store.directory
    assert not photo_dir.exists() or list(photo_dir.iterdir()) == []


def test_feedback_text_is_escaped_where_it_is_shown_again(logged_in_client):
    r = logged_in_client.post("/feedback", data={"screen": "/", "text": "<script>alert(1)</script>" + "x" * 1000})
    assert r.status_code == 400 and "<script>alert(1)" not in r.text and "&lt;script&gt;" in r.text


def test_a_feedback_photo_over_the_cap_gets_413(logged_in_client, repos):
    big = JPEG + b"x" * (10 * 1024 * 1024)
    r = logged_in_client.post("/feedback", data={"screen": "/", "text": "x"}, files={"photos": ("a.jpg", big, "image/jpeg")})
    assert r.status_code == 413 and repos.activity.list_feedback() == []


def test_a_feedback_post_from_another_origin_or_anonymous_is_refused(client, logged_in_client, repos):
    r = logged_in_client.post(
        "/feedback", data={"screen": "/", "text": "x"}, headers={"Origin": "http://evil.example"}, follow_redirects=False
    )
    assert r.status_code == 403
    anonymous = TestClient(client.app, headers={"Origin": "http://testserver"})
    r = anonymous.post("/feedback", data={"screen": "/", "text": "x"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert repos.activity.list_feedback() == []


def test_a_truncated_multipart_feedback_is_refused(logged_in_client, repos):
    body = b'--b\r\nContent-Disposition: form-data; name="text"\r\n\r\nhello\r\n--b\r\nContent-Disposition: form-data; name="photos"; filename="a.jpg"\r\n\r\n' + JPEG
    r = logged_in_client.post("/feedback", content=body, headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert r.status_code == 400 and repos.activity.list_feedback() == []


def test_a_double_click_keeps_one_report(logged_in_client, repos):
    for _ in range(2):
        assert logged_in_client.post("/feedback", data={"screen": "/", "text": "雙擊"}).status_code == 200
    assert len(repos.activity.list_feedback()) == 1


# ---- the export ----------------------------------------------------------------------------------


def workbook(response):
    return openpyxl.load_workbook(io.BytesIO(response.content))


def test_export_needs_login(client):
    r = client.get("/export", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_export_downloads_an_xlsx_named_for_todays_taipei_date_with_all_eight_sheets(logged_in_client):
    r = logged_in_client.get("/export")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
    disposition = r.headers["content-disposition"]
    assert disposition.startswith("attachment;") and f'filename="poc-export-{today}.xlsx"' in disposition
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
    assert workbook(r).sheetnames == SHEETS


def test_feedback_sent_over_http_and_the_browsing_so_far_are_in_the_export(logged_in_client):
    logged_in_client.get("/items")
    logged_in_client.post("/feedback", data={"screen": "/loans/7", "text": "回到 Excel 補記"})
    wb = workbook(logged_in_client.get("/export"))
    feedback = list(wb["feedback"].iter_rows(values_only=True))
    assert feedback[0][:6] == ("id", "user_id", "user_id_username", "at", "screen", "text")
    assert [r[4:6] for r in feedback[1:]] == [("/loans/7", "回到 Excel 補記")] and feedback[1][2] == "alice"
    paths = [r[5] for r in list(wb["activity_log"].iter_rows(values_only=True))[1:]]
    assert "/items" in paths and "/feedback" in paths


def test_the_export_holds_no_password_hash_or_session_data(logged_in_client, user_with_password):
    r = logged_in_client.get("/export")
    cells = [str(c) for ws in workbook(r) for row in ws.iter_rows(values_only=True) for c in row if c is not None]
    assert not any(user_with_password.password_hash in c or "scrypt$" in c for c in cells)
    headers = {c for ws in workbook(r) for c in next(ws.iter_rows(values_only=True))}
    assert not headers & {"password_hash", "session_version", "session"}
    assert logged_in_client.cookies.get("session") not in "".join(cells)


def test_the_export_file_name_is_dated_in_taiwan_time():
    assert evidence.export_filename(datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)) == "poc-export-20261216.xlsx"
    assert evidence.export_filename(datetime(2026, 12, 15, 15, 59, tzinfo=timezone.utc)) == "poc-export-20261215.xlsx"


def test_a_burst_of_requests_on_a_tiny_connection_pool_neither_waits_on_itself_nor_loses_entries(tmp_path):
    """The log is written after the page's own connection is released, so a burst cannot deadlock on the pool."""
    import threading

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session, sessionmaker
    from sqlalchemy.pool import QueuePool

    from app.config import Settings
    from app.db import Base, get_session
    from app.main import create_app
    from app.repositories import Repositories
    from app.seed import seed_warehouses
    from app.services.accounts import create_user

    engine = create_engine(
        f"sqlite:///{tmp_path}/pool.db", poolclass=QueuePool, pool_size=2, max_overflow=0, pool_timeout=5,
        connect_args={"check_same_thread": False, "timeout": 20},
    )
    Base.metadata.create_all(engine)
    maker = sessionmaker(engine)
    with maker() as s:
        seed_warehouses(s)
        create_user(Repositories(s), "alice", "Alice", "pw")
    app = create_app(Settings(secret_key="test-secret", database_url="sqlite://", photo_dir=str(tmp_path / "p")))

    def provide():
        with maker() as s:
            yield s

    app.dependency_overrides[get_session] = provide
    base = TestClient(app, headers={"Origin": "http://testserver"})
    assert base.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False).status_code == 303
    cookie = base.cookies.get("session")
    codes = []

    def visit():
        c = TestClient(app, headers={"Origin": "http://testserver"})
        c.cookies.set("session", cookie)
        codes.append(c.get("/", follow_redirects=False).status_code)

    threads = [threading.Thread(target=visit) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert codes == [200] * 8
    with maker() as s:
        assert len(Repositories(s).activity.list_activity()) == 8


def test_a_signed_cookie_with_a_user_id_beyond_64_bits_is_a_visitor_not_a_500(client, repos):
    import base64
    import json

    from itsdangerous import TimestampSigner

    for huge in (2**64, 2**63, 10**30, -1, 0, True, "1", 1.5):
        data = base64.b64encode(json.dumps({"user_id": huge, "session_version": 0}).encode())
        c = TestClient(client.app, headers={"Origin": "http://testserver"})
        c.cookies.set("session", TimestampSigner("test-secret").sign(data).decode())
        r = c.get("/", follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/login"), huge
    assert logged(repos) == []


def test_the_not_found_page_keeps_the_nav_and_the_button_for_a_logged_in_clerk_only(client, logged_in_client):
    page = logged_in_client.get("/no-such-page")
    assert page.status_code == 404 and "這裡不符合實際" in page.text and "<nav>" in page.text
    anonymous = TestClient(client.app).get("/warehouses/nope/trays/x")
    assert "這裡不符合實際" not in anonymous.text
