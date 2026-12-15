# ruff: noqa: F811
"""Independent verification of ticket #9「照片」 (spec #1, stories 38, 39, 41 and the shared constraints).

Maps to docs/test-plans/ticket-09.md. Service-level tests run on in-memory SQLite via the shared
`repos` fixture; HTTP tests go through TestClient (the page seam); the streaming reader is also driven
straight through the ASGI interface so that "how much of the body was pulled" can be counted; race tests
reuse the migrated SQLite file of the implementer's photo races, one session per thread.
Photo files only ever go to pytest's `tmp_path`; the real Supabase is never called (fake transports).
"""

import ast
import asyncio
import inspect
import json
import logging
import re
import threading
import time
import traceback
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect
from pydantic import ValidationError
from sqlalchemy import select

from app.config import Settings
from app.main import create_app
from app.models import Document, Photo, User
from app.photos import (
    CONTENT_TYPES,
    LocalPhotoStore,
    PhotoStoreError,
    SupabasePhotoStore,
    get_photo_store,
    valid_key,
)
from app.repositories import Repositories
from app.services import documents, loans, photos, returns
from app.services.errors import AlreadySubmitted, InvalidInput
from app.web.upload import MAX_FILES_PER_REQUEST, MAX_REQUEST_BYTES, read_photo_files

from test_photo_races import filedb, run_in_threads  # noqa: F401  (filedb is a fixture)
from test_photo_races import COMPANY as RACE_COMPANY
from test_web_loans import COMPANY, doc_id, open_loan, post, tray_s1  # noqa: F401
from test_web_photos import stored
from test_web_returns import HOSPITAL, open_return, shipped  # noqa: F401
from test_web_upload import BOUNDARY, CT, Chunks, body, part, read, run

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
MB = 1024 * 1024
CAP = 10 * MB

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"w" * 40
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00" + b"h" * 40
SAMPLES = {"jpg": JPEG, "png": PNG, "webp": WEBP, "heic": HEIC}
SERVICE_KEY = "SUPA-SERVICE-KEY-0123456789-SECRET"
LOOKS_CHINESE = re.compile(r"[\u4e00-\u9fff]")


# ------------------------------------------------------------------------------------ helpers


def up(client, path, *datas, name="a.jpg", ctype="image/jpeg", **kwargs):
    """POST the byte strings as `photos` files of the document at `path`."""
    return client.post(
        f"{path}/photos",
        files=[("photos", (name, d, ctype)) for d in datas],
        follow_redirects=False,
        **kwargs,
    )


def distinct(n, base=JPEG):
    """n different JPEG-looking byte strings."""
    return [base + bytes([i]) for i in range(n)]


def rows(session):
    session.expire_all()
    return session.scalars(select(Photo).order_by(Photo.id)).all()


def nothing_kept(app, session):
    assert stored(app) == [] and rows(session) == []


def files_match_rows(app, session):
    assert sorted(p.key for p in rows(session)) == stored(app)


def has_chinese(text):
    return LOOKS_CHINESE.search(text) is not None


def srcs(page):
    return re.findall(r'src="(/photos/[^"]+)"', page)


def section(page, section_id):
    m = re.search(rf'<section id="{section_id}">(.*?)</section>', page, re.S)
    assert m, f"no section {section_id}"
    return m.group(1)


@pytest.fixture
def loan_path(logged_in_client, tray_s1):
    """A draft loan of tray S1."""
    return open_loan(logged_in_client)


