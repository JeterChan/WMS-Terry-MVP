# ruff: noqa: F811
"""Ticket #9「照片」 in a real browser: photos on a loan, the return page beside it, the photo in its own URL.

Reuses the live-server helpers of the #6 and #8 end-to-end tests, but starts its own server so that the photo
directory is a pytest `tmp_path` (the default `photos/` would be written into the repository).
Images are drawn by Chromium itself (canvas), so the browser decodes real JPEG, PNG and WebP files.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket09_e2e.py`.
"""

import base64
import re

import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import (  # noqa: F401  (the helpers and fixtures are shared)
    CO,
    _start_server,
    _stop,
    login,
    loan_opened,
    make_tray,
    nav,
    open_loan,
    submit_document,
    table_rows,
    upload_master,
)
from test_ticket08_e2e import HOSPITAL, create_return_for

pytestmark = pytest.mark.e2e

CAP = 10 * 1024 * 1024


@pytest.fixture
def photo_server(tmp_path, monkeypatch):
    """(base url, photo directory): an empty database and a photo directory under tmp_path."""
    photo_dir = tmp_path / "photos"
    monkeypatch.setenv("PHOTO_DIR", str(photo_dir))
    monkeypatch.delenv("PHOTO_BACKEND", raising=False)
    base, proc = _start_server(tmp_path)
    try:
        yield base, photo_dir
    finally:
        _stop(proc)


# ----------------------------------------------------------------- helpers


def draw(page: Page, fmt: str, color: str) -> bytes:
    """A small real image of the given type ('image/png', 'image/jpeg', 'image/webp'), drawn by the browser."""
    data = page.evaluate(
        """([fmt, color]) => {
            const c = document.createElement('canvas'); c.width = 48; c.height = 32;
            const x = c.getContext('2d'); x.fillStyle = color; x.fillRect(0, 0, 48, 32);
            x.fillStyle = '#fff'; x.fillRect(4, 4, 8, 8);
            return c.toDataURL(fmt, 0.9).split(',')[1];
        }""",
        [fmt, color],
    )
    return base64.b64decode(data)


def as_file(name: str, mime: str, data: bytes) -> dict:
    return {"name": name, "mimeType": mime, "buffer": data}


def choose_and_upload(page: Page, *files: dict):
    page.set_input_files("input[type=file][name=photos]", list(files))
    with page.expect_navigation():
        page.get_by_role("button", name="上傳照片").click()


def hrefs(page: Page, section_id: str) -> list[str]:
    return page.locator(f"#{section_id} a").evaluate_all(
        "els => els.map(e => e.getAttribute('href'))"
    )


def wait_images_loaded(page: Page, section_id: str, count: int):
    """`count` images in the section, every one decoded by the browser (naturalWidth > 0)."""
    expect(page.locator(f"#{section_id} img")).to_have_count(count)
    for img in page.locator(f"#{section_id} img").all():
        img.scroll_into_view_if_needed()
    page.wait_for_function(
        """(sel) => { const a = [...document.querySelectorAll(sel + ' img')];
                      return a.length > 0 && a.every(i => i.complete && i.naturalWidth > 0); }""",
        arg=f"#{section_id}",
        timeout=15000,
    )


def ship_with_photos(
    page: Page, base: str, tray_no: str, files: list[dict], to: str = HOSPITAL
):
    open_loan(page, base, tray_no, CO, to)
    loan_opened(page, base)
    if files:
        choose_and_upload(page, *files)
    submit_document(page)
    return page.url


def watch_dialogs(page: Page) -> list[str]:
    """Collect (and dismiss) any alert/confirm/prompt: a script that ran would show up here."""
    seen: list[str] = []
    page.on("dialog", lambda d: (seen.append(d.message), d.dismiss()))
    return seen


def photo_files(photo_dir):
    return sorted(p.name for p in photo_dir.iterdir()) if photo_dir.exists() else []


def get_bytes(page: Page, base: str, href: str) -> bytes:
    r = page.request.get(base + href)
    assert r.status == 200, (href, r.status)
    return r.body()


# ----------------------------------------------------------------- tests


