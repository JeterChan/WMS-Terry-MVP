"""Ticket #10「學習證據與匯出」 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

Browse, press 「這裡不符合實際」 with a photo, download the xlsx from the nav bar and read it back.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket10_e2e.py`.
"""

import io
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import openpyxl
import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import (
    CO,
    USERNAME,
    _start_server,
    _stop,
    login,
    make_tray,
    nav,
    open_loan,
    loan_opened,
    scan,
    submit_document,
    upload_master,
    GTIN,
)
from test_ticket09_e2e import as_file, choose_and_upload, draw, watch_dialogs

pytestmark = pytest.mark.e2e


@pytest.fixture
def evidence_server(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOTO_DIR", str(tmp_path / "photos"))
    monkeypatch.delenv("PHOTO_BACKEND", raising=False)
    base, proc = _start_server(tmp_path)
    try:
        yield base
    finally:
        _stop(proc)


def rows(wb, name):
    data = list(wb[name].iter_rows(values_only=True))
    return [dict(zip(data[0], r)) for r in data[1:]]


def test_browse_report_with_a_photo_and_download_the_export(
    page: Page, evidence_server
):
    base = evidence_server
    login(page, base)
    nav(page, "品項")
    expect(page).to_have_url(base + "/items")

    page.get_by_role("link", name="這裡不符合實際").click()
    expect(page).to_have_url(re.compile(r"/feedback\?screen=%2Fitems$"))
    expect(page.locator("input[name=screen]")).to_have_value("/items")
    page.fill("textarea[name=text]", "品項我們其實用 Excel 管 <b>粗體</b> =1+1")
    png = draw(page, "image/png", "#c33")
    page.set_input_files(
        "input[type=file][name=photos]", as_file("現場.png", "image/png", png)
    )
    page.get_by_role("button", name="送出回報").click()
    expect(page.locator(".success")).to_contain_text("已收到")
    expect(page.locator("main b")).to_have_count(
        0
    )  # what was typed is text, never markup

    with page.expect_download() as download_info:
        nav(page, "匯出")
    download = download_info.value
    assert re.fullmatch(r"poc-export-\d{8}\.xlsx", download.suggested_filename)
    wb = openpyxl.load_workbook(io.BytesIO(open(download.path(), "rb").read()))
    assert wb.sheetnames == [
        "movements",
        "documents",
        "document_lines",
        "items",
        "gtin_bindings",
        "photos",
        "activity_log",
        "feedback",
    ]
    [fb] = rows(wb, "feedback")
    assert fb["screen"] == "/items" and fb["user_id_username"] == USERNAME
    assert fb["text"] == "品項我們其實用 Excel 管 <b>粗體</b> =1+1"
    assert re.fullmatch(r"[0-9a-f]{32}\.png", fb["photo_key"])
    assert all(c.data_type != "f" for ws in wb for row in ws.iter_rows() for c in row)

    paths = [
        (r["method"], r["path"], r["status_code"]) for r in rows(wb, "activity_log")
    ]
    assert ("GET", "/items", 200) in paths and ("POST", "/feedback", 303) in paths
    assert not [p for _, p, _ in paths if p.startswith(("/static", "/photos"))]


# ====================================================================================================
# Independent verification (tests/verification counterpart in a real browser)
# ====================================================================================================

TAIPEI = timezone(timedelta(hours=8))
SHEET_NAMES = [
    "movements",
    "documents",
    "document_lines",
    "items",
    "gtin_bindings",
    "photos",
    "activity_log",
    "feedback",
]
WORKING_PAGES = [
    "/",
    "/inbound",
    "/baseline",
    "/loans",
    "/returns",
    "/items",
    "/warehouses",
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """(base url, tmp dir holding e2e.db and photos/): an empty migrated database and a private photo directory."""
    monkeypatch.setenv("PHOTO_DIR", str(tmp_path / "photos"))
    monkeypatch.delenv("PHOTO_BACKEND", raising=False)
    base, proc = _start_server(tmp_path)
    try:
        yield base, tmp_path
    finally:
        _stop(proc)


def download_export(page: Page):
    """Press 匯出 in the nav; return (suggested file name, opened workbook, raw bytes)."""
    with page.expect_download() as info:
        nav(page, "匯出")
    download = info.value
    data = open(download.path(), "rb").read()
    return download.suggested_filename, openpyxl.load_workbook(io.BytesIO(data)), data


def sheet_rows(wb, name):
    data = list(wb[name].iter_rows(values_only=True))
    return [dict(zip(data[0], r)) for r in data[1:]]


def db_rows(tmp_path, sql):
    con = sqlite3.connect(tmp_path / "e2e.db")
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def photo_files(tmp_path):
    d = tmp_path / "photos"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_the_button_sits_bottom_right_on_every_page_and_opens_the_form_for_that_page(
    page: Page, env
):
    base, _ = env
    login(page, base)
    for path in WORKING_PAGES:
        page.goto(base + path)
        button = page.get_by_role("link", name="這裡不符合實際")
        expect(button).to_be_visible()
        box = button.bounding_box()
        view = page.viewport_size
        assert (
            view["width"] - (box["x"] + box["width"]) < 60
            and view["height"] - (box["y"] + box["height"]) < 60
        ), (path, box)
        assert (
            page.evaluate(
                "document.querySelector('.feedback-button') && getComputedStyle(document.querySelector('.feedback-button')).position"
            )
            == "fixed"
        )
        button.click()
        expect(page).to_have_url(re.compile(r"/feedback\?screen="))
        expect(page.locator("input[name=screen]")).to_have_value(path)
        expect(page.locator("main code")).to_have_text(path)
        page.get_by_role("link", name="取消").click()
        expect(page).to_have_url(base + path)


def test_the_button_stays_bottom_right_after_scrolling_a_long_page_and_on_a_phone_screen(
    page: Page, env
):
    base, _ = env
    login(page, base)
    page.set_viewport_size({"width": 375, "height": 640})
    page.goto(base + "/items")
    page.evaluate("document.body.style.minHeight = '4000px'")
    page.mouse.wheel(0, 3000)
    page.wait_for_timeout(300)
    box = page.get_by_role("link", name="這裡不符合實際").bounding_box()
    assert (
        0 <= box["x"]
        and box["x"] + box["width"] <= 375
        and 0 <= box["y"]
        and box["y"] + box["height"] <= 640
    )


def test_a_report_with_formula_markup_and_a_photo_double_clicked_is_kept_once_and_exported_safely(
    page: Page, env
):
    base, tmp = env
    dialogs = watch_dialogs(page)
    login(page, base)
    page.goto(base + "/loans")
    page.get_by_role("link", name="這裡不符合實際").click()
    text = "=cmd|' /C calc'!A0 <img src=x onerror=alert(1)> \"><script>alert(2)</script> 換行\n第二行"
    page.fill("textarea[name=text]", text)
    png = draw(page, "image/png", "#36c")
    page.set_input_files(
        "input[type=file][name=photos]", as_file("現場.png", "image/png", png)
    )
    page.get_by_role("button", name="送出回報").dblclick()
    expect(page.locator(".success")).to_contain_text("已收到")
    page.wait_for_timeout(500)
    expect(page.locator("main img")).to_have_count(0)
    expect(page.locator("main script")).to_have_count(0)
    page.get_by_role("link", name="回到原畫面").click()
    expect(page).to_have_url(base + "/loans")
    assert dialogs == []
    assert len(photo_files(tmp)) == 1  # the double click stored one file
    assert db_rows(tmp, "select count(*) from feedback") == [(1,)]
    name, wb, data = download_export(page)
    assert re.fullmatch(r"poc-export-\d{8}\.xlsx", name)
    [fb] = sheet_rows(wb, "feedback")
    assert fb["screen"] == "/loans" and fb["user_id_username"] == USERNAME
    assert fb["text"] == "'" + text and fb["photo_key"] == photo_files(tmp)[0]
    assert all(c.data_type != "f" for ws in wb for row in ws.iter_rows() for c in row)
    served = page.request.get(base + "/photos/" + fb["photo_key"])
    assert (
        served.status == 200
        and served.headers["content-type"] == "image/png"
        and served.body() == png
    )


def test_the_form_in_a_browser_refuses_blank_too_long_and_non_image_reports_in_chinese(
    page: Page, env
):
    base, tmp = env
    dialogs = watch_dialogs(page)
    login(page, base)
    page.goto(base + "/feedback?screen=/items")
    textarea = page.locator("textarea[name=text]")
    assert (
        textarea.get_attribute("maxlength") == "1000"
        and textarea.get_attribute("required") is not None
    )
    assert (
        page.locator("input[type=file][name=photos]").get_attribute("multiple") is None
    )  # one photo only
    page.get_by_role("button", name="送出回報").click()
    expect(page).to_have_url(
        re.compile(r"/feedback\?screen=/items$|/feedback\?screen=%2Fitems$")
    )  # held back by the browser
    assert textarea.evaluate("el => el.validity.valueMissing") is True
    page.fill("textarea[name=text]", "   ")
    with page.expect_navigation():
        page.get_by_role("button", name="送出回報").click()
    expect(page.locator(".error")).to_contain_text("請填寫")
    expect(page.locator("input[name=screen]")).to_have_value("/items")
    page.fill("textarea[name=text]", "字" * 1001)
    assert (
        len(textarea.input_value()) == 1000
    )  # the browser itself stops the 1001st character
    page.fill("textarea[name=text]", "字" * 1000)
    page.set_input_files(
        "input[type=file][name=photos]",
        as_file("假的.png", "image/png", b"<html><script>alert(1)</script></html>"),
    )
    with page.expect_navigation():
        page.get_by_role("button", name="送出回報").click()
    expect(page.locator(".error")).to_contain_text("照片")
    assert (
        db_rows(tmp, "select count(*) from feedback") == [(0,)]
        and photo_files(tmp) == []
        and dialogs == []
    )
    page.fill("textarea[name=text]", "字" * 1000)
    page.set_input_files("input[type=file][name=photos]", [])
    with page.expect_navigation():
        page.get_by_role("button", name="送出回報").click()
    expect(page.locator(".success")).to_contain_text("已收到")
    assert db_rows(tmp, "select length(text) from feedback") == [(1000,)]


def test_browsing_is_logged_in_taiwan_time_without_static_files_photos_or_secrets(
    page: Page, env
):
    base, tmp = env
    login(page, base)
    before = datetime.now(TAIPEI).replace(tzinfo=None) - timedelta(seconds=5)
    for path in (
        "/items",
        "/items?q=SECRET-QUERY&token=SECRET-TOKEN",
        "/no-such-page",
        "/loans",
        "/warehouses/沒有這個倉",
    ):
        page.goto(base + path)
    page.goto(base + "/feedback?screen=/loans")
    page.fill("textarea[name=text]", "SECRET-BODY")
    png = draw(page, "image/png", "#c33")
    page.set_input_files(
        "input[type=file][name=photos]", as_file("SECRET-NAME.png", "image/png", png)
    )
    with page.expect_navigation():
        page.get_by_role("button", name="送出回報").click()
    key = photo_files(tmp)[0]
    page.request.get(base + "/photos/" + key)  # opening the photo is not logged
    after = datetime.now(TAIPEI).replace(tzinfo=None) + timedelta(seconds=5)
    name, wb, data = download_export(page)
    log = sheet_rows(wb, "activity_log")
    seen = [(r["method"], r["path"], r["status_code"]) for r in log]
    assert (
        ("GET", "/items", 200) in seen
        and ("GET", "/no-such-page", 404) in seen
        and ("GET", "/warehouses/沒有這個倉", 404) in seen
    )
    assert ("POST", "/feedback", 303) in seen and ("GET", "/feedback", 200) in seen
    assert (
        seen.count(("GET", "/items", 200)) == 2
    )  # with and without the query: the same path twice
    assert not [p for _, p, _ in seen if p.startswith(("/static", "/photos"))]
    assert all(r["user_id_username"] == USERNAME for r in log)
    assert all(before <= r["at"] <= after for r in log), [
        (r["at"], before, after) for r in log if not before <= r["at"] <= after
    ]
    ids = [r["id"] for r in log]
    assert ids == sorted(ids) and [r["at"] for r in log] == sorted(r["at"] for r in log)
    raw = "".join(raw_text for raw_text in [repr(log)])
    assert "SECRET" not in raw and key not in raw
    # the stored UTC value is 8 hours before what the sheet shows
    [(utc,)] = db_rows(tmp, "select at from activity_log where path = '/no-such-page'")
    shown = next(r["at"] for r in log if r["path"] == "/no-such-page")
    assert abs(datetime.fromisoformat(utc) + timedelta(hours=8) - shown) < timedelta(
        seconds=1
    )  # the sheet keeps milliseconds


def test_the_file_name_and_every_sheet_follow_taiwan_time_not_server_or_browser_time(
    page: Page, env
):
    base, tmp = env
    login(page, base)
    page.goto(base + "/feedback?screen=/")
    page.fill("textarea[name=text]", "跨日")
    with page.expect_navigation():
        page.get_by_role("button", name="送出回報").click()
    # a report made at 23:30 Taiwan time on the 31st is shown as such, whatever the server clock says
    con = sqlite3.connect(tmp / "e2e.db")
    con.execute("update feedback set at = '2026-12-31 15:30:00.000000'")
    con.commit()
    con.close()
    name, wb, _ = download_export(page)
    assert name in {
        f"poc-export-{d:%Y%m%d}.xlsx"
        for d in (datetime.now(TAIPEI), datetime.now(TAIPEI) - timedelta(seconds=30))
    }
    assert sheet_rows(wb, "feedback")[0]["at"] == datetime(2026, 12, 31, 23, 30, 0)
    assert wb.sheetnames == SHEET_NAMES
    headers = {n: [c.value for c in wb[n][1]] for n in SHEET_NAMES}
    assert headers["feedback"] == [
        "id",
        "user_id",
        "user_id_username",
        "at",
        "screen",
        "text",
        "photo_key",
    ]
    assert headers["activity_log"] == [
        "id",
        "user_id",
        "user_id_username",
        "at",
        "method",
        "path",
        "status_code",
    ]


def test_the_export_and_the_report_form_need_a_login_in_a_browser(page: Page, env):
    base, _ = env
    downloads = []
    page.on("download", lambda d: downloads.append(d))
    page.goto(base + "/export")
    expect(page).to_have_url(base + "/login")
    page.goto(base + "/feedback?screen=/items")
    expect(page).to_have_url(base + "/login")
    login(page, base)
    page.locator("nav").get_by_role("button", name="登出").click()
    expect(page).to_have_url(base + "/login")
    page.goto(base + "/export")
    expect(page).to_have_url(base + "/login")
    page.go_back()
    page.go_back()
    page.wait_for_timeout(300)
    assert downloads == []
    expect(page.get_by_role("link", name="這裡不符合實際")).to_have_count(0)


def test_a_loan_journey_leaves_ordered_timestamps_log_entries_and_a_photo_row_in_the_export(
    page: Page, env
):
    base, tmp = env
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S1", lots=("25M145", "25M145"))
    open_loan(page, base, "S1", CO, "林口長庚")
    loan_opened(page, base)
    loan_path = page.url.removeprefix(base)
    page.wait_for_timeout(1100)
    scan(
        page, f"(01){GTIN}(11)260204(10)25M145"
    )  # a rescan of a prefilled piece: confirms
    page.wait_for_timeout(1100)
    scan(page, f"(01){GTIN}(11)260204(10)NEW9")  # a new lot
    png = draw(page, "image/png", "#393")
    choose_and_upload(page, as_file("整盤.png", "image/png", png))
    page.get_by_role("link", name="這裡不符合實際").click()
    expect(page.locator("input[name=screen]")).to_have_value(loan_path)
    page.get_by_role("link", name="取消").click()
    page.wait_for_timeout(1100)
    submit_document(page)
    name, wb, _ = download_export(page)

    [loan] = [d for d in sheet_rows(wb, "documents") if d["kind"] == "loan"]
    lines = [
        ln for ln in sheet_rows(wb, "document_lines") if ln["document_id"] == loan["id"]
    ]
    scanned = [ln for ln in lines if ln["source"] == "scan"]
    assert (
        scanned
        and loan["created_at"]
        < min(ln["created_at"] for ln in scanned)
        < loan["submitted_at"]
    )
    assert (
        loan["created_by_username"] == USERNAME
        and loan["tray_no"] == "S1"
        and loan["status"] == "submitted"
    )
    posts = [
        (r["path"].rsplit("/", 1)[-1], r["status_code"], r["at"])
        for r in sheet_rows(wb, "activity_log")
        if r["method"] == "POST" and r["path"].startswith(loan_path)
    ]
    assert [(a, b) for a, b, _ in posts] == [
        ("scan", 303),
        ("scan", 303),
        ("photos", 303),
        ("submit", 303),
    ]
    stamps = [t for *_, t in posts]
    assert stamps == sorted(stamps) and stamps[1] - stamps[0] >= timedelta(seconds=1)
    [photo] = sheet_rows(wb, "photos")
    assert (
        photo["document_id"] == loan["id"]
        and photo["uploaded_by_username"] == USERNAME
        and photo["key"] in photo_files(tmp)
    )
    assert not [
        r for r in sheet_rows(wb, "activity_log") if r["path"].startswith("/photos")
    ]
    moves = [m for m in sheet_rows(wb, "movements") if m["document_id"] == loan["id"]]
    assert moves and all(m["to_wh"] == "林口長庚" or m["to_wh"] == CO for m in moves)
    assert all(m["created_at"] >= loan["created_at"] for m in moves)
    assert (
        sheet_rows(wb, "items")
        and sheet_rows(wb, "gtin_bindings")[0]["bound_by_username"] == USERNAME
    )
    assert "users" not in wb.sheetnames


def test_a_report_with_an_xml_noncharacter_does_not_make_the_download_unreadable(
    page: Page, env
):
    base, _ = env
    login(page, base)
    page.goto(base + "/feedback?screen=/")
    page.fill("textarea[name=text]", "價格￿表")
    with page.expect_navigation():
        page.get_by_role("button", name="送出回報").click()
    _, wb, _ = download_export(
        page
    )  # the open raises when the sheet is not well-formed XML
    assert wb.sheetnames == SHEET_NAMES


def test_a_dead_link_page_still_offers_the_report_button(page: Page, env):
    base, _ = env
    login(page, base)
    response = page.goto(base + "/warehouses/沒有這個倉")
    assert response.status == 404
    expect(page.get_by_role("link", name="這裡不符合實際")).to_be_visible()
