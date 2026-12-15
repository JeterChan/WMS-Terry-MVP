"""Photo upload and serving over HTTP: smoke flow and upload hardening."""

import re

import pytest

from app.photos import PhotoStoreError
from app.services import documents, photos

from test_web_loans import COMPANY, doc_id, open_loan, post, text_rows, tray, tray_s1  # noqa: F401
from test_web_returns import HOSPITAL, line_id, open_return, shipped  # noqa: F401

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40
LOAN_PHOTO = JPEG + b"loan"
RETURN_PHOTO = PNG + b"return"


def upload(client, path, *files, field="photos", **kwargs):
    """files are (client file name, bytes, client content type) triples."""
    return client.post(f"{path}/photos", files=[(field, f) for f in files], follow_redirects=False, **kwargs)


def photo_srcs(page):
    return re.findall(r'src="(/photos/[^"]+)"', page)


def stored(app):
    d = app.state.photo_store.directory
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_photo_routes_require_login(client):
    for r in (
        client.get("/photos/" + "a" * 32 + ".jpg", follow_redirects=False),
        client.post("/loans/1/photos", files=[("photos", ("a.jpg", JPEG, "image/jpeg"))], follow_redirects=False),
        client.post("/returns/1/photos", files=[("photos", ("a.jpg", JPEG, "image/jpeg"))], follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_photo_uploads_need_a_same_origin_header(logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = upload(logged_in_client, path, ("a.jpg", JPEG, "image/jpeg"), headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_photos_uploaded_on_a_loan_show_on_its_page_and_are_served_to_logged_in_users(logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = upload(logged_in_client, path, ("a.jpg", LOAN_PHOTO, "image/jpeg"), ("b.png", PNG, "image/png"))
    assert r.status_code == 303 and r.headers["location"] == path
    page = logged_in_client.get(path).text
    srcs = photo_srcs(page)
    assert len(srcs) == 2
    served = {logged_in_client.get(s).headers["content-type"]: logged_in_client.get(s).content for s in srcs}
    assert served == {"image/jpeg": LOAN_PHOTO, "image/png": PNG}
    r = logged_in_client.get(srcs[0])
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, no-store"  # nothing lingers in the browser after logout


def test_photos_are_optional_a_loan_without_any_submits(logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    assert 'enctype="multipart/form-data"' in logged_in_client.get(path).text
    assert post(logged_in_client, f"{path}/submit").status_code == 303


def test_a_photo_url_is_not_served_to_anonymous_visitors(logged_in_client, client, tray_s1):
    path = open_loan(logged_in_client)
    upload(logged_in_client, path, ("a.jpg", JPEG, "image/jpeg"))
    src = photo_srcs(logged_in_client.get(path).text)[0]
    anon = type(client)(client.app, headers={"Origin": "http://testserver"})
    r = anon.get(src, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_upload_then_the_return_page_shows_the_loan_photo_beside_the_return_photo_and_the_list(logged_in_client, repos, bound_item):
    from test_web_loans import make_tray

    make_tray(logged_in_client, ["L1", "L1"], tray_no="S9")
    loan_path = open_loan(logged_in_client, tray_no="S9")
    assert upload(logged_in_client, loan_path, ("l.jpg", LOAN_PHOTO, "image/jpeg")).status_code == 303
    assert post(logged_in_client, f"{loan_path}/submit").status_code == 303
    ret_path = open_return(logged_in_client, doc_id(loan_path))
    assert upload(logged_in_client, ret_path, ("r.png", RETURN_PHOTO, "image/png")).status_code == 303

    page = logged_in_client.get(ret_path).text
    loan_part, rest = page.split('id="return-photos"')
    srcs_loan, srcs_return = photo_srcs(loan_part), photo_srcs(rest)
    assert 'id="loan-photos"' in loan_part and len(srcs_loan) == 1 and len(srcs_return) == 1
    assert logged_in_client.get(srcs_loan[0]).content == LOAN_PHOTO
    assert logged_in_client.get(srcs_return[0]).content == RETURN_PHOTO
    assert any(r.startswith("A1 脊椎螺釘 L1 ") for r in text_rows(page))  # the shipped list is on the same page


def test_a_return_without_photos_still_submits(logged_in_client, shipped):
    path = open_return(logged_in_client, shipped)
    assert post(logged_in_client, f"{path}/submit").status_code == 303


def test_a_submitted_document_refuses_more_photos_with_nothing_left_behind(app, logged_in_client, shipped):
    path = open_return(logged_in_client, shipped)
    assert post(logged_in_client, f"{path}/submit").status_code == 303
    r = upload(logged_in_client, path, ("a.jpg", JPEG, "image/jpeg"))
    assert r.status_code == 409 and stored(app) == []
    assert 'enctype="multipart/form-data"' not in logged_in_client.get(path).text  # no upload form any more


def test_the_client_file_name_and_content_type_never_reach_the_store(app, logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = upload(logged_in_client, path, ("../../../etc/evil.html", JPEG, "text/html"))
    assert r.status_code == 303
    [name] = stored(app)
    assert re.fullmatch(r"[0-9a-f]{32}\.jpg", name)
    src = photo_srcs(logged_in_client.get(path).text)[0]
    assert logged_in_client.get(src).headers["content-type"] == "image/jpeg"


@pytest.mark.parametrize(
    "data,claimed",
    [(b"<html><script>alert(1)</script></html>", "image/jpeg"), (b"GIF89a" + b"x" * 30, "image/gif"), (b"", "image/png")],
)
def test_a_file_that_is_not_a_supported_image_is_refused_whatever_it_claims(app, logged_in_client, tray_s1, data, claimed):
    path = open_loan(logged_in_client)
    r = upload(logged_in_client, path, ("a.jpg", data, claimed))
    assert r.status_code == 400 and "照片" in r.text and stored(app) == []


def test_an_upload_without_a_chosen_file_is_refused_with_a_message(app, logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = upload(logged_in_client, path, ("", b"", "application/octet-stream"))
    assert r.status_code == 400 and "請選擇" in r.text
    assert logged_in_client.post(f"{path}/photos", data={"x": "1"}, follow_redirects=False).status_code == 400


def test_a_photo_over_10_mb_is_refused_with_413_and_stored_nowhere(app, logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = upload(logged_in_client, path, ("big.jpg", JPEG + b"x" * (10 * 1024 * 1024), "image/jpeg"))
    assert r.status_code == 413 and "10 MB" in r.text and stored(app) == []
    assert photo_srcs(logged_in_client.get(path).text) == []


def test_too_many_files_in_one_request_are_refused_whole(app, logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = upload(logged_in_client, path, *[("a.jpg", JPEG, "image/jpeg")] * 6)
    assert r.status_code == 400 and stored(app) == []


def test_an_upload_that_is_not_multipart_is_refused_not_crashed(logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = logged_in_client.post(f"{path}/photos", content=b"{}", headers={"Content-Type": "application/json"}, follow_redirects=False)
    assert r.status_code == 400


def test_a_declared_body_far_over_the_cap_is_refused_before_it_is_read(logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = logged_in_client.post(
        f"{path}/photos",
        content=b"x",
        headers={"Content-Type": "multipart/form-data; boundary=b", "Content-Length": str(10**9)},
        follow_redirects=False,
    )
    assert r.status_code == 413


def test_a_document_that_does_not_exist_or_is_of_another_kind_gives_404(logged_in_client, shipped, repos):
    base = documents.list_documents(repos, "baseline")[0]
    for path in ("/loans/9999", f"/loans/{base.id}", f"/returns/{shipped}", "/returns/0"):
        assert upload(logged_in_client, path, ("a.jpg", JPEG, "image/jpeg")).status_code in (404, 422), path


def test_a_store_that_is_down_gives_502_not_500(app, logged_in_client, tray_s1):
    path = open_loan(logged_in_client)

    class Down:
        def save(self, data, ext):
            raise PhotoStoreError("照片儲存服務無法連線（上傳）")

        def url(self, key):
            raise PhotoStoreError("down")

        def delete(self, key):
            pass

    app.state.photo_store = Down()
    r = upload(logged_in_client, path, ("a.jpg", JPEG, "image/jpeg"))
    assert r.status_code == 502 and "照片" in r.text
    assert logged_in_client.get(path).status_code == 200  # the page still renders


def test_unknown_or_malformed_photo_addresses_give_404(logged_in_client):
    for key in ("a" * 32 + ".jpg", "..%2F..%2Fetc%2Fpasswd", "x.jpg", "a" * 32 + ".exe"):
        assert logged_in_client.get(f"/photos/{key}").status_code == 404, key