def test_photo_journey_loan_photos_return_photos_and_the_contents_side_by_side(
    page: Page, photo_server
):
    base, photo_dir = photo_server
    page.set_viewport_size({"width": 1440, "height": 900})
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("LOTA", "LOTA", "LOTB"))
    loan_photo_1 = draw(page, "image/jpeg", "#c0392b")
    loan_photo_2 = draw(page, "image/png", "#2980b9")
    return_photo_1 = draw(page, "image/webp", "#27ae60")
    return_photo_2 = draw(page, "image/png", "#8e44ad")

    # --- the loan page: no photo yet, an upload box, optional (nothing is required to submit)
    open_loan(page, base, "S-01", CO, HOSPITAL)
    loan_opened(page, base)
    loan_url = page.url
    expect(page.get_by_role("heading", name="整盤照片")).to_be_visible()
    expect(page.locator("#loan-photos").get_by_text("沒有照片。")).to_be_visible()
    file_input = page.locator("#loan-photos input[type=file]")
    expect(file_input).to_have_attribute("multiple", "")
    expect(file_input).not_to_have_attribute(
        "required", "x"
    )  # (an empty choice is held back by the browser, below)
    assert photo_files(photo_dir) == []

    # pressing the upload button with nothing chosen is held back by the browser; nothing is sent
    page.get_by_role("button", name="上傳照片").click()
    expect(page).to_have_url(loan_url)
    expect(page.locator("input[name=photos]:invalid")).to_have_count(1)

    # --- two photos chosen at once through the file input
    choose_and_upload(
        page,
        as_file("正面.jpg", "image/jpeg", loan_photo_1),
        as_file("側面.png", "image/png", loan_photo_2),
    )
    expect(page).to_have_url(loan_url)
    wait_images_loaded(page, "loan-photos", 2)
    loan_hrefs = hrefs(page, "loan-photos")
    assert all(re.fullmatch(r"/photos/[0-9a-f]{32}\.(jpg|png)", h) for h in loan_hrefs)
    assert sorted(h.rsplit(".", 1)[1] for h in loan_hrefs) == ["jpg", "png"]
    assert len(photo_files(photo_dir)) == 2
    assert [get_bytes(page, base, h) for h in loan_hrefs] == [
        loan_photo_1,
        loan_photo_2,
    ]  # in upload order, unchanged
    expect(page.get_by_text("正面.jpg")).to_have_count(
        0
    )  # the client's file name is neither shown nor kept

    # a third photo in a second round keeps the first two
    choose_and_upload(page, as_file("三.jpg", "image/jpeg", loan_photo_1))
    wait_images_loaded(page, "loan-photos", 3)

    # --- submitting: the photos stay, the upload box is gone
    submit_document(page)
    wait_images_loaded(page, "loan-photos", 3)
    expect(page.locator("input[type=file]")).to_have_count(0)
    expect(page.get_by_role("button", name="上傳照片")).to_have_count(0)
    all_loan_hrefs = hrefs(page, "loan-photos")
    assert all_loan_hrefs[:2] == loan_hrefs

    # --- the return: loan photos | return photos | shipped contents, side by side
    create_return_for(page, base, "OUT-0001")
    return_url = page.url
    wait_images_loaded(page, "loan-photos", 3)
    assert hrefs(page, "loan-photos") == all_loan_hrefs
    expect(page.locator("#loan-photos").get_by_role("heading")).to_have_text(
        "借出照片（OUT-0001）"
    )
    expect(page.locator("#loan-photos input[type=file]")).to_have_count(
        0
    )  # the loan's photos are look-only
    expect(page.locator("#return-photos").get_by_text("沒有照片。")).to_be_visible()
    expect(page.locator("#return-photos input[type=file]")).to_have_count(1)
    rows = table_rows(page)
    assert [r[:6] for r in rows] == [
        ["A1001", "脊椎椎弓根螺釘", "LOTA", "2026-02-04", "", "2"],
        ["A1001", "脊椎椎弓根螺釘", "LOTB", "2026-02-04", "", "1"],
    ]

    choose_and_upload(
        page,
        as_file("退回1.webp", "image/webp", return_photo_1),
        as_file("退回2.png", "image/png", return_photo_2),
    )
    expect(page).to_have_url(return_url)
    wait_images_loaded(page, "return-photos", 2)
    wait_images_loaded(page, "loan-photos", 3)
    return_hrefs = hrefs(page, "return-photos")
    assert not set(return_hrefs) & set(all_loan_hrefs)
    assert [get_bytes(page, base, h) for h in return_hrefs] == [
        return_photo_1,
        return_photo_2,
    ]
    assert len(photo_files(photo_dir)) == 5

    # the three blocks are laid out in a row, left to right, not stacked and not overlapping
    blocks = page.locator(".compare > div")
    expect(blocks).to_have_count(3)
    boxes = [blocks.nth(i).bounding_box() for i in range(3)]
    assert [b is not None for b in boxes] == [True] * 3
    for left, right in zip(boxes, boxes[1:]):
        assert left["x"] + left["width"] <= right["x"] + 1, (left, right)
        assert abs(left["y"] - right["y"]) < 4, (left, right)
    assert blocks.nth(0).locator("#loan-photos").count() == 1
    assert blocks.nth(1).locator("#return-photos").count() == 1
    assert blocks.nth(2).locator("table").count() == 1
    assert boxes[2]["x"] + boxes[2]["width"] <= 1440 + 1  # nothing runs off the page

    # --- a photo opens in its own URL, as the image it is
    link = page.locator("#loan-photos a").first
    with page.context.expect_page() as popup:
        link.click()
    photo_page = popup.value
    photo_page.wait_for_load_state()
    assert re.fullmatch(re.escape(base) + r"/photos/[0-9a-f]{32}\.jpg", photo_page.url)
    assert photo_page.evaluate("document.contentType") == "image/jpeg"
    assert (
        photo_page.evaluate(
            "document.images.length > 0 && document.images[0].naturalWidth"
        )
        == 48
    )
    photo_page.close()
    r = page.request.get(base + all_loan_hrefs[1])
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "private, no-store"

    # a visitor who is not logged in gets the login page instead of the photo
    visitor = page.context.browser.new_context()
    try:
        vp = visitor.new_page()
        vp.goto(base + all_loan_hrefs[0])
        expect(vp).to_have_url(base + "/login")
        assert vp.request.get(base + all_loan_hrefs[0], max_redirects=0).status == 303
    finally:
        visitor.close()

    # --- submit the return: photos stay, the box is gone, the replenishment list is offered
    page.goto(return_url)
    submit_document(page)
    wait_images_loaded(page, "loan-photos", 3)
    wait_images_loaded(page, "return-photos", 2)
    expect(page.locator("input[type=file]")).to_have_count(0)
    expect(page.get_by_role("button", name="上傳照片")).to_have_count(0)
    expect(page.get_by_role("link", name="補貨清單")).to_be_visible()
    # a late upload straight to the server is refused
    late = page.request.post(
        return_url + "/photos",
        headers={"Origin": base},
        multipart={"photos": as_file("late.png", "image/png", return_photo_2)},
        max_redirects=0,
    )
    assert late.status == 409
    assert len(photo_files(photo_dir)) == 5 and len(hrefs(page, "return-photos")) == 2
    # ... and so is one to the submitted loan
    late = page.request.post(
        loan_url + "/photos",
        headers={"Origin": base},
        multipart={"photos": as_file("late.png", "image/png", return_photo_2)},
        max_redirects=0,
    )
    assert late.status == 409
    assert len(photo_files(photo_dir)) == 5

    # --- logging out closes the photos too
    # the browser has just shown the photo in its own tab; after logging out it must ask the server again
    page.goto(base + all_loan_hrefs[0])
    assert page.evaluate("document.contentType") == "image/png" or page.evaluate("document.contentType") == "image/jpeg"
    page.goto(base + "/")
    page.get_by_role("button", name=re.compile("登出")).click()
    page.goto(base + all_loan_hrefs[0])
    expect(page).to_have_url(base + "/login")
    page.goto(loan_url)
    expect(page).to_have_url(base + "/login")
    assert page.evaluate("document.querySelectorAll('img').length") == 0  # nothing of the loan page is shown from a cache


