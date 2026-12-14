NAV = ["首頁", "入庫", "期初", "換貨", "借出", "退回", "品項", "對帳", "批號查詢", "匯出", "登出"]


def test_anonymous_is_redirected_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_wrong_password_stays_on_login_and_does_not_log_in(client, user_with_password):
    r = client.post("/login", data={"username": "alice", "password": "nope"})
    assert r.status_code == 200
    assert 'name="password"' in r.text
    assert client.get("/", follow_redirects=False).status_code == 303


def test_correct_login_reaches_home_with_nav(client, user_with_password):
    r = client.post(
        "/login", data={"username": "alice", "password": "pw"}, follow_redirects=True
    )
    assert r.status_code == 200 and r.url.path == "/"
    for label in NAV:
        assert label in r.text


def test_logout_ends_the_session(logged_in_client):
    r = logged_in_client.post("/logout", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert logged_in_client.get("/", follow_redirects=False).status_code == 303


def test_vendored_htmx_is_served_without_login(client):
    r = client.get("/static/htmx.min.js")
    assert r.status_code == 200 and "htmx" in r.text


def test_logout_revokes_a_copied_session_cookie(client, user_with_password):
    client.post("/login", data={"username": "alice", "password": "pw"}, follow_redirects=False)
    stolen = client.cookies.get("session")
    assert client.get("/", follow_redirects=False).status_code == 200

    client.post("/logout", follow_redirects=False)

    client.cookies.clear()
    client.cookies.set("session", stolen)
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_cross_origin_post_is_forbidden(client, user_with_password):
    r = client.post(
        "/login",
        data={"username": "alice", "password": "pw"},
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 303


def test_same_origin_post_behaves_normally(client, user_with_password):
    r = client.post(
        "/login",
        data={"username": "alice", "password": "pw"},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_post_without_origin_falls_back_to_referer(client, user_with_password):
    client.headers.pop("Origin", None)
    data = {"username": "alice", "password": "pw"}
    bad = client.post("/login", data=data, headers={"Referer": "https://evil.example/x"})
    assert bad.status_code == 403
    good = client.post(
        "/login", data=data, headers={"Referer": "http://testserver/login"}, follow_redirects=False
    )
    assert good.status_code == 303


def test_post_with_neither_origin_nor_referer_is_forbidden(client):
    client.headers.pop("Origin", None)
    assert client.post("/login", data={"username": "a", "password": "b"}).status_code == 403


def test_get_needs_no_origin(client):
    client.headers.pop("Origin", None)
    assert client.get("/login").status_code == 200


def test_stale_cookie_logout_does_not_end_the_current_session(client, user_with_password):
    creds = {"username": "alice", "password": "pw"}
    client.post("/login", data=creds, follow_redirects=False)
    cookie_a = client.cookies.get("session")
    client.post("/logout", follow_redirects=False)
    client.post("/login", data=creds, follow_redirects=False)
    cookie_b = client.cookies.get("session")

    client.cookies.clear()
    client.cookies.set("session", cookie_a)
    client.post("/logout", follow_redirects=False)

    client.cookies.clear()
    client.cookies.set("session", cookie_b)
    assert client.get("/", follow_redirects=False).status_code == 200
