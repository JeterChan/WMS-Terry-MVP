"""Ticket #11「對帳」 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

Put a tray in 冠亞暫存倉, upload an EC report that disagrees, read the difference table.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket11_e2e.py`.
"""

import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import fresh_server, login, make_tray, nav, table_rows, upload_master  # noqa: F401

pytestmark = pytest.mark.e2e

HEADER = "品項編碼,品項名稱,規格,冠亞暫存倉,天誠寄存倉,林口長庚,台北長庚,基隆長庚,冠亞倉"


def choose(page: Page, name: str, data: bytes):
    page.set_input_files("input[type=file]", files={"name": name, "mimeType": "text/csv", "buffer": data})
    page.get_by_role("button", name="上傳對帳").click()


def test_upload_an_ec_report_and_read_only_the_differences(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S1", lots=("25M145", "25M146"))  # PoC: 冠亞暫存倉 A1001 = 2

    nav(page, "對帳")
    expect(page).to_have_url(base + "/reconcile")
    report = (
        HEADER
        + "\nA1001,脊椎椎弓根螺釘,,2,0,1,0,0,9"  # 冠亞暫存倉 agrees; 林口長庚 EC 1 vs 0; 冠亞倉 is ignored
        + "\nB2002,人工椎間盤,,0,4,0,0,0,0\n"  # EC only
    ).encode()
    choose(page, "ec.csv", report)
    expect(page.get_by_text("2 個品項，2 筆差異")).to_be_visible()
    assert table_rows(page) == [
        ["A1001", "脊椎椎弓根螺釘", "林口長庚", "1", "0"],
        ["B2002", "人工椎間盤", "天誠寄存倉", "4", "0"],
    ]

    choose(page, "ec.csv", (HEADER + "\nA1001,脊椎椎弓根螺釘,,2,0,0,0,0,0\n").encode())
    expect(page.get_by_text("全部一致")).to_be_visible()

    choose(page, "bad.csv", b"a,b\n1,2\n")
    expect(page.locator(".error")).to_contain_text("品項編碼")