def test_photos_are_optional_and_both_pages_say_so(page: Page, photo_server):
    base, photo_dir = photo_server
    page.set_viewport_size({"width": 1440, "height": 900})
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-02", lots=("LOTX",))
    ship_with_photos(page, base, "S-02", [])  # no photo at all
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()
    expect(page.locator("#loan-photos").get_by_text("沒有照片。")).to_be_visible()
    expect(page.locator("input[type=file]")).to_have_count(
        0
    )  # no photo after the submit, none needed

    create_return_for(page, base, "OUT-0001")
    expect(page.locator("#loan-photos").get_by_text("沒有照片。")).to_be_visible()
    expect(page.locator("#return-photos").get_by_text("沒有照片。")).to_be_visible()
    submit_document(page)  # a return without photos goes through too
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"RET-0001\s+已送出")
    )
    assert photo_files(photo_dir) == []


def test_refused_uploads_show_a_chinese_message_and_keep_nothing(
    page: Page, photo_server
):
    base, photo_dir = photo_server
    login(page, base)
    upload_master(page, base)
    dialogs = watch_dialogs(page)
    make_tray(page, base, "S-03", lots=("LOTX",))
    open_loan(page, base, "S-03", CO, HOSPITAL)
    loan_opened(page, base)
    good = draw(page, "image/png", "#16a085")

    # not an image, although named and typed like one
    choose_and_upload(
        page,
        as_file("fake.jpg", "image/jpeg", b"<html><script>alert(1)</script></html>"),
    )
    expect(page.locator(".error")).to_have_text("只能上傳 JPEG、PNG、WebP 或 HEIC 照片")
    # an SVG with script in it, named like a picture
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(1)</script></svg>'
    choose_and_upload(page, as_file("a.png", "image/png", svg))
    expect(page.locator(".error")).to_have_text("只能上傳 JPEG、PNG、WebP 或 HEIC 照片")
    # one bad file beside good ones: none is kept
    choose_and_upload(
        page,
        as_file("ok.png", "image/png", good),
        as_file("bad.png", "image/png", b"GIF89a-not-allowed"),
    )
    expect(page.locator(".error")).to_have_text("只能上傳 JPEG、PNG、WebP 或 HEIC 照片")
    # six files at once
    choose_and_upload(
        page, *[as_file(f"{i}.png", "image/png", good + bytes([i])) for i in range(6)]
    )
    expect(page.locator(".error")).to_have_text("一次最多上傳 5 張照片")
    assert photo_files(photo_dir) == []
    expect(page.locator("#loan-photos img")).to_have_count(0)
    # none of that script ever ran or was put on the page
    assert dialogs == []  # no script from those files ran

    # five files are fine, a sixth round of five would pass the 20-photo cap only at the fifth round
    for round_no in range(4):
        choose_and_upload(
            page,
            *[
                as_file(f"{round_no}{i}.png", "image/png", good + bytes([round_no, i]))
                for i in range(5)
            ],
        )
        expect(page.locator("#loan-photos li")).to_have_count(5 * (round_no + 1))
    choose_and_upload(page, as_file("21.png", "image/png", good + b"21"))
    expect(page.locator(".error")).to_have_text("每張單據最多 20 張照片")
    expect(page.locator("#loan-photos li")).to_have_count(20)
    assert len(photo_files(photo_dir)) == 20