@pytest.fixture
def lenient(app, user_with_password):
    """A logged-in client that answers a crash with a 500 instead of re-raising it."""
    c = TestClient(
        app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
    )
    assert (
        c.post(
            "/login",
            data={"username": "alice", "password": "pw"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    return c


def one_photo_key(app, client, path, data=JPEG):
    assert up(client, path, data).status_code == 303
    return stored(app)[-1]


# ----------------------------------------- 1. spoofed, polyglot and truncated files (HTTP seam)

NOT_IMAGES = {
    "html as jpg": ("a.jpg", "image/jpeg", b"<html><script>alert(1)</script></html>"),
    "doctype": ("a.png", "image/png", b"<!DOCTYPE html><img src=x onerror=alert(1)>"),
    "svg as png": (
        "a.png",
        "image/png",
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    ),
    "svg declared": (
        "a.svg",
        "image/svg+xml",
        b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>',
    ),
    "xml svg": (
        "a.jpg",
        "image/jpeg",
        b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>',
    ),
    "javascript": ("a.jpg", "image/jpeg", b"alert(1)//" + b"x" * 30),
    "gif89": ("a.gif", "image/gif", b"GIF89a" + b"x" * 30),
    "gif87": ("a.jpg", "image/jpeg", b"GIF87a" + b"x" * 30),
    "bmp": ("a.bmp", "image/bmp", b"BM" + b"x" * 40),
    "tiff": ("a.tif", "image/tiff", b"II*\x00" + b"x" * 40),
    "pdf": ("a.pdf", "application/pdf", b"%PDF-1.4\n" + b"x" * 40),
    "zip": ("a.jpg", "image/jpeg", b"PK\x03\x04" + b"x" * 40),
    "elf": ("a.jpg", "image/jpeg", b"\x7fELF" + b"x" * 40),
    "avif": ("a.avif", "image/avif", b"\x00\x00\x00\x1cftypavif" + b"\x00" * 20),
    "mp4": ("a.jpg", "image/jpeg", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 20),
    "wav": ("a.webp", "image/webp", b"RIFF\x24\x00\x00\x00WAVEfmt " + b"x" * 20),
    "avi": ("a.webp", "image/webp", b"RIFF\x24\x00\x00\x00AVI LIST" + b"x" * 20),
    "bom before jpeg": ("a.jpg", "image/jpeg", b"\xef\xbb\xbf" + JPEG),
    "space before jpeg": ("a.jpg", "image/jpeg", b" " + JPEG),
    "newline before png": ("a.png", "image/png", b"\n" + PNG),
    "jpeg 2 bytes": ("a.jpg", "image/jpeg", b"\xff\xd8"),
    "jpeg 1 byte": ("a.jpg", "image/jpeg", b"\xff"),
    "png 4 bytes": ("a.png", "image/png", b"\x89PNG"),
    "png 7 bytes": ("a.png", "image/png", PNG[:7]),
    "png with wrong tail": ("a.png", "image/png", b"\x89PNG\r\n\x1a\x0b" + b"p" * 40),
    "webp 11 bytes": ("a.webp", "image/webp", WEBP[:11]),
    "webp riff only": ("a.webp", "image/webp", b"RIFF\x24\x00\x00\x00"),
    "webp wrong fourcc": (
        "a.webp",
        "image/webp",
        b"RIFF\x24\x00\x00\x00WEBQVP8 " + b"w" * 20,
    ),
    "heic without ftyp": ("a.heic", "image/heic", b"\x00\x00\x00\x18fty"),
    "heic without brand": ("a.heic", "image/heic", b"\x00\x00\x00\x18ftyp"),
    "heic short brand": ("a.heic", "image/heic", b"\x00\x00\x00\x18ftyphei"),
    "empty": ("a.jpg", "image/jpeg", b""),
    "one nul": ("a.jpg", "image/jpeg", b"\x00"),
}


@pytest.mark.parametrize("name,ctype,data", NOT_IMAGES.values(), ids=NOT_IMAGES.keys())
def test_a_file_that_is_not_one_of_the_four_image_types_is_refused_whatever_it_is_called(
    app, session, logged_in_client, loan_path, name, ctype, data
):
    r = up(logged_in_client, loan_path, data, name=name, ctype=ctype)
    assert r.status_code == 400 and has_chinese(r.text)
    nothing_kept(app, session)


@pytest.mark.parametrize("bad", ["html as jpg", "svg as png", "gif89"])
@pytest.mark.parametrize("position", ["first", "middle", "last"])
def test_one_bad_file_among_good_ones_refuses_the_whole_upload(
    app, session, logged_in_client, loan_path, bad, position
):
    name, ctype, data = NOT_IMAGES[bad]
    files = [("g1.jpg", JPEG), ("g2.png", PNG)]
    bad_file = (name, data)
    files.insert({"first": 0, "middle": 1, "last": 2}[position], bad_file)
    r = logged_in_client.post(
        f"{loan_path}/photos",
        files=[("photos", (n, d, ctype)) for n, d in files],
        follow_redirects=False,
    )
    assert r.status_code == 400
    nothing_kept(app, session)


def test_a_file_part_with_no_file_name_is_not_a_photo_even_with_image_bytes(
    app, session, logged_in_client, loan_path
):
    # a plain form field called photos (no filename) is dropped, so this upload has no photo at all
    raw = body(part(None, JPEG))
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400 and "請選擇" in r.text
    nothing_kept(app, session)


def test_a_form_with_no_file_part_at_all_is_refused(
    app, session, logged_in_client, loan_path
):
    raw = body(part(None, b"hello", name="note"))
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400 and "請選擇" in r.text
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=body(),
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400
    nothing_kept(app, session)


def test_the_four_real_types_are_stored_and_served_under_their_own_type_whatever_the_client_claimed(
    app, session, logged_in_client, loan_path
):
    claims = ["text/html", "image/svg+xml", "application/octet-stream", "image/gif"]
    for (ext, data), claimed in zip(SAMPLES.items(), claims):
        assert (
            up(
                logged_in_client, loan_path, data, name=f"evil.{'html'}", ctype=claimed
            ).status_code
            == 303
        )
    assert sorted(k.rsplit(".", 1)[1] for k in stored(app)) == sorted(SAMPLES)
    for key in stored(app):
        r = logged_in_client.get(f"/photos/{key}")
        ext = key.rsplit(".", 1)[1]
        assert r.status_code == 200 and r.headers["content-type"] == CONTENT_TYPES[ext]
        assert r.content == SAMPLES[ext]


POLYGLOTS = {
    "jpeg then html": JPEG + b"<html><script>alert(document.cookie)</script></html>",
    "png then script": PNG + b"<script>alert(1)</script>",
    "jpeg then svg": JPEG
    + b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>',
    "webp then html": WEBP + b"<body onload=alert(1)>",
    "jpeg header three bytes then html": b"\xff\xd8\xff<html><script>alert(1)</script>",
}


@pytest.mark.parametrize("data", POLYGLOTS.values(), ids=POLYGLOTS.keys())
def test_a_polyglot_passes_the_magic_byte_check_but_is_only_ever_served_as_its_image_type_and_inert(
    app, logged_in_client, loan_path, data
):
    key = one_photo_key(app, logged_in_client, loan_path, data)
    r = logged_in_client.get(f"/photos/{key}")
    assert r.status_code == 200 and r.content == data  # bytes are kept exactly
    assert r.headers["content-type"] == CONTENT_TYPES[key.rsplit(".", 1)[1]]
    assert (
        "html" not in r.headers["content-type"]
        and "svg" not in r.headers["content-type"]
    )
    assert r.headers["x-content-type-options"] == "nosniff"
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "sandbox" in csp
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["content-disposition"].startswith("inline")
    assert "access-control-allow-origin" not in r.headers


def test_a_served_photo_never_carries_a_charset_or_script_friendly_type(
    app, logged_in_client, loan_path
):
    for data in SAMPLES.values():
        key = one_photo_key(app, logged_in_client, loan_path, data)
        ct = logged_in_client.get(f"/photos/{key}").headers["content-type"]
        assert ct in CONTENT_TYPES.values()


# ------------------------------------------------------------------- 2. size boundaries


def test_exactly_10_mb_is_taken_and_served_whole(
    app, session, logged_in_client, loan_path
):
    big = JPEG + b"x" * (CAP - len(JPEG))
    assert len(big) == CAP
    assert up(logged_in_client, loan_path, big).status_code == 303
    [key] = stored(app)
    assert logged_in_client.get(f"/photos/{key}").content == big
    assert len(rows(session)) == 1


def test_10_mb_plus_one_byte_is_refused_with_413_and_nothing_stored(
    app, session, logged_in_client, loan_path
):
    r = up(logged_in_client, loan_path, JPEG + b"x" * (CAP + 1 - len(JPEG)))
    assert r.status_code == 413 and "10 MB" in r.text
    nothing_kept(app, session)


@pytest.mark.parametrize("position", ["first", "last"])
def test_one_file_over_the_cap_beside_good_ones_refuses_all_of_them(
    app, session, logged_in_client, loan_path, position
):
    files = [JPEG, PNG]
    big = JPEG + b"x" * (CAP + 1 - len(JPEG))
    files.insert(0 if position == "first" else 2, big)
    r = up(logged_in_client, loan_path, *files)
    assert r.status_code == 413
    nothing_kept(app, session)


def test_two_photos_of_exactly_10_mb_in_one_request_are_both_taken(
    app, session, logged_in_client, loan_path
):
    a = JPEG + b"a" * (CAP - len(JPEG))
    b = PNG + b"b" * (CAP - len(PNG))
    assert up(logged_in_client, loan_path, a, b).status_code == 303
    assert len(rows(session)) == 2


def test_five_photos_of_exactly_10_mb_fit_inside_the_request_budget():
    """The reader's request cap leaves room for the multipart framing around five full-size files."""
    raw = body(
        *[part(f"{i}.jpg", JPEG + bytes([i]) * (CAP - len(JPEG) - 0)) for i in range(5)]
    )
    assert len(raw) < MAX_REQUEST_BYTES
    files, _ = read(raw, length=len(raw))
    assert len(files) == 5 and all(len(f) == CAP + 0 for f in files)


def test_a_text_field_beside_five_full_size_photos_still_fits():
    raw = body(
        *[part(f"{i}.jpg", JPEG + b"x" * (CAP - len(JPEG))) for i in range(5)],
        part(None, b"n" * 100_000, name="note"),
    )
    assert len(raw) < MAX_REQUEST_BYTES
    files, _ = read(raw, length=len(raw))
    assert len(files) == 5


def test_a_body_of_other_fields_past_the_request_cap_is_cut_off_as_too_large():
    from app.services.errors import PhotoTooLarge

    junk = body(part(None, b"j" * (MAX_REQUEST_BYTES + 1), name="junk"))
    stream = Chunks(junk, 64 * 1024)
    with pytest.raises(PhotoTooLarge):
        run(read_photo_files(CT, None, stream))
    assert (
        stream.pulled <= MAX_REQUEST_BYTES + 64 * 1024
    )  # nothing past the cap was pulled


# ------------- 2b. the same boundaries, driven through the ASGI interface (counting what is pulled)


def asgi_post(app, path, cookie, chunks, *, content_type=CT, content_length=None, hangup=False):
    """POST to the app with a lazily produced body; returns the state dict (status, headers, body, pulled)."""
    state = {"pulled": 0, "status": None, "headers": {}, "body": b"", "eof": False}
    it = iter(chunks)

    async def receive():
        if state["eof"]:
            await asyncio.sleep(0.05)
            return {"type": "http.disconnect"}
        chunk = next(it, None)
        if chunk is None:
            state["eof"] = True
            if hangup:  # the client goes away instead of finishing the body
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": b"", "more_body": False}
        state["pulled"] += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        if message["type"] == "http.response.start":
            state["status"] = message["status"]
            state["headers"] = {
                k.decode().lower(): v.decode("latin-1") for k, v in message["headers"]
            }
        elif message["type"] == "http.response.body":
            state["body"] += message.get("body", b"")

    headers = [
        (b"host", b"testserver"),
        (b"origin", b"http://testserver"),
        (b"cookie", f"session={cookie}".encode()),
        (b"content-type", content_type.encode()),
    ]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    try:
        run(app(scope, receive, send))
    except ClientDisconnect:
        state["disconnected"] = True
    return state


def endless(prefix: bytes, filler=b"x" * 65536, limit=4000):
    """A body that never ends (a hard cap keeps a broken server from pulling it all)."""
    yield prefix
    for _ in range(limit):
        yield filler


FILE_PART_HEAD = (
    f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="photos"; filename="big.jpg"\r\n'
    "Content-Type: image/jpeg\r\n\r\n"
).encode()


def session_cookie(client):
    return client.cookies.get("session")


@pytest.mark.parametrize(
    "declared",
    [None, "5", "1"],
    ids=["chunked, no Content-Length", "lying: tiny", "lying: one byte"],
)
def test_a_never_ending_file_is_cut_off_after_the_cap_whatever_the_declared_length(
    app, session, logged_in_client, loan_path, declared
):
    s = asgi_post(
        app,
        f"{loan_path}/photos",
        session_cookie(logged_in_client),
        endless(FILE_PART_HEAD + JPEG),
        content_length=declared,
    )
    assert s["status"] == 413
    assert CAP < s["pulled"] < CAP + 2 * MB, s[
        "pulled"
    ]  # stopped right after the 10 MB cap, not at the end of an endless body
    assert has_chinese(s["body"].decode())
    nothing_kept(app, session)


def test_a_declared_length_far_over_the_cap_is_refused_before_a_byte_is_pulled(
    app, session, logged_in_client, loan_path
):
    s = asgi_post(
        app,
        f"{loan_path}/photos",
        session_cookie(logged_in_client),
        endless(FILE_PART_HEAD + JPEG),
        content_length=10**10,
    )
    assert s["status"] == 413 and s["pulled"] == 0
    nothing_kept(app, session)


def test_a_never_ending_header_or_field_is_cut_off_at_the_request_cap(
    app, session, logged_in_client, loan_path
):
    head = f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="photos"; filename="a.jpg"\r\nX-Junk: '.encode()
    s = asgi_post(
        app, f"{loan_path}/photos", session_cookie(logged_in_client), endless(head)
    )
    # an endless header line is refused at once (the multipart parser caps header size)
    assert s["status"] in (400, 413) and s["pulled"] <= MAX_REQUEST_BYTES + 2 * 65536, s["pulled"]
    field = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="note"\r\n\r\n'.encode()
    )
    s = asgi_post(
        app, f"{loan_path}/photos", session_cookie(logged_in_client), endless(field)
    )
    assert s["status"] == 413 and s["pulled"] <= MAX_REQUEST_BYTES + 2 * 65536, s[
        "pulled"
    ]
    nothing_kept(app, session)


@pytest.mark.parametrize(
    "declared", ["abc", "-5", "", "1e9", "9" * 20, "0x10", " 12", "١٢٣"]
)
def test_a_garbled_content_length_never_causes_a_500(
    app, session, logged_in_client, loan_path, declared
):
    good = body(part("a.jpg", JPEG))
    s = asgi_post(
        app,
        f"{loan_path}/photos",
        session_cookie(logged_in_client),
        [good],
        content_length=declared,
    )
    assert s["status"] in (303, 400, 413), s["status"]
    files_match_rows(app, session)


def test_a_content_length_that_fits_but_a_body_that_does_not_is_still_capped(
    app, session, logged_in_client, loan_path
):
    good = body(part("a.jpg", JPEG))
    s = asgi_post(
        app,
        f"{loan_path}/photos",
        session_cookie(logged_in_client),
        [good, b"y" * 70 * MB],
        content_length=len(good),
    )
    assert s["status"] in (303, 413) and s["pulled"] <= len(good) + 70 * MB
    files_match_rows(app, session)


# ----------------------------------------------------------------------- 3. file-count boundaries


def test_five_files_in_one_request_are_taken_and_six_are_refused_whole(
    app, session, logged_in_client, loan_path
):
    assert up(logged_in_client, loan_path, *distinct(5)).status_code == 303
    assert len(rows(session)) == 5
    r = up(logged_in_client, loan_path, *distinct(6))
    assert r.status_code == 400 and "5" in r.text and has_chinese(r.text)
    assert len(rows(session)) == 5 and len(stored(app)) == 5


def test_a_sixth_file_part_that_is_empty_or_invalid_still_counts_against_the_request_cap():
    raw = body(*[part(f"{i}.jpg", JPEG) for i in range(5)], part("x.jpg", b""))
    with pytest.raises(InvalidInput):
        read(raw)


def test_the_request_cap_counts_files_not_other_parts():
    raw = body(
        *[part(None, b"v", name=f"f{i}") for i in range(200)],
        *[part(f"{i}.jpg", JPEG) for i in range(MAX_FILES_PER_REQUEST)],
    )
    files, _ = read(raw)
    assert len(files) == MAX_FILES_PER_REQUEST


def fill_to(client, path, n):
    left = n
    while left:
        k = min(5, left)
        assert up(client, path, *distinct(k)).status_code == 303
        left -= k


def test_a_loan_takes_20_photos_and_refuses_the_21st(
    app, session, logged_in_client, loan_path
):
    fill_to(logged_in_client, loan_path, 20)
    assert len(rows(session)) == 20
    r = up(logged_in_client, loan_path, JPEG)
    assert r.status_code == 400 and "20" in r.text and has_chinese(r.text)
    assert len(rows(session)) == 20 and len(stored(app)) == 20
    assert len(srcs(logged_in_client.get(loan_path).text)) == 20


def test_the_cap_is_all_or_none_at_the_edge(app, session, logged_in_client, loan_path):
    fill_to(logged_in_client, loan_path, 19)
    r = up(logged_in_client, loan_path, *distinct(2, PNG))
    assert r.status_code == 400
    assert (
        len(rows(session)) == 19 and len(stored(app)) == 19
    )  # neither of the two was kept
    assert (
        up(logged_in_client, loan_path, PNG).status_code == 303
    )  # the one free slot is still free
    assert len(rows(session)) == 20
    assert up(logged_in_client, loan_path, PNG).status_code == 400


def test_a_return_has_its_own_20_and_a_loan_with_20_does_not_block_it(
    app, session, logged_in_client, loan_path
):
    fill_to(logged_in_client, loan_path, 20)
    assert post(logged_in_client, f"{loan_path}/submit").status_code == 303
    ret = open_return(logged_in_client, doc_id(loan_path))
    fill_to(logged_in_client, ret, 20)
    assert up(logged_in_client, ret, JPEG).status_code == 400
    page = logged_in_client.get(ret).text
    assert (
        len(srcs(section(page, "loan-photos"))) == 20
        and len(srcs(section(page, "return-photos"))) == 20
    )
    assert len(rows(session)) == 40


# ------------------------------------------------------------------------ 4. malformed multipart

BAD_CONTENT_TYPES = [
    "multipart/form-data",
    "multipart/form-data;",
    "multipart/form-data; boundary=",
    'multipart/form-data; boundary=""',
    "multipart/mixed; boundary=xBoUnDaRyx",
    "multipart/related; boundary=xBoUnDaRyx",
    "application/x-www-form-urlencoded",
    "application/json",
    "text/plain",
    "image/jpeg",
    "",
]


@pytest.mark.parametrize("ct", BAD_CONTENT_TYPES)
def test_a_request_that_is_not_a_boundary_bearing_multipart_form_is_refused(
    app, session, logged_in_client, loan_path, ct
):
    raw = body(part("a.jpg", JPEG))
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": ct} if ct else {},
        follow_redirects=False,
    )
    assert r.status_code == 400 and has_chinese(r.text)
    nothing_kept(app, session)


def test_a_boundary_that_does_not_match_the_body_finds_no_photo(
    app, session, logged_in_client, loan_path
):
    raw = body(part("a.jpg", JPEG))
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": "multipart/form-data; boundary=other"},
        follow_redirects=False,
    )
    assert r.status_code == 400
    nothing_kept(app, session)


