from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "ec_report.csv"


def upload(client, data: bytes, filename: str = "ec_report.csv"):
    return client.post("/items/import", files={"file": (filename, data, "application/octet-stream")})


def test_items_page_requires_login(client):
    for r in (
        client.get("/items", follow_redirects=False),
        client.post("/items/import", files={"file": ("r.csv", b"x")}, follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_items_page_empty(logged_in_client):
    r = logged_in_client.get("/items")
    assert r.status_code == 200
    assert 'type="file"' in r.text and 'enctype="multipart/form-data"' in r.text
    assert "尚無品項" in r.text


def test_upload_report_shows_counts_and_lists_items(logged_in_client):
    r = upload(logged_in_client, FIXTURE.read_bytes())
    assert r.status_code == 200
    assert "新增 2、更新 0" in r.text
    assert "A1001" in r.text and "脊椎椎弓根螺釘" in r.text and "B2002" in r.text

    again = upload(logged_in_client, FIXTURE.read_bytes())
    assert "新增 0、更新 2" in again.text
    assert "A1001" in logged_in_client.get("/items").text  # persisted


def test_search_by_code_or_name(logged_in_client):
    upload(logged_in_client, FIXTURE.read_bytes())
    by_code = logged_in_client.get("/items", params={"q": "b2002"}).text
    assert "B2002" in by_code and "A1001" not in by_code
    by_name = logged_in_client.get("/items", params={"q": "螺釘"}).text
    assert "A1001" in by_name and "B2002" not in by_name
    assert "找不到符合" in logged_in_client.get("/items", params={"q": "zzz"}).text


def test_unreadable_upload_shows_error_and_changes_nothing(logged_in_client):
    r = upload(logged_in_client, "品名,數量\n螺釘,1\n".encode(), "bad.csv")
    assert r.status_code == 400
    assert "品項編碼" in r.text  # the error says what is wrong
    assert "尚無品項" in logged_in_client.get("/items").text


def test_upload_without_a_file_is_rejected(logged_in_client):
    assert logged_in_client.post("/items/import").status_code == 422


def test_oversized_upload_is_refused_with_a_friendly_message(logged_in_client):
    r = upload(logged_in_client, b"x" * (10 * 1024 * 1024 + 1))
    assert r.status_code == 400
    assert "10 MB" in r.text
    assert "尚無品項" in logged_in_client.get("/items").text


def test_declared_content_length_over_the_cap_is_refused_before_reading(logged_in_client):
    # A small, valid report, but the request claims to be 50 MB: refused up front.
    r = logged_in_client.post(
        "/items/import",
        files={"file": ("r.csv", FIXTURE.read_bytes())},
        headers={"Content-Length": str(50 * 1024 * 1024)},
    )
    assert r.status_code == 400 and "10 MB" in r.text
    assert "尚無品項" in logged_in_client.get("/items").text


def test_body_larger_than_declared_is_cut_off_while_streaming(logged_in_client):
    # Content-Length lies (small); the streamed body is far over the cap.
    r = logged_in_client.post(
        "/items/import",
        files={"file": ("r.csv", b"x" * (11 * 1024 * 1024))},
        headers={"Content-Length": "100"},
    )
    assert r.status_code == 400 and "10 MB" in r.text


def test_large_report_under_the_cap_still_uploads(logged_in_client):
    long_name = "名" * 20_000  # 100 rows x ~60 KB (UTF-8) ~ 6 MB
    lines = ["品項編碼,品項名稱,規格"] + [f"A{i},{long_name},s" for i in range(100)]
    data = "\n".join(lines).encode()
    assert 5 * 1024 * 1024 < len(data) < 10 * 1024 * 1024
    r = upload(logged_in_client, data)
    assert r.status_code == 200 and "新增 100、更新 0" in r.text
