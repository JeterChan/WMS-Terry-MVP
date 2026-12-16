"""The health check Render polls: open to anyone, cheap, says nothing about the deployment."""


def test_health_check_answers_ok_without_a_login(client):
    r = client.get("/healthz", follow_redirects=False)
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    assert "set-cookie" not in r.headers


def test_health_check_does_not_touch_the_database(client, app):
    from app.db import get_session

    def broken_session():
        raise AssertionError("the health check must not open a database session")
        yield  # pragma: no cover

    app.dependency_overrides[get_session] = broken_session
    assert client.get("/healthz").status_code == 200


def test_health_check_is_not_written_to_the_activity_log(logged_in_client, repos):
    before = len(repos.activity.list_activity())
    assert logged_in_client.get("/healthz").status_code == 200
    assert len(repos.activity.list_activity()) == before
    logged_in_client.get("/items")  # a normal page still is logged
    assert len(repos.activity.list_activity()) == before + 1


def test_health_check_reveals_no_settings(client):
    body = client.get("/healthz").text.lower()
    for word in ("secret", "database", "supabase", "postgres", "key"):
        assert word not in body