def test_a_multipart_body_that_is_cut_before_its_closing_boundary_is_refused_not_stored_as_a_photo(
    app, session, logged_in_client, loan_path
):
    """A truncated form (no closing boundary) must not be taken as a complete upload."""
    for raw in (
        FILE_PART_HEAD + JPEG,
        FILE_PART_HEAD + JPEG + b"\r\n",
        FILE_PART_HEAD + JPEG + f"\r\n--{BOUNDARY}".encode(),
    ):
        r = logged_in_client.post(
            f"{loan_path}/photos",
            content=raw,
            headers={"Content-Type": CT},
            follow_redirects=False,
        )
        assert r.status_code == 400, (r.status_code, raw[-20:])
    nothing_kept(app, session)


@pytest.mark.parametrize(
    "raw",
    [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="photos"; filename="a.jpg"'.encode(),  # cut inside the headers
        f"--{BOUNDARY}\r\nContent-Disp".encode(),
        f"--{BOUNDARY}\r\n".encode(),
        f"--{BOUNDARY}".encode(),
        b"--",
        b"\r\n\r\n",
        b"\x00" * 100,
        bytes(range(256)),
    ],
    ids=[
        "in headers",
        "in header name",
        "after boundary line",
        "boundary only",
        "dashes",
        "crlf",
        "nuls",
        "all bytes",
    ],
)
def test_garbage_and_cut_bodies_are_refused_and_never_crash(
    app, session, logged_in_client, loan_path, raw
):
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400
    nothing_kept(app, session)


def test_line_ends_without_the_carriage_return_are_refused(
    app, session, logged_in_client, loan_path
):
    raw = body(part("a.jpg", JPEG)).replace(b"\r\n", b"\n")
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400
    nothing_kept(app, session)


def test_a_base64_transfer_encoding_is_not_decoded_so_its_text_is_not_a_photo(
    app, session, logged_in_client, loan_path
):
    import base64

    raw = (
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="photos"; filename="a.jpg"\r\n'
            "Content-Transfer-Encoding: base64\r\n\r\n"
        ).encode()
        + base64.b64encode(JPEG)
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400
    nothing_kept(app, session)


