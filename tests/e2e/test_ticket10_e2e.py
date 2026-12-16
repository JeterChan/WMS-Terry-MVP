"""Ticket #10「學習證據與匯出」 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

Browse, press 「這裡不符合實際」 with a photo, download the xlsx from the nav bar and read it back.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket10_e2e.py`.
"""

import io
import re

import openpyxl
import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import USERNAME, _start_server, _stop, login, nav
from test_ticket09_e2e import as_file, draw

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


def test_browse_report_with_a_photo_and_download_the_export(page: Page, evidence_server):
    base = evidence_server
    login(page, base)
    nav(page, "品項")
    expect(page).to_have_url(base + "/items")

    page.get_by_role("link", name="這裡不符合實際").click()
    expect(page).to_have_url(re.compile(r"/feedback\?screen=%2Fitems$"))
    expect(page.locator("input[name=screen]")).to_have_value("/items")
    page.fill("textarea[name=text]", "品項我們其實用 Excel 管 <b>粗體</b> =1+1")
    png = draw(page, "image/png", "#c33")
    page.set_input_files("input[type=file][name=photos]", as_file("現場.png", "image/png", png))
    page.get_by_role("button", name="送出回報").click()
    expect(page.locator(".success")).to_contain_text("已收到")
    expect(page.locator("main b")).to_have_count(0)  # what was typed is text, never markup

    with page.expect_download() as download_info:
        nav(page, "匯出")
    download = download_info.value
    assert re.fullmatch(r"poc-export-\d{8}\.xlsx", download.suggested_filename)
    wb = openpyxl.load_workbook(io.BytesIO(open(download.path(), "rb").read()))
    assert wb.sheetnames == [
        "movements", "documents", "document_lines", "items",
        "gtin_bindings", "photos", "activity_log", "feedback",
    ]
    [fb] = rows(wb, "feedback")
    assert fb["screen"] == "/items" and fb["user_id_username"] == USERNAME
    assert fb["text"] == "品項我們其實用 Excel 管 <b>粗體</b> =1+1"
    assert re.fullmatch(r"[0-9a-f]{32}\.png", fb["photo_key"])
    assert all(c.data_type != "f" for ws in wb for row in ws.iter_rows() for c in row)

    paths = [(r["method"], r["path"], r["status_code"]) for r in rows(wb, "activity_log")]
    assert ("GET", "/items", 200) in paths and ("POST", "/feedback", 303) in paths
    assert not [p for _, p, _ in paths if p.startswith(("/static", "/photos"))]