def test_a_photo_over_10_mb_is_refused_with_its_message_and_exactly_10_mb_is_taken(
    page: Page, photo_server
):
    base, photo_dir = photo_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-04", lots=("LOTX",))
    open_loan(page, base, "S-04", CO, HOSPITAL)
    loan_opened(page, base)
    png = draw(page, "image/png", "#d35400")
    exactly = png + b"\x00" * (
        CAP - len(png)
    )  # a valid PNG with trailing padding, exactly 10 MB
    assert len(exactly) == CAP
    choose_and_upload(page, as_file("big.png", "image/png", exactly))
    wait_images_loaded(page, "loan-photos", 1)
    [name] = photo_files(photo_dir)
    assert (photo_dir / name).stat().st_size == CAP

    too_big = exactly + b"\x00"
    page.set_input_files(
        "input[type=file][name=photos]", [as_file("toobig.png", "image/png", too_big)]
    )
    page.get_by_role("button", name="上傳照片").click()
    # the server stops reading at the cap and answers 413 with the message; the browser must still be able to show it
    expect(page.locator(".error")).to_have_text("照片不可超過 10 MB", timeout=20000)
    assert photo_files(photo_dir) == [name]
    expect(page.locator("#loan-photos li")).to_have_count(1)


def test_a_polyglot_photo_is_shown_only_as_an_image_and_runs_nothing(page: Page, photo_server):
    """A real JPEG with a script page glued on is accepted (the check is by magic bytes) but is never run."""
    base, photo_dir = photo_server
    dialogs = watch_dialogs(page)
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-05", lots=("LOTX",))
    open_loan(page, base, "S-05", CO, HOSPITAL)
    loan_opened(page, base)
    jpeg = draw(page, "image/jpeg", "#2c3e50")
    polyglot = jpeg + b"<html><body><script>alert('pwned')</script></body></html>"
    choose_and_upload(page, as_file("evil.html", "text/html", polyglot))
    wait_images_loaded(page, "loan-photos", 1)
    [href] = hrefs(page, "loan-photos")
    assert href.endswith(".jpg")
    page.goto(base + href)
    assert page.evaluate("document.contentType") == "image/jpeg"
    assert page.evaluate("document.querySelectorAll('script').length") == 0
    assert page.evaluate("document.images.length > 0 && document.images[0].naturalWidth") == 48
    assert get_bytes(page, base, href) == polyglot
    page.wait_for_timeout(300)
    assert dialogs == []