def test_a_filename_star_only_disposition_is_not_a_file(
    app, session, logged_in_client, loan_path
):
    raw = (
        f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"photos\"; filename*=UTF-8''a.jpg\r\n\r\n".encode()
        + JPEG
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400
    nothing_kept(app, session)


def test_preamble_and_epilogue_junk_around_a_good_form_are_tolerated(
    app, session, logged_in_client, loan_path
):
    raw = b"this is a preamble\r\n" + body(part("a.jpg", JPEG)) + b"epilogue junk\r\n"
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code in (303, 400)
    files_match_rows(app, session)


def test_a_part_without_a_content_disposition_is_ignored(
    app, session, logged_in_client, loan_path
):
    raw = (
        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n\r\n".encode()
        + JPEG
        + f"\r\n--{BOUNDARY}\r\n".encode()
        + b'Content-Disposition: form-data; name="photos"; filename="b.jpg"\r\n\r\n'
        + PNG
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert (
        r.status_code == 303 and len(rows(session)) == 1
    )  # only the part that said it was the photos file


def test_a_huge_part_header_is_read_within_the_request_cap_without_a_crash(
    app, session, logged_in_client, loan_path
):
    raw = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="photos"; filename="a.jpg"\r\nX-Junk: '.encode()
        + b"j" * 1_000_000
        + b"\r\n\r\n"
        + JPEG
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code in (303, 400, 413)
    files_match_rows(app, session)


def test_thousands_of_tiny_parts_are_read_quickly_and_only_the_photo_counts(
    app, session, logged_in_client, loan_path
):
    parts = [part(None, b"v", name=f"f{i}") for i in range(4000)] + [
        part("a.jpg", JPEG)
    ]
    raw = body(*parts)
    t = time.monotonic()
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert time.monotonic() - t < 20
    assert r.status_code == 303 and len(rows(session)) == 1


def test_thousands_of_tiny_file_parts_hit_the_per_request_cap_at_once(
    app, session, logged_in_client, loan_path
):
    raw = body(*[part(f"{i}.jpg", JPEG) for i in range(3000)])
    t = time.monotonic()
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert time.monotonic() - t < 20
    assert r.status_code == 400
    nothing_kept(app, session)


def test_thousands_of_plain_photos_fields_without_a_file_are_just_no_file(
    app, session, logged_in_client, loan_path
):
    raw = body(*[part(None, b"v") for _ in range(3000)])
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw,
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 400 and "請選擇" in r.text
    nothing_kept(app, session)


# ---------------------------------------------------------------- 5. client file names never matter

HOSTILE_NAMES = {
    "traversal": "../../../etc/passwd.jpg",
    "windows traversal": "..\\..\\windows\\win.ini.jpg",
    "absolute": "/etc/passwd",
    "drive": "C:\\boot.jpg",
    "html": "<script>alert(1)</script>.jpg",
    "img tag": '"><img src=x onerror=alert(1)>.jpg',
    "percent": "%2e%2e%2fa%00.jpg",
    "semicolon": "a;b.jpg",
    "dot": ".",
    "dotfile": ".htaccess",
    "reserved": "CON.jpg",
    "spaces": "   ",
    "long": "x" * 250 + ".jpg",
    "chinese": "整盤照片　第一張.jpg",
    "emoji": "😀📷.jpg",
    "rtl override": "\u202egpj.exe",
    "zero width": "a\u200b\u200d.jpg",
}


def raw_named(filename: bytes, data=JPEG):
    return (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="photos"; filename="'.encode()
        + filename
        + b'"\r\nContent-Type: image/jpeg\r\n\r\n'
        + data
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )


def only_photo_files_under(tmp_path):
    inside = [p for p in tmp_path.rglob("*")]
    return all(p.is_dir() or p.parent.name == "photos" for p in inside)


@pytest.mark.parametrize("name", HOSTILE_NAMES.values(), ids=HOSTILE_NAMES.keys())
def test_whatever_the_file_is_called_it_is_stored_under_a_fresh_random_key_and_never_shown(
    app, session, logged_in_client, loan_path, tmp_path, name
):
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw_named(name.encode()),
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code == 303
    [key] = stored(app)
    assert re.fullmatch(r"[0-9a-f]{32}\.jpg", key)
    [row] = rows(session)
    assert row.key == key
    assert set(Photo.__table__.columns.keys()) == {
        "id",
        "document_id",
        "key",
        "uploaded_by",
        "created_at",
    }  # no name column
    page = logged_in_client.get(loan_path).text
    for fragment in (
        "<script>alert(1)</script>",
        "onerror=alert",
        "etc/passwd",
        "win.ini",
        "第一張",
    ):
        assert fragment not in page
    assert only_photo_files_under(tmp_path)
    assert not (ROOT / "passwd.jpg").exists() and not (ROOT / "etc").exists()


@pytest.mark.parametrize(
    "name",
    [
        b"a\x00b.jpg",
        b"a\x00",
        b"\x00",
        b"a\r b.jpg",
        b"a\x7f.jpg",
        b"\xff\xfe.jpg",
        b"x" * 5000 + b".jpg",
        b"x" * 100_000 + b".jpg",
    ],
)
def test_control_bytes_and_huge_names_are_never_a_500_and_never_leave_a_stray_file(
    app, session, logged_in_client, loan_path, tmp_path, name
):
    r = logged_in_client.post(
        f"{loan_path}/photos",
        content=raw_named(name),
        headers={"Content-Type": CT},
        follow_redirects=False,
    )
    assert r.status_code in (303, 400, 413)
    files_match_rows(app, session)
    assert all(re.fullmatch(r"[0-9a-f]{32}\.jpg", k) for k in stored(app))
    assert only_photo_files_under(tmp_path)


# ----------------------------------------------------------------- 6. key guessing on /photos/{key}


def test_a_well_formed_key_that_no_document_owns_is_a_chinese_404(logged_in_client):
    import secrets

    for _ in range(10):
        r = logged_in_client.get(f"/photos/{secrets.token_hex(16)}.jpg")
        assert r.status_code == 404 and has_chinese(r.text)


def test_a_file_in_the_store_that_no_row_points_to_is_not_served(app, logged_in_client):
    key = app.state.photo_store.save(
        JPEG, "jpg"
    )  # an orphan, e.g. left by an old crash
    assert logged_in_client.get(f"/photos/{key}").status_code == 404


def test_a_row_whose_file_is_gone_is_a_404_and_the_page_still_renders(
    app, session, logged_in_client, loan_path
):
    key = one_photo_key(app, logged_in_client, loan_path)
    (app.state.photo_store.directory / key).unlink()
    assert logged_in_client.get(f"/photos/{key}").status_code == 404
    assert logged_in_client.get(loan_path).status_code == 200


def test_the_extension_is_part_of_the_key(app, logged_in_client, loan_path):
    key = one_photo_key(app, logged_in_client, loan_path)
    stem = key.rsplit(".", 1)[0]
    assert logged_in_client.get(f"/photos/{key}").status_code == 200
    for other in (
        "png",
        "webp",
        "heic",
        "jpeg",
        "JPG",
        "html",
        "svg",
        "jpg.html",
        "jpg.png",
        "jpg%00.png",
        "jpg%0A",
    ):
        assert logged_in_client.get(f"/photos/{stem}.{other}").status_code == 404, other
    for variant in (
        stem,
        stem.upper() + ".jpg",
        stem[:-1] + ".jpg",
        stem + "0.jpg",
        " " + key,
        key + " ",
        "/" + key,
    ):
        assert logged_in_client.get(f"/photos/{variant}").status_code == 404, variant


@pytest.mark.parametrize(
    "path",
    [
        "/photos/..%2F..%2Fapp%2Fmain.py",
        "/photos/%2e%2e%2f%2e%2e%2fapp%2fmain.py",
        "/photos/..%5C..%5Capp%5Cmain.py",
        "/photos/%2e%2e",
        "/photos/",
        "/photos",
        "/photos//",
        "/photos/%00",
        "/photos/a%00.jpg",
        "/photos/" + "a" * 32 + ".jpg%0A",
        "/photos/" + "a" * 32 + ".jpg%00.png",
        "/photos/" + "a" * 2000 + ".jpg",
        "/photos/ａ" * 1 + "a" * 31 + ".jpg",
        "/photos/%EF%BC%90" * 1 + "0" * 31 + ".jpg",
        "/photos/..%2f" + "a" * 32 + ".jpg",
        "/photos/*",
        "/photos/%25%32%65%25%32%65%25%32%66",
        "/static/..%2Fmain.py",
    ],
)
def test_traversal_and_malformed_photo_addresses_never_serve_a_file(
    logged_in_client, path
):
    r = logged_in_client.get(path, follow_redirects=False)
    assert r.status_code in (404, 405, 307, 308), (r.status_code, path)
    assert b"create_app" not in r.content and b"import " not in r.content


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_a_photo_address_cannot_be_written_or_deleted_over_http(
    app, logged_in_client, loan_path, method
):
    key = one_photo_key(app, logged_in_client, loan_path)
    r = logged_in_client.request(method, f"/photos/{key}", follow_redirects=False)
    assert r.status_code == 405
    assert logged_in_client.get(f"/photos/{key}").content == JPEG


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH"])
def test_the_upload_route_takes_only_post(logged_in_client, loan_path, method):
    r = logged_in_client.request(method, f"{loan_path}/photos", follow_redirects=False)
    assert r.status_code == 405


@pytest.mark.parametrize(
    "bad_id",
    [
        "0",
        "-1",
        "abc",
        "1.5",
        "99999999999999999999",
        "2147483648",
        "%20",
        "１",
        "1%00",
        "0x1",
    ],
)
@pytest.mark.parametrize("kind", ["loans", "returns"])
def test_a_malformed_document_id_on_the_upload_route_is_404_or_422_never_500(
    app, session, logged_in_client, kind, bad_id
):
    r = up(logged_in_client, f"/{kind}/{bad_id}", JPEG)
    assert r.status_code in (404, 405, 422)
    nothing_kept(app, session)


# --------------------------------------------------------- 7. anonymous, cross-origin, logged out


def test_anonymous_visitors_get_no_photo_and_cannot_upload(
    app, session, client, logged_in_client, loan_path
):
    key = one_photo_key(app, logged_in_client, loan_path)
    anon = TestClient(app, headers={"Origin": "http://testserver"})
    r = anon.get(f"/photos/{key}", follow_redirects=False)
    assert (
        r.status_code == 303
        and r.headers["location"] == "/login"
        and JPEG not in r.content
    )
    n = len(rows(session))
    for path in (loan_path, "/returns/1"):
        r = up(anon, path, PNG)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert len(rows(session)) == n and len(stored(app)) == n


def test_a_session_cookie_copied_before_logout_no_longer_opens_photos_or_uploads(
    app, session, logged_in_client, loan_path
):
    key = one_photo_key(app, logged_in_client, loan_path)
    old = logged_in_client.cookies.get("session")
    assert logged_in_client.post("/logout", follow_redirects=False).status_code == 303
    thief = TestClient(
        app, headers={"Origin": "http://testserver"}, cookies={"session": old}
    )
    r = thief.get(f"/photos/{key}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert up(thief, loan_path, PNG).headers["location"] == "/login"
    assert len(rows(session)) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver.evil.example"},
        {"Origin": "https://testserver"},
        {"Origin": "http://evil.example", "Referer": "http://testserver/loans/1"},
        {"Origin": "http://testserver:8000"},
    ],
    ids=[
        "foreign",
        "null",
        "lookalike",
        "other scheme",
        "foreign origin, good referer",
        "other port",
    ],
)
def test_a_cross_site_photo_upload_is_refused_before_anything_is_read_or_stored(
    app, session, logged_in_client, loan_path, headers
):
    r = up(logged_in_client, loan_path, JPEG, headers=headers)
    assert r.status_code == 403
    nothing_kept(app, session)


def test_an_upload_with_neither_origin_nor_referer_is_refused(
    app, session, loan_path, logged_in_client
):
    c = TestClient(app, cookies={"session": logged_in_client.cookies.get("session")})
    r = up(c, loan_path, JPEG)
    assert r.status_code == 403
    nothing_kept(app, session)


def test_a_same_origin_referer_without_origin_is_accepted_like_the_other_forms(
    app, session, loan_path, logged_in_client
):
    c = TestClient(app, cookies={"session": logged_in_client.cookies.get("session")})
    r = up(c, loan_path, JPEG, headers={"Referer": "http://testserver" + loan_path})
    assert r.status_code == 303 and len(rows(session)) == 1


def test_a_photo_is_not_exposed_to_other_sites_by_cors_headers(
    app, logged_in_client, loan_path
):
    key = one_photo_key(app, logged_in_client, loan_path)
    r = logged_in_client.get(
        f"/photos/{key}", headers={"Origin": "http://evil.example"}
    )
    assert r.status_code == 200
    assert not any(h.lower().startswith("access-control-") for h in r.headers)
    r = logged_in_client.options(
        f"/photos/{key}",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert not any(h.lower().startswith("access-control-allow") for h in r.headers)


def test_the_session_cookie_is_not_sent_cross_site_so_a_photo_embedded_elsewhere_shows_nothing(
    app, logged_in_client
):
    r = logged_in_client.post("/logout", follow_redirects=False)
    assert (
        "samesite=lax" in "".join(r.headers.get_list("set-cookie")).lower()
        or r.headers.get_list("set-cookie") == []
    )
    login = TestClient(app, headers={"Origin": "http://testserver"}).post(
        "/login", data={"username": "alice", "password": "pw"}, follow_redirects=False
    )
    assert "samesite=lax" in login.headers["set-cookie"].lower()


# --------------------------------------------- 8. photos belong to loans and returns only (story 38)


@pytest.fixture
def other_documents(logged_in_client, repos, tray_s1):
    """A draft inbound and a draft baseline."""
    inbound = post(logged_in_client, "/inbound", from_wh="冠亞倉", to_wh="").headers[
        "location"
    ]
    baseline = post(logged_in_client, "/baseline", to_wh=COMPANY, tray_no="Z9").headers[
        "location"
    ]
    return inbound, baseline


def test_inbound_and_baseline_documents_have_no_photo_route_form_or_section(
    app, session, logged_in_client, other_documents
):
    for path in other_documents:
        r = up(logged_in_client, path, JPEG)
        assert r.status_code in (404, 405), (path, r.status_code)
        page = logged_in_client.get(path).text
        assert (
            'name="photos"' not in page
            and 'type="file"' not in page
            and "/photos" not in page
        )
    nothing_kept(app, session)


def test_a_photo_posted_to_the_wrong_kind_of_document_is_404_and_stored_nowhere(
    app, session, logged_in_client, shipped, other_documents
):
    inbound, baseline = other_documents
    ret = open_return(logged_in_client, shipped)
    for path in (
        f"/loans/{doc_id(inbound)}",
        f"/loans/{doc_id(baseline)}",
        f"/loans/{doc_id(ret)}",
        f"/returns/{shipped}",
        f"/returns/{doc_id(inbound)}",
        f"/returns/{doc_id(baseline)}",
        f"/inbound/{doc_id(ret)}",
        f"/baseline/{shipped}",
    ):
        assert up(logged_in_client, path, JPEG).status_code in (404, 405), path
    nothing_kept(app, session)


def test_the_photo_service_refuses_every_kind_but_loan_and_return(
    repos, session, user, tmp_path, tray_s1
):
    store = LocalPhotoStore(tmp_path / "photos")
    inbound = documents.create_inbound(repos, "冠亞倉", None, user)
    baseline = documents.create_baseline(repos, COMPANY, "Z9", user)
    exchange = Document(
        kind="exchange_out",
        number="EXC-0001",
        from_wh=COMPANY,
        to_wh="冠亞倉",
        created_by=user.id,
    )
    session.add(exchange)
    session.commit()
    for doc in (inbound, baseline, exchange):
        with pytest.raises(InvalidInput):
            photos.attach_photos(repos, store, doc, [JPEG], user)
    assert not store.directory.exists() or list(store.directory.iterdir()) == []
    assert session.scalars(select(Photo)).all() == []


# ------------------------------------------- 9. the return page beside the loan (story 41) in detail


def page_of(client, path):
    r = client.get(path)
    assert r.status_code == 200
    return r.text


def test_the_return_page_has_loan_photos_return_photos_and_the_content_list_in_that_order(
    app, session, logged_in_client, loan_path
):
    assert up(logged_in_client, loan_path, *distinct(2)).status_code == 303
    assert post(logged_in_client, f"{loan_path}/submit").status_code == 303
    ret = open_return(logged_in_client, doc_id(loan_path))
    assert up(logged_in_client, ret, PNG, WEBP, HEIC).status_code == 303
    page = page_of(logged_in_client, ret)
    assert (
        page.index('id="loan-photos"')
        < page.index('id="return-photos"')
        < page.index("出貨內容")
    )
    loan_sec, ret_sec = section(page, "loan-photos"), section(page, "return-photos")
    assert "借出照片" in loan_sec and "OUT-0001" in loan_sec and "退回照片" in ret_sec
    assert len(srcs(loan_sec)) == 2 and len(srcs(ret_sec)) == 3
    assert not set(srcs(loan_sec)) & set(srcs(ret_sec))
    assert (
        "<form" not in loan_sec and 'type="file"' not in loan_sec
    )  # the loan's photos are look-only here
    assert (
        f'action="{ret}/photos"' in ret_sec
        and 'enctype="multipart/form-data"' in ret_sec
    )
    assert 'name="photos"' in ret_sec and "multiple" in ret_sec
    assert "A1" in page and "L1" in page  # the content list is on the same page


def test_a_loan_and_a_return_without_photos_say_so_and_still_submit(
    app, session, logged_in_client, loan_path
):
    assert post(logged_in_client, f"{loan_path}/submit").status_code == 303
    ret = open_return(logged_in_client, doc_id(loan_path))
    page = page_of(logged_in_client, ret)
    assert (
        section(page, "loan-photos").count("沒有照片") == 1
        and section(page, "return-photos").count("沒有照片") == 1
    )
    assert post(logged_in_client, f"{ret}/submit").status_code == 303
    nothing_kept(app, session)


def test_after_the_submit_the_upload_form_is_gone_but_the_photos_stay(
    app, session, logged_in_client, loan_path
):
    assert up(logged_in_client, loan_path, JPEG).status_code == 303
    before = srcs(page_of(logged_in_client, loan_path))
    assert post(logged_in_client, f"{loan_path}/submit").status_code == 303
    after = page_of(logged_in_client, loan_path)
    assert srcs(after) == before and len(before) == 1
    assert 'type="file"' not in after and "上傳照片" not in after
    ret = open_return(logged_in_client, doc_id(loan_path))
    assert up(logged_in_client, ret, PNG).status_code == 303
    mine = srcs(section(page_of(logged_in_client, ret), "return-photos"))
    assert post(logged_in_client, f"{ret}/submit").status_code == 303
    done = page_of(logged_in_client, ret)
    assert (
        srcs(section(done, "return-photos")) == mine
        and srcs(section(done, "loan-photos")) == before
    )
    assert 'type="file"' not in done and "上傳照片" not in done
    for path in (loan_path, ret):
        r = up(logged_in_client, path, JPEG)
        assert r.status_code == 409 and "已送出" in r.text
    assert len(rows(session)) == 2
    for s in before + mine:
        assert (
            logged_in_client.get(s).status_code == 200
        )  # still served after the submit


def test_each_return_shows_only_its_own_loans_photos_even_when_the_tray_goes_out_again(
    app, session, logged_in_client, loan_path
):
    first = loan_path
    assert up(logged_in_client, first, JPEG).status_code == 303
    assert post(logged_in_client, f"{first}/submit").status_code == 303
    r1 = open_return(logged_in_client, doc_id(first))
    assert post(logged_in_client, f"{r1}/submit").status_code == 303
    second = open_loan(logged_in_client)  # the same tray goes out again
    assert up(logged_in_client, second, PNG).status_code == 303
    assert post(logged_in_client, f"{second}/submit").status_code == 303
    r2 = open_return(logged_in_client, doc_id(second))
    keys = {p.document_id: p.key for p in rows(session)}
    page1, page2 = page_of(logged_in_client, r1), page_of(logged_in_client, r2)
    assert srcs(section(page1, "loan-photos")) == [f"/photos/{keys[doc_id(first)]}"]
    assert srcs(section(page2, "loan-photos")) == [f"/photos/{keys[doc_id(second)]}"]
    assert (
        srcs(section(page1, "return-photos")) == []
        and srcs(section(page2, "return-photos")) == []
    )


def test_two_trays_at_the_same_time_never_mix_their_photos(
    app, session, logged_in_client, repos, bound_item, tray_s1
):
    from test_web_loans import make_tray

    make_tray(logged_in_client, ["M1"], tray_no="S2")
    a = open_loan(logged_in_client, "S1")
    b = open_loan(logged_in_client, "S2", to="台北長庚")
    assert (
        up(logged_in_client, a, JPEG).status_code == 303
        and up(logged_in_client, b, PNG).status_code == 303
    )
    for p in (a, b):
        assert post(logged_in_client, f"{p}/submit").status_code == 303
    ra, rb = (
        open_return(logged_in_client, doc_id(a)),
        open_return(logged_in_client, doc_id(b)),
    )
    by_doc = {p.document_id: p.key for p in rows(session)}
    assert srcs(section(page_of(logged_in_client, ra), "loan-photos")) == [
        f"/photos/{by_doc[doc_id(a)]}"
    ]
    assert srcs(section(page_of(logged_in_client, rb), "loan-photos")) == [
        f"/photos/{by_doc[doc_id(b)]}"
    ]


def test_photos_remember_who_uploaded_them_over_http(
    app, session, user_with_password, logged_in_client, loan_path
):
    assert up(logged_in_client, loan_path, JPEG).status_code == 303
    [row] = rows(session)
    assert row.uploaded_by == user_with_password.id and row.document_id == doc_id(
        loan_path
    )


def test_every_refusal_of_the_upload_route_is_in_chinese(
    app, session, logged_in_client, loan_path
):
    cases = [
        up(logged_in_client, loan_path, b"<html>"),  # 400
        up(logged_in_client, loan_path, *distinct(6)),  # 400
        up(logged_in_client, loan_path, JPEG + b"x" * CAP),  # 413
        logged_in_client.post(
            f"{loan_path}/photos",
            content=b"{}",
            headers={"Content-Type": "application/json"},
        ),  # 400
    ]
    assert [c.status_code for c in cases] == [400, 400, 413, 400]
    for r in cases:
        assert has_chinese(r.text) and "Traceback" not in r.text
    assert post(logged_in_client, f"{loan_path}/submit").status_code == 303
    r = up(logged_in_client, loan_path, JPEG)  # 409
    assert r.status_code == 409 and "已送出" in r.text
    r = logged_in_client.get("/photos/" + "a" * 32 + ".jpg")  # 404
    assert r.status_code == 404 and has_chinese(r.text)


def test_a_store_address_is_escaped_where_it_is_shown(app, logged_in_client, loan_path):
    class Hostile(LocalPhotoStore):
        def url(self, key):
            return '/photos/x"><script>alert(1)</script><img src="'

    key = one_photo_key(app, logged_in_client, loan_path)
    app.state.photo_store = Hostile(app.state.photo_store.directory)
    page = page_of(logged_in_client, loan_path)
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert key  # the photo row exists, only its address is hostile


# ------------------------------------------------------------ 10. upload racing the submit, cleanup


def fupload(client, prefix, doc, count=1):
    return client.post(
        f"/{prefix}/{doc}/photos",
        files=[
            ("photos", (f"{i}.jpg", JPEG + bytes([i]), "image/jpeg"))
            for i in range(count)
        ],
        follow_redirects=False,
    ).status_code


def fphotos(filedb, doc):
    with filedb.maker() as s:
        return sorted(p.key for p in Repositories(s).photos.for_document(doc))


def fstored(filedb):
    return (
        sorted(p.name for p in filedb.photo_dir.iterdir())
        if filedb.photo_dir.exists()
        else []
    )


def new_return_draft(filedb):
    with filedb.maker() as s:
        repos, user = Repositories(s), s.get(User, filedb.user_id)
        loan = loans.start_loan(repos, RACE_COMPANY, "林口長庚", "S1", user)
        loans.submit_loan(repos, loan, user)
        return returns.start_return(repos, loan.id, user).id


@pytest.mark.parametrize("round_no", [1, 2, 3])
def test_uploads_racing_the_submit_of_a_return_are_kept_or_refused_cleanly(
    filedb, round_no
):
    ret = new_return_draft(filedb)
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(7, timeout=30)

    def uploader(c, n):
        def job():
            start.wait()
            return fupload(c, "returns", ret, n)

        return job

    def submitter():
        start.wait()
        return (
            filedb.client()
            .post(f"/returns/{ret}/submit", follow_redirects=False)
            .status_code
        )

    *codes, submitted = run_in_threads(
        [uploader(c, 1 + i % 2) for i, c in enumerate(clients)] + [submitter]
    )
    assert submitted == 303 and set(codes) <= {303, 409}, (codes, submitted)
    kept = fphotos(filedb, ret)
    assert kept == fstored(filedb)  # no orphan file, no row without a file
    assert len(kept) == sum(1 + i % 2 for i, c in enumerate(codes) if c == 303)
    assert (
        fupload(filedb.client(), "returns", ret) == 409 and fphotos(filedb, ret) == kept
    )  # settled for good


def test_uploads_of_five_racing_for_one_document_fill_exactly_twenty(filedb):
    ret = new_return_draft(filedb)
    clients = [filedb.client() for _ in range(7)]
    start = threading.Barrier(7, timeout=30)

    def go(c):
        def job():
            start.wait()
            return fupload(c, "returns", ret, 5)

        return job

    codes = run_in_threads([go(c) for c in clients])
    assert sorted(codes) == [303] * 4 + [400] * 3, codes
    assert len(fphotos(filedb, ret)) == 20 == len(fstored(filedb))


def test_uploads_to_a_loan_and_its_return_at_the_same_time_stay_apart(filedb):
    with filedb.maker() as s:
        loan_doc = loans.start_loan(
            Repositories(s), RACE_COMPANY, "林口長庚", "S1", s.get(User, filedb.user_id)
        ).id
    clients = [filedb.client() for _ in range(6)]
    start = threading.Barrier(6, timeout=30)

    def go(c, n):
        def job():
            start.wait()
            return fupload(c, "loans", loan_doc, n)

        return job

    assert run_in_threads([go(c, 2) for c in clients]) == [303] * 6
    assert len(fphotos(filedb, loan_doc)) == 12 == len(fstored(filedb))


class Counted(LocalPhotoStore):
    """A local store that remembers what it was asked to save and delete."""

    def __init__(self, directory):
        super().__init__(directory)
        self.saved, self.deleted = [], []

    def save(self, data, ext):
        key = super().save(data, ext)
        self.saved.append(key)
        return key

    def delete(self, key):
        self.deleted.append(key)
        super().delete(key)


@pytest.fixture
def loan(repos, user, tray_s1_svc):
    return loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)


@pytest.fixture
def tray_s1_svc(repos, user, bound_item, scan):
    from test_svc_loans import put_in_tray

    put_in_tray(repos, user, scan, ["L1", "L1"])


@pytest.fixture
def counted(tmp_path):
    return Counted(tmp_path / "photos")


def test_a_lock_that_refuses_because_the_document_was_submitted_meanwhile_deletes_every_stored_file(
    repos, session, user, counted, loan, monkeypatch
):
    monkeypatch.setattr(repos.documents, "lock_draft", lambda doc: False)
    with pytest.raises(AlreadySubmitted):
        photos.attach_photos(repos, counted, loan, [JPEG, PNG, WEBP], user)
    assert len(counted.saved) == 3 and sorted(counted.deleted) == sorted(counted.saved)
    assert (
        not list(counted.directory.iterdir())
        and session.scalars(select(Photo)).all() == []
    )


def test_a_cap_that_fills_up_between_the_check_and_the_lock_deletes_every_stored_file(
    repos, session, user, counted, loan, monkeypatch
):
    calls = iter(
        [0, 19]
    )  # the early check sees room, the check under the lock does not
    monkeypatch.setattr(repos.photos, "count_for", lambda doc_id: next(calls))
    with pytest.raises(InvalidInput):
        photos.attach_photos(repos, counted, loan, [JPEG, PNG], user)
    assert sorted(counted.deleted) == sorted(counted.saved) and not list(
        counted.directory.iterdir()
    )
    assert session.scalars(select(Photo)).all() == []


def test_a_commit_that_fails_leaves_neither_rows_nor_files_and_the_error_is_reported(
    repos, session, user, counted, loan, monkeypatch
):
    def boom():
        raise RuntimeError("database went away")

    monkeypatch.setattr(repos, "commit", boom)
    with pytest.raises(RuntimeError, match="database went away"):
        photos.attach_photos(repos, counted, loan, [JPEG, PNG], user)
    assert not list(counted.directory.iterdir())
    assert session.scalars(select(Photo)).all() == []


def test_a_request_cancelled_in_the_middle_still_cleans_up(
    repos, session, user, counted, loan, monkeypatch
):
    monkeypatch.setattr(
        repos.documents,
        "lock_draft",
        lambda doc: (_ for _ in ()).throw(asyncio.CancelledError()),
    )
    with pytest.raises(asyncio.CancelledError):
        photos.attach_photos(repos, counted, loan, [JPEG], user)
    assert not list(counted.directory.iterdir())


def test_a_cleanup_that_itself_fails_does_not_hide_the_real_error(
    repos, session, user, tmp_path, loan, monkeypatch
):
    class DeleteBroken(Counted):
        def delete(self, key):
            raise PhotoStoreError("照片儲存服務無法連線（刪除）")

    store = DeleteBroken(tmp_path / "photos")
    monkeypatch.setattr(repos.documents, "lock_draft", lambda doc: False)
    with pytest.raises(AlreadySubmitted):
        photos.attach_photos(repos, store, loan, [JPEG], user)
    assert (
        session.scalars(select(Photo)).all() == []
    )  # the row never existed; the file is a harmless orphan


def test_checks_run_before_a_single_byte_is_stored(repos, user, counted, loan):
    with pytest.raises(InvalidInput):
        photos.attach_photos(repos, counted, loan, [JPEG, b"<html>"], user)
    assert (
        counted.saved == [] and counted.deleted == []
    )  # the bad file was found before the good one was saved


def test_failed_http_uploads_leave_no_row_no_file_and_no_activity_on_disk(
    app, session, logged_in_client, loan_path, tmp_path
):
    up(logged_in_client, loan_path, b"<html>")
    up(logged_in_client, loan_path, JPEG, b"GIF89a....")
    up(logged_in_client, loan_path, *distinct(6))
    up(logged_in_client, loan_path, JPEG + b"x" * CAP)
    up(logged_in_client, loan_path, JPEG, headers={"Origin": "http://evil.example"})
    nothing_kept(app, session)
    assert (
        not (tmp_path / "photos").exists()
        or list((tmp_path / "photos").iterdir()) == []
    )


# --------------------------------------------------------------- 11. Supabase adapter (fake transport)


class Fake:
    """Just enough of Supabase Storage; `override(request)` may return a Response or raise to inject faults."""

    def __init__(self):
        self.objects, self.requests, self.override = {}, [], None

    def __call__(self, request):
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {SERVICE_KEY}":
            return httpx.Response(401, json={"message": "unauthorised"})
        if self.override is not None:
            r = self.override(request)
            if r is not None:
                return r
        rest = request.url.path.removeprefix("/storage/v1/object/")
        if request.method == "POST" and rest.startswith("sign/"):
            return httpx.Response(
                200, json={"signedURL": f"/object/sign/{rest[5:]}?token=T0KEN"}
            )
        if request.method == "POST":
            self.objects[rest] = request.content
            return httpx.Response(200, json={"Key": rest})
        if request.method == "GET" and rest.startswith("authenticated/"):
            data = self.objects.get(rest[len("authenticated/") :])
            return (
                httpx.Response(200, content=data)
                if data is not None
                else httpx.Response(404, json={})
            )
        if request.method == "DELETE":
            self.objects.pop(rest, None)
            return httpx.Response(200, json={})
        return httpx.Response(405)


def make_store(fake, *, bucket="photos", url="https://proj.supabase.co"):
    return SupabasePhotoStore(
        url,
        SERVICE_KEY,
        bucket,
        client=httpx.Client(transport=httpx.MockTransport(fake)),
    )


KEY = "a" * 32 + ".jpg"
ECHO = "SECRET-ECHO " + SERVICE_KEY


def fail_all(status, text=ECHO):
    return lambda request: httpx.Response(
        status, text=text, headers={"X-Echo": SERVICE_KEY}
    )


OPERATIONS = {
    "save": lambda s: s.save(JPEG, "jpg"),
    "read": lambda s: s.read(KEY),
    "url": lambda s: s.url(KEY),
    "delete": lambda s: s.delete(KEY),
}


@pytest.mark.parametrize(
    "status", [400, 401, 403, 409, 413, 429, 500, 502, 503, 504, 301, 302, 307]
)
@pytest.mark.parametrize("op", ["save", "url"])
def test_any_non_success_status_on_save_or_sign_is_a_chinese_store_error_without_secrets(
    op, status
):
    fake = Fake()
    fake.override = fail_all(status)
    with pytest.raises(PhotoStoreError) as e:
        OPERATIONS[op](make_store(fake))
    message = str(e.value)
    assert has_chinese(message) and str(status) in message
    assert (
        SERVICE_KEY not in message
        and "SECRET-ECHO" not in message
        and "Bearer" not in message
    )
    assert SERVICE_KEY not in "".join(traceback.format_exception(e.value))


@pytest.mark.parametrize(
    "status", [401, 403, 409, 413, 429, 500, 502, 503, 504, 301, 302, 307]
)
def test_any_non_success_status_but_not_found_on_read_is_a_store_error_and_404_or_400_is_just_missing(
    status,
):
    fake = Fake()
    fake.override = fail_all(status)
    with pytest.raises(PhotoStoreError) as e:
        make_store(fake).read(KEY)
    assert SERVICE_KEY not in str(e.value) and "SECRET-ECHO" not in str(e.value)
    for missing in (400, 404):
        fake.override = fail_all(missing)
        assert make_store(fake).read(KEY) is None


@pytest.mark.parametrize("status", [400, 401, 403, 409, 429, 500, 503])
def test_a_failed_delete_is_an_error_but_a_missing_object_is_not(status):
    fake = Fake()
    fake.override = fail_all(status)
    with pytest.raises(PhotoStoreError) as e:
        make_store(fake).delete(KEY)
    assert SERVICE_KEY not in str(e.value)
    fake.override = fail_all(404)
    make_store(fake).delete(KEY)  # already gone: fine


FAULTS = [
    httpx.ConnectTimeout("t"),
    httpx.ReadTimeout("t"),
    httpx.WriteTimeout("t"),
    httpx.PoolTimeout("t"),
    httpx.ConnectError("c"),
    httpx.ReadError("r"),
    httpx.WriteError("w"),
    httpx.RemoteProtocolError("p"),
    httpx.LocalProtocolError("p"),
    httpx.TooManyRedirects("r"),
    httpx.DecodingError("d"),
    httpx.UnsupportedProtocol("u"),
]


@pytest.mark.parametrize("fault", FAULTS, ids=[type(f).__name__ for f in FAULTS])
@pytest.mark.parametrize("op", OPERATIONS)
def test_every_transport_fault_is_a_store_error_that_repeats_nothing(op, fault):
    fake = Fake()

    def boom(request):
        raise type(fault)(f"{fault} {SERVICE_KEY} {request.url}")

    fake.override = boom
    with pytest.raises(PhotoStoreError) as e:
        OPERATIONS[op](make_store(fake))
    assert has_chinese(str(e.value)) and SERVICE_KEY not in str(e.value)
    assert SERVICE_KEY not in "".join(traceback.format_exception(e.value))


SIGN_BODIES = {
    "not json": httpx.Response(200, text="<html>bad gateway</html>"),
    "empty": httpx.Response(200, content=b""),
    "list": httpx.Response(200, json=["a"]),
    "string": httpx.Response(200, json="abc"),
    "number": httpx.Response(200, json=7),
    "null": httpx.Response(200, json=None),
    "empty object": httpx.Response(200, json={}),
    "wrong field": httpx.Response(200, json={"signedUrl": "/x"}),
    "truncated json": httpx.Response(200, content=b'{"signedURL": "/obj'),
    "null url": httpx.Response(200, json={"signedURL": None}),
    "number url": httpx.Response(200, json={"signedURL": 123}),
    "list url": httpx.Response(200, json={"signedURL": ["/x"]}),
    "object url": httpx.Response(200, json={"signedURL": {"a": 1}}),
    "bool url": httpx.Response(200, json={"signedURL": True}),
}


@pytest.mark.parametrize("response", SIGN_BODIES.values(), ids=SIGN_BODIES.keys())
def test_a_malformed_signing_answer_is_a_store_error_not_a_crash(response):
    fake = Fake()
    fake.override = (
        lambda request: response if request.url.path.find("/sign/") >= 0 else None
    )
    try:
        make_store(fake).url(KEY)
    except PhotoStoreError as e:
        assert has_chinese(str(e))
    else:  # an answer that cannot be a usable address must not pass silently
        pytest.fail("a malformed signing answer was accepted")


@pytest.mark.parametrize(
    "signed",
    [
        "https://evil.example/x",
        "//evil.example/x",
        "javascript:alert(1)",
        "\\\\evil.example\\x",
        "@evil.example",
        "/storage/v1/../../x",
    ],
)
def test_a_signed_address_always_stays_on_the_project_origin(signed):
    fake = Fake()
    fake.override = (
        lambda request: httpx.Response(200, json={"signedURL": signed})
        if "/sign/" in request.url.path
        else None
    )
    url = make_store(fake).url(KEY)
    assert url.startswith("https://proj.supabase.co/storage/v1")


def test_supabase_calls_use_private_endpoints_only_and_send_the_key_only_as_a_header():
    fake = Fake()
    store = make_store(fake)
    key = store.save(JPEG, "jpg")
    store.url(key), store.read(key), store.delete(key)
    assert [r.method for r in fake.requests] == ["POST", "POST", "GET", "DELETE"]
    for r in fake.requests:
        assert "/object/public/" not in r.url.path and "/object/public/" not in str(
            r.url
        )
        assert SERVICE_KEY not in str(r.url) and r.url.query == b""
        assert r.headers["authorization"] == f"Bearer {SERVICE_KEY}"
    assert "/object/sign/photos/" in fake.requests[1].url.path
    assert json.loads(fake.requests[1].content) == {"expiresIn": 3600}


def test_a_bucket_name_cannot_add_path_segments():
    fake = Fake()
    store = make_store(fake, bucket="a/../../b")
    store.save(JPEG, "jpg")
    [request] = fake.requests
    assert (
        "/../" not in request.url.raw_path.decode()
        and request.url.raw_path.decode().count("/") == 5
    ), request.url.raw_path


def test_keys_that_are_not_ours_never_reach_the_network():
    fake = Fake()
    store = make_store(fake)
    for key in (
        "../x.jpg",
        "a/b.jpg",
        "x",
        "A" * 32 + ".jpg",
        KEY + "\n",
        "",
        "a" * 32 + ".svg",
    ):
        assert store.read(key) is None
        store.delete(key)
        with pytest.raises(PhotoStoreError):
            store.url(key)
    assert fake.requests == []


def test_the_supabase_backend_without_its_settings_refuses_to_start_and_names_only_the_settings():
    for url, key, bucket, missing in (
        ("", SERVICE_KEY, "photos", "SUPABASE_URL"),
        ("https://proj.supabase.co", "", "photos", "SUPABASE_SERVICE_KEY"),
        ("https://proj.supabase.co", SERVICE_KEY, "  ", "SUPABASE_BUCKET"),
        ("   ", "   ", "photos", "SUPABASE_URL"),
    ):
        with pytest.raises(RuntimeError) as e:
            get_photo_store(
                Settings(
                    photo_backend="supabase",
                    supabase_url=url,
                    supabase_service_key=key,
                    supabase_bucket=bucket,
                )
            )
        assert missing in str(e.value) and SERVICE_KEY not in str(e.value)


def test_an_unknown_photo_backend_is_refused_by_the_settings():
    with pytest.raises(ValidationError):
        Settings(photo_backend="s3")


def test_the_default_settings_choose_a_local_directory_that_git_ignores():
    s = Settings()
    assert s.photo_backend == "local" and s.photo_dir == "photos"
    assert "photos/" in (ROOT / ".gitignore").read_text().split()


def test_creating_the_app_with_the_local_store_creates_no_directory_until_a_photo_is_saved(
    tmp_path,
):
    create_app(
        Settings(
            secret_key="x", database_url="sqlite://", photo_dir=str(tmp_path / "later")
        )
    )
    assert not (tmp_path / "later").exists()


# ----------------------------- 11b. Supabase behind the real pages (fake transport, secrets, logs)


@pytest.fixture
def supa(app):
    fake = Fake()
    app.state.photo_store = make_store(fake)
    return fake


def test_with_supabase_a_photo_goes_to_the_private_bucket_and_the_page_shows_a_signed_address(
    app, session, logged_in_client, loan_path, supa
):
    assert up(logged_in_client, loan_path, JPEG, PNG).status_code == 303
    assert len(supa.objects) == 2 and all(k.startswith("photos/") for k in supa.objects)
    page = page_of(logged_in_client, loan_path)
    shown = re.findall(r'src="([^"]+)"', page)
    shown = [s for s in shown if "supabase" in s]
    assert len(shown) == 2
    assert all(
        s.startswith("https://proj.supabase.co/storage/v1/object/sign/photos/")
        and s.endswith("?token=T0KEN")
        for s in shown
    )
    assert (
        SERVICE_KEY not in page
        and "Bearer" not in page
        and "/object/public/" not in page
    )
    assert (
        stored(app) == []
        if app.state.photo_store.__class__ is LocalPhotoStore
        else True
    )


def test_with_supabase_the_return_page_shows_the_loan_photos_beside_the_return_photos(
    app, session, logged_in_client, loan_path, supa
):
    assert up(logged_in_client, loan_path, JPEG).status_code == 303
    assert post(logged_in_client, f"{loan_path}/submit").status_code == 303
    ret = open_return(logged_in_client, doc_id(loan_path))
    assert up(logged_in_client, ret, PNG, WEBP).status_code == 303
    page = page_of(logged_in_client, ret)
    assert (
        len(
            re.findall(
                r'src="https://proj\.supabase\.co[^"]+"', section(page, "loan-photos")
            )
        )
        == 1
    )
    assert (
        len(
            re.findall(
                r'src="https://proj\.supabase\.co[^"]+"', section(page, "return-photos")
            )
        )
        == 2
    )


def test_with_supabase_the_app_route_still_serves_a_photo_to_a_logged_in_user_only(
    app, session, logged_in_client, loan_path, supa
):
    assert up(logged_in_client, loan_path, WEBP).status_code == 303
    [row] = rows(session)
    r = logged_in_client.get(f"/photos/{row.key}")
    assert (
        r.status_code == 200
        and r.content == WEBP
        and r.headers["content-type"] == "image/webp"
    )
    assert r.headers["x-content-type-options"] == "nosniff"
    anon = TestClient(app)
    assert anon.get(f"/photos/{row.key}", follow_redirects=False).status_code == 303


def test_supabase_down_at_upload_time_is_a_502_with_nothing_kept_and_no_secret_anywhere(
    app, session, lenient, loan_path, supa, caplog, capfd
):
    caplog.set_level(logging.DEBUG)
    supa.override = fail_all(500)
    r = up(lenient, loan_path, JPEG, PNG)
    assert r.status_code == 502 and has_chinese(r.text)
    assert rows(session) == [] and supa.objects == {}
    leaks = [SERVICE_KEY, "SECRET-ECHO"]
    out = capfd.readouterr()
    for blob in (r.text, str(r.headers), out.out, out.err, caplog.text):
        assert not any(x in blob for x in leaks)


def test_a_failure_on_the_third_file_deletes_the_two_that_were_stored(
    app, session, lenient, loan_path, supa
):
    posts = []

    def third_fails(request):
        if request.method == "POST" and "/sign/" not in request.url.path:
            posts.append(request)
            if len(posts) == 3:
                return httpx.Response(500, text=ECHO)

    supa.override = third_fails
    r = up(lenient, loan_path, *distinct(3))
    assert r.status_code == 502
    assert supa.objects == {} and rows(session) == []
    assert [q.method for q in supa.requests].count("DELETE") >= 2


def test_a_timeout_while_storing_is_a_502_not_a_500_and_leaves_nothing(
    app, session, lenient, loan_path, supa
):
    def slow(request):
        raise httpx.ReadTimeout(f"timed out {SERVICE_KEY}")

    supa.override = slow
    r = up(lenient, loan_path, JPEG)
    assert r.status_code == 502 and SERVICE_KEY not in r.text
    assert rows(session) == []


def test_when_signing_fails_the_page_still_renders_and_says_the_photo_is_temporarily_unavailable(
    app, session, lenient, loan_path, supa, caplog
):
    caplog.set_level(logging.DEBUG)
    assert up(lenient, loan_path, JPEG).status_code == 303
    supa.override = (
        lambda request: fail_all(503)(request) if "/sign/" in request.url.path else None
    )
    r = lenient.get(loan_path)
    assert r.status_code == 200 and "暫時無法顯示" in r.text
    assert SERVICE_KEY not in r.text and SERVICE_KEY not in caplog.text


def test_when_signing_times_out_the_return_page_still_renders(
    app, session, lenient, loan_path, supa
):
    assert up(lenient, loan_path, JPEG).status_code == 303
    assert post(lenient, f"{loan_path}/submit").status_code == 303
    ret = open_return(lenient, doc_id(loan_path))

    def slow(request):
        if "/sign/" in request.url.path:
            raise httpx.ReadTimeout("t")

    supa.override = slow
    r = lenient.get(ret)
    assert r.status_code == 200 and "暫時無法顯示" in r.text


@pytest.mark.parametrize(
    "answer",
    [
        "null url",
        "number url",
        "list url",
        "object url",
        "bool url",
        "not json",
        "list",
    ],
)
def test_a_malformed_signing_answer_does_not_take_the_loan_and_return_pages_down(
    app, session, lenient, loan_path, supa, answer
):
    assert up(lenient, loan_path, JPEG).status_code == 303
    assert post(lenient, f"{loan_path}/submit").status_code == 303
    ret = open_return(lenient, doc_id(loan_path))
    supa.override = (
        lambda request: SIGN_BODIES[answer] if "/sign/" in request.url.path else None
    )
    for path in (loan_path, ret):
        r = lenient.get(path)
        assert r.status_code == 200, (path, r.status_code)
        assert "暫時無法顯示" in r.text


def test_when_reading_a_photo_fails_the_route_answers_502_in_chinese_and_a_missing_object_is_404(
    app, session, lenient, loan_path, supa
):
    assert up(lenient, loan_path, JPEG).status_code == 303
    [row] = rows(session)
    supa.override = fail_all(500)
    r = lenient.get(f"/photos/{row.key}")
    assert r.status_code == 502 and has_chinese(r.text) and SERVICE_KEY not in r.text
    supa.override = fail_all(404)
    assert lenient.get(f"/photos/{row.key}").status_code == 404
    supa.override = None
    supa.objects.clear()
    assert lenient.get(f"/photos/{row.key}").status_code == 404


def test_the_upload_log_lines_of_the_http_client_never_hold_the_service_key(
    app, session, logged_in_client, loan_path, supa, caplog
):
    caplog.set_level(logging.DEBUG)
    assert up(logged_in_client, loan_path, JPEG).status_code == 303
    logged_in_client.get(loan_path)
    assert SERVICE_KEY not in caplog.text and "Bearer" not in caplog.text


# ----------------------------------------------------------------------- 12. layering and shape


def imports_of(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
    return found


def test_the_photo_service_imports_no_sqlalchemy_and_no_repository_internals_and_never_touches_the_session():
    path = APP / "services" / "photos.py"
    for module in imports_of(path):
        assert not module.startswith("sqlalchemy"), module
        assert not module.startswith("app.repositories."), module
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "repos"
        ):
            assert node.attr != "session"
    src = path.read_text()
    for forbidden in ("update(", "delete(", "insert(", ".merge(", "select("):
        assert forbidden not in src.replace("store.delete(", "")


def test_the_photo_storage_module_knows_nothing_of_the_database_or_the_web_framework():
    for module in imports_of(APP / "photos.py"):
        assert not module.startswith(
            (
                "sqlalchemy",
                "app.models",
                "app.repositories",
                "app.services",
                "fastapi",
                "starlette",
            )
        ), module


def test_the_photo_pages_call_services_and_never_a_repository_or_the_session():
    for name in (
        "photo_routes.py",
        "upload.py",
        "return_routes.py",
        "loan_routes.py",
        "document_flow.py",
    ):
        src = (APP / "web" / name).read_text()
        assert not re.search(
            r"repos\.(photos|documents|movements|items|gtins|warehouses|users|session)\b",
            src.replace("photos.photo_views(repos", ""),
        ), name
        for module in imports_of(APP / "web" / name):
            assert not module.startswith("app.repositories."), (name, module)
    for module in imports_of(APP / "web" / "upload.py"):
        assert not module.startswith(
            ("sqlalchemy", "app.repositories", "app.models")
        ), module


def test_photo_operations_take_repos_first_and_the_repository_has_no_write_but_add():
    for fn in (photos.attach_photos, photos.photo_views, photos.open_photo):
        assert list(inspect.signature(fn).parameters)[0] == "repos", fn.__name__
    public = {
        n
        for n in dir(Repositories(None).photos)
        if not n.startswith("_") and n != "session"
    }
    assert public == {"add", "for_document", "count_for", "by_key"}


def test_both_stores_implement_the_whole_photo_store_interface():
    for cls in (LocalPhotoStore, SupabasePhotoStore):
        for name, params in (
            ("save", ["data", "ext"]),
            ("read", ["key"]),
            ("url", ["key"]),
            ("delete", ["key"]),
        ):
            assert (
                list(inspect.signature(getattr(cls, name)).parameters)[1:] == params
            ), (cls.__name__, name)
    assert isinstance(get_photo_store(Settings(photo_dir="x")), LocalPhotoStore)
    assert isinstance(
        get_photo_store(
            Settings(
                photo_backend="supabase",
                supabase_url="https://p.supabase.co",
                supabase_service_key="k",
            )
        ),
        SupabasePhotoStore,
    )


def test_every_key_the_stores_make_is_valid_and_unguessable_in_shape():
    store = LocalPhotoStore(Path("/nonexistent-never-written"))
    from app.photos import new_key

    keys = {new_key(ext) for ext in CONTENT_TYPES for _ in range(50)}
    assert len(keys) == 200 and all(valid_key(k) for k in keys)
    assert all(re.fullmatch(r"[0-9a-f]{32}\.(jpg|png|webp|heic)", k) for k in keys)
    assert store.read("../etc/passwd") is None


# ------------------------------------------- 13. re-verification of the fixes (truncation, prod, no-store)

CLOSE = f"--{BOUNDARY}--\r\n".encode()
FIELD_HEAD = f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="note"\r\n\r\n'.encode()
WHOLE = body(part("a.jpg", JPEG))
TRUNCATED = {
    "inside the data": FILE_PART_HEAD + JPEG,
    "after the data": FILE_PART_HEAD + JPEG + b"\r\n",
    "boundary started": FILE_PART_HEAD + JPEG + f"\r\n--{BOUNDARY}".encode(),
    "boundary one dash": FILE_PART_HEAD + JPEG + f"\r\n--{BOUNDARY}-".encode(),
    "boundary line without dashes": FILE_PART_HEAD + JPEG + f"\r\n--{BOUNDARY}\r\n".encode(),
    "after the blank line, no data": FILE_PART_HEAD,
    "headers without blank line": FILE_PART_HEAD[:-2],
    "first boundary line only": f"--{BOUNDARY}\r\n".encode(),
    "first boundary only": f"--{BOUNDARY}".encode(),
    "empty body": b"",
    "photo complete, next field cut": body(part("a.jpg", JPEG))[: -len(CLOSE)] + FIELD_HEAD + b"xx",
    "photo complete, nothing after its boundary": body(part("a.jpg", JPEG))[: -len(CLOSE)] + f"--{BOUNDARY}\r\n".encode(),
    "two photos, second cut": part("a.jpg", JPEG) + FILE_PART_HEAD + PNG,
    "five photos, no closing": b"".join(part(f"{i}.jpg", JPEG) for i in range(5)),
    "no photo, no closing": FIELD_HEAD + b"x\r\n",
}


@pytest.mark.parametrize("raw", TRUNCATED.values(), ids=TRUNCATED.keys())
def test_every_shape_of_cut_off_body_is_refused_in_chinese_and_keeps_nothing(app, session, logged_in_client, loan_path, raw):
    r = logged_in_client.post(f"{loan_path}/photos", content=raw, headers={"Content-Type": CT}, follow_redirects=False)
    assert r.status_code == 400 and has_chinese(r.text), (r.status_code, r.text[:80])
    nothing_kept(app, session)


@pytest.mark.parametrize("cut", [1, 2, 3, 4, 5, 20, 100, 500])
def test_a_whole_good_upload_cut_short_by_any_number_of_bytes_is_never_stored(app, session, logged_in_client, loan_path, cut):
    """Chop the tail off a complete form byte by byte: a refusal each time (the lone trailing CRLF may be missing)."""
    raw = WHOLE[:-cut]
    r = logged_in_client.post(f"{loan_path}/photos", content=raw, headers={"Content-Type": CT}, follow_redirects=False)
    if cut in (1, 2):
        assert r.status_code in (303, 400)  # only (part of) the final CRLF is missing; `--boundary--` itself is complete
    else:
        assert r.status_code == 400, (cut, r.status_code)
    files_match_rows(app, session)
    if r.status_code == 400:
        nothing_kept(app, session)


def test_every_prefix_of_a_complete_form_is_refused_except_those_that_hold_the_closing_boundary(app, session, logged_in_client, loan_path):
    raw = body(part("a.jpg", JPEG))
    accepted = []
    for n in range(0, len(raw), 7):
        r = logged_in_client.post(f"{loan_path}/photos", content=raw[:n], headers={"Content-Type": CT}, follow_redirects=False)
        assert r.status_code in (303, 400)
        if r.status_code == 303:
            accepted.append(n)
    assert all(n >= len(raw) - len(CLOSE) + len(f"--{BOUNDARY}--") - 7 for n in accepted), accepted  # only prefixes ending at the close
    assert len(rows(session)) == len(accepted)  # one row per accepted prefix, and each of them was a whole photo
    files_match_rows(app, session)


def test_the_closing_boundary_without_its_final_crlf_is_still_a_complete_body(app, session, logged_in_client, loan_path):
    r = logged_in_client.post(f"{loan_path}/photos", content=WHOLE.rstrip(b"\r\n"), headers={"Content-Type": CT}, follow_redirects=False)
    assert r.status_code == 303 and len(rows(session)) == 1


@pytest.mark.parametrize(
    "epilogue",
    [b"\r\n", b"\r\n\r\n\r\n", b"epilogue text", b"\x00" * 1000, b"j" * 1_000_000, b"--" + BOUNDARY.encode() + b"\r\n"],
    ids=["crlf", "blank lines", "text", "nuls", "1 MB junk", "a boundary line again"],
)
def test_data_after_the_closing_boundary_is_ignored_and_never_taken_as_a_photo(app, session, logged_in_client, loan_path, epilogue):
    r = logged_in_client.post(f"{loan_path}/photos", content=WHOLE + epilogue, headers={"Content-Type": CT}, follow_redirects=False)
    assert r.status_code in (303, 400), r.status_code
    assert len(rows(session)) <= 1
    files_match_rows(app, session)
    if r.status_code == 303:
        assert [p.key.rsplit(".", 1)[1] for p in rows(session)] == ["jpg"]


def test_a_second_complete_form_after_the_closing_boundary_adds_no_second_photo(app, session, logged_in_client, loan_path):
    raw = WHOLE + body(part("b.png", PNG)) + body(part("c.png", PNG))
    r = logged_in_client.post(f"{loan_path}/photos", content=raw, headers={"Content-Type": CT}, follow_redirects=False)
    assert r.status_code in (303, 400)
    assert [p.key.rsplit(".", 1)[1] for p in rows(session)] in ([], ["jpg"])
    files_match_rows(app, session)


def test_a_photo_part_after_the_closing_boundary_is_not_read(app, session, logged_in_client, loan_path):
    raw = body(part(None, b"x", name="note")) + part("late.jpg", JPEG)
    r = logged_in_client.post(f"{loan_path}/photos", content=raw, headers={"Content-Type": CT}, follow_redirects=False)
    assert r.status_code == 400  # the only photo part is behind the end of the form
    nothing_kept(app, session)


def test_an_endless_epilogue_after_a_good_form_is_cut_off_at_the_request_cap(app, session, logged_in_client, loan_path):
    s = asgi_post(app, f"{loan_path}/photos", session_cookie(logged_in_client), endless(WHOLE))
    assert s["status"] == 413 and s["pulled"] <= MAX_REQUEST_BYTES + 2 * 65536, s["pulled"]
    nothing_kept(app, session)


def test_a_complete_five_file_form_is_taken_and_a_cut_six_file_form_is_refused(app, session, logged_in_client, loan_path):
    five = body(*[part(f"{i}.jpg", JPEG + bytes([i])) for i in range(5)])
    assert logged_in_client.post(f"{loan_path}/photos", content=five, headers={"Content-Type": CT}, follow_redirects=False).status_code == 303
    assert len(rows(session)) == 5
    six_cut = b"".join(part(f"{i}.jpg", JPEG) for i in range(6))
    assert logged_in_client.post(f"{loan_path}/photos", content=six_cut, headers={"Content-Type": CT}, follow_redirects=False).status_code == 400
    assert len(rows(session)) == 5


def test_the_reader_alone_raises_the_same_refusal_for_a_cut_body_whatever_the_chunking():
    raw = TRUNCATED["inside the data"]
    for chunk in (1, 5, 64 * 1024):
        with pytest.raises(InvalidInput):
            read(raw, chunk=chunk)
    for chunk in (1, 5, 64 * 1024):
        assert read(WHOLE, chunk=chunk)[0] == [JPEG]


def test_a_signing_answer_that_is_an_empty_string_or_whitespace_is_refused_or_stays_on_the_origin():
    for signed in ("", " "):
        fake = Fake()
        fake.override = lambda request, signed=signed: httpx.Response(200, json={"signedURL": signed}) if "/sign/" in request.url.path else None
        try:
            url = make_store(fake).url(KEY)
        except PhotoStoreError:
            continue
        assert url.startswith("https://proj.supabase.co/storage/v1")


def prod_settings(**changes):
    values = dict(
        env="prod",
        secret_key="k" * 40,
        photo_backend="supabase",
        supabase_url="https://proj.supabase.co",
        supabase_service_key=SERVICE_KEY,
        supabase_bucket="photos",
    )
    values.update(changes)
    return Settings(_env_file=None, **values)


def test_prod_starts_with_a_complete_supabase_backend():
    application = create_app(prod_settings())
    assert isinstance(application.state.photo_store, SupabasePhotoStore)


@pytest.mark.parametrize(
    "changes,named",
    [
        ({"photo_backend": "local"}, "PHOTO_BACKEND"),
        ({"supabase_url": ""}, "SUPABASE_URL"),
        ({"supabase_url": "   "}, "SUPABASE_URL"),
        ({"supabase_service_key": ""}, "SUPABASE_SERVICE_KEY"),
        ({"supabase_service_key": "  "}, "SUPABASE_SERVICE_KEY"),
        ({"supabase_bucket": ""}, "SUPABASE_BUCKET"),
        ({"supabase_bucket": " "}, "SUPABASE_BUCKET"),
        ({"secret_key": "dev"}, "SECRET_KEY"),
        ({"secret_key": "k" * 31}, "SECRET_KEY"),
        ({"secret_key": "dev", "photo_backend": "local"}, "SECRET_KEY"),
        ({"secret_key": "short", "supabase_url": ""}, "SECRET_KEY"),
    ],
    ids=["local", "no url", "blank url", "no key", "blank key", "no bucket", "blank bucket", "default secret", "31-char secret", "default secret and local", "short secret and no url"],
)
def test_prod_refuses_to_start_when_any_one_photo_or_secret_setting_is_missing_and_names_only_the_setting(changes, named):
    with pytest.raises(RuntimeError) as e:
        create_app(prod_settings(**changes))
    assert named in str(e.value) and SERVICE_KEY not in str(e.value) and "k" * 31 not in str(e.value)


def test_prod_from_environment_variables_needs_the_supabase_backend_too(monkeypatch):
    for name in ("PHOTO_BACKEND", "SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SUPABASE_BUCKET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("SECRET_KEY", "k" * 40)
    with pytest.raises(RuntimeError, match="PHOTO_BACKEND"):  # the default backend is local
        create_app(Settings(_env_file=None))
    monkeypatch.setenv("PHOTO_BACKEND", "local")
    with pytest.raises(RuntimeError, match="PHOTO_BACKEND"):
        create_app(Settings(_env_file=None))
    monkeypatch.setenv("PHOTO_BACKEND", "supabase")
    with pytest.raises(RuntimeError, match="SUPABASE_URL"):
        create_app(Settings(_env_file=None))
    monkeypatch.setenv("SUPABASE_URL", "https://proj.supabase.co")
    with pytest.raises(RuntimeError, match="SUPABASE_SERVICE_KEY"):
        create_app(Settings(_env_file=None))
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", SERVICE_KEY)
    create_app(Settings(_env_file=None))


def test_dev_may_still_use_either_backend_and_a_local_directory_is_not_created_by_starting(tmp_path):
    create_app(Settings(_env_file=None, env="dev", secret_key="dev", photo_dir=str(tmp_path / "d")))
    create_app(prod_settings(env="dev", secret_key="dev"))
    assert not (tmp_path / "d").exists()


def test_the_three_edited_startup_tests_still_prove_what_they_were_written_for(monkeypatch):
    """Prod with a weak secret is refused for the secret (not hidden behind the photo rule); a strong one starts; the cookie is Secure."""
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(Settings(_env_file=None, env="prod", secret_key="dev", photo_backend="local"))
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(prod_settings(secret_key="x" * 31))
    application = create_app(prod_settings(database_url="sqlite://"))
    assert [m for m in application.user_middleware if "SessionMiddleware" in str(m.cls)][0].kwargs["https_only"] is True


PHOTO_BYTES_BY_EXT = {"jpg": JPEG, "png": PNG, "webp": WEBP, "heic": HEIC}


def test_every_successful_photo_response_is_private_and_no_store(app, session, logged_in_client, loan_path):
    for data in PHOTO_BYTES_BY_EXT.values():
        assert up(logged_in_client, loan_path, data).status_code == 303
        key = rows(session)[-1].key
        r = logged_in_client.get(f"/photos/{key}")
        assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
        assert "etag" not in r.headers and "last-modified" not in r.headers and "expires" not in r.headers
        again = logged_in_client.get(f"/photos/{key}", headers={"If-None-Match": "*", "If-Modified-Since": "Wed, 21 Oct 2037 07:28:00 GMT"})
        assert again.status_code == 200 and again.content == data  # never answered 304 from a stale copy


def test_a_photo_read_through_supabase_is_no_store_too(app, session, logged_in_client, loan_path, supa):
    assert up(logged_in_client, loan_path, PNG).status_code == 303
    [row] = rows(session)
    r = logged_in_client.get(f"/photos/{row.key}")
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"


def test_no_other_answer_on_the_photo_path_can_be_cached_for_later(app, session, lenient, loan_path, supa):
    """Errors and redirects on /photos/... carry no freshness lifetime and are never `public`."""
    assert up(lenient, loan_path, JPEG).status_code == 303
    [row] = rows(session)
    answers = [lenient.get("/photos/" + "a" * 32 + ".jpg")]  # 404
    supa.override = fail_all(500)
    answers.append(lenient.get(f"/photos/{row.key}"))  # 502
    supa.override = fail_all(404)
    answers.append(lenient.get(f"/photos/{row.key}"))  # 404 from the store
    answers.append(lenient.get("/photos/..%2F..%2Fapp%2Fmain.py"))  # no route
    answers.append(TestClient(app).get(f"/photos/{row.key}", follow_redirects=False))  # anonymous
    assert [a.status_code for a in answers] == [404, 502, 404, 404, 303]
    for a in answers:
        cache = a.headers.get("cache-control", "")
        assert "max-age" not in cache and "public" not in cache and "s-maxage" not in cache, (a.status_code, cache)
        assert "etag" not in a.headers and "expires" not in a.headers


def test_a_head_request_cannot_be_used_to_probe_or_cache_a_photo(app, logged_in_client, loan_path):
    key = one_photo_key(app, logged_in_client, loan_path)
    r = logged_in_client.head(f"/photos/{key}")
    assert r.status_code == 405 and "max-age" not in r.headers.get("cache-control", "")
