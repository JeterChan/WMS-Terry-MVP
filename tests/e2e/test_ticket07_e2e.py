"""Ticket #7「借出規則」 in a real browser: expiry prompt, 移出此件 and borrowing from another tray.

Reuses the live-server fixture and page helpers of the #6 end-to-end tests.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket07_e2e.py`.
"""

import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import (  # noqa: F401  (fresh_server is a fixture)
    GTIN,
    fresh_server,
    login,
    loan_opened,
    make_tray,
    open_loan,
    scan,
    submit_document,
    table_rows,
    upload_master,
)

pytestmark = pytest.mark.e2e


def test_expiry_prompt_remove_and_borrowing_in_one_loan(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP", "DROP"))
    make_tray(page, base, "S-02", first_bind=False, lots=("BORROW",))

    open_loan(page, base, "S-01")
    loan_opened(page, base)

    # a piece that expires within a year: the page asks for a reason and keeps the scan waiting
    scan(page, f"(01){GTIN}(10)SOON(17)200101")
    expect(page.get_by_text("效期剩不到一年，請填原因").first).to_be_visible()
    assert not [r for r in table_rows(page) if "SOON" in r]
    page.locator("input[name=expiry_reason]").fill("急件，醫師指定")
    with page.expect_navigation():
        page.get_by_role("button", name="填原因並加入").click()
    assert any("SOON" in r and any("效期原因：急件，醫師指定" in c for c in r) for r in table_rows(page))

    # 移出此件 on one prefilled line, with a reason
    drop = page.locator("table tbody tr", has_text="DROP")
    drop.locator("select[name=reason]").select_option("破損")
    with page.expect_navigation():
        drop.get_by_role("button", name="移出此件").click()
    assert any("DROP" in r and any("已移出：破損" in c for c in r) for r in table_rows(page))
    expect(page.locator("table tbody tr", has_text="DROP").get_by_role("button", name="移出此件")).to_have_count(0)

    # borrow a piece from tray S-02: the scan names the source tray
    page.locator("input[name=source_tray]").fill("S-02")
    page.keyboard.press("Enter")  # hands the keyboard back to the scan box
    scan(page, f"(01){GTIN}(11)260204(10)BORROW")
    assert any("BORROW" in r and any("取自出貨盤 S-02" in c for c in r) for r in table_rows(page))

    submit_document(page)

    # the hospital tray (first hospital in the form) holds KEEP, SOON and BORROW; S-02 lost its piece; DROP stayed in the company warehouse
    page.get_by_role("link", name="查看 台北長庚 的出貨盤 S-01 內容").click()
    page.wait_for_load_state()
    body = page.locator("table").last.inner_text()
    assert "KEEP" in body and "SOON" in body and "BORROW" in body and "DROP" not in body
    page.goto(f"{base}/warehouses/%E5%86%A0%E4%BA%9E%E6%9A%AB%E5%AD%98%E5%80%89")
    loose = page.locator("table").last.inner_text()
    assert "DROP" in loose and "BORROW" not in loose and "KEEP" not in loose
