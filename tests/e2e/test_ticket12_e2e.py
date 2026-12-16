"""Ticket #12「批號追溯與換貨」 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

Look up a lot by hand, follow its tray links (whatever the tray number), exchange a piece back to the
supplier warehouse and correct a movement with a reversal.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket12_e2e.py`.
"""

# ruff: noqa: F811
import re

import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import (  # noqa: F401  (fresh_server is a fixture)
    CO,
    GTIN,
    bind_via_panel,
    fresh_server,
    login,
    make_tray,
    nav,
    scan,
    submit_document,
    table_rows,
    upload_master,
)

pytestmark = pytest.mark.e2e


def look_up(page: Page, lot: str):
    nav(page, "批號查詢")
    page.fill("input[name=lot]", lot)
    with page.expect_navigation():
        page.get_by_role("button", name="查詢").click()


def test_a_lot_is_traced_through_a_tray_with_an_awkward_number_and_a_movement_is_reversed(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "A%2Fb ?#", lots=("25M145", "25M145"))

    look_up(page, "25M145")
    expect(page.get_by_role("heading", name="目前位置")).to_be_visible()
    current = table_rows(page, 0)
    assert current == [["A1001", "脊椎椎弓根螺釘", CO, "A%2Fb ?#", "2"], ["A1001", "脊椎椎弓根螺釘", "期初（期初的對沖）", "", "-2"]]

    # the tray link must open that very tray, not a decoded cousin of it
    with page.expect_navigation():
        page.locator("table").first.get_by_role("link", name="A%2Fb ?#").click()
    expect(page.get_by_role("heading", name="出貨盤 A%2Fb ?#")).to_be_visible()
    assert [r[2] for r in table_rows(page)] == ["25M145"] and table_rows(page)[0][-1] == "2"

    # one baseline scan was a slip: reverse it
    look_up(page, "25M145")
    movements = page.locator("table").nth(1)
    expect(movements.locator("tbody tr")).to_have_count(2)
    page.once("dialog", lambda d: d.accept())
    with page.expect_navigation():
        movements.locator("tbody tr").first.get_by_role("button", name="沖銷").click()
    expect(page).to_have_url(base + "/lots?lot=25M145")
    expect(page.locator("table").nth(1).locator("tbody tr")).to_have_count(3)
    assert table_rows(page, 0)[0][-1] == "1"
    first_row = page.locator("table").nth(1).locator("tbody tr").first
    expect(first_row).to_contain_text("已沖銷")
    expect(first_row.get_by_role("button", name="沖銷")).to_have_count(0)


def test_an_exchange_sends_loose_stock_back_and_the_lot_trace_follows_it(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)

    nav(page, "入庫")
    page.get_by_role("button", name="開立入庫單").click()
    bind_via_panel(page, f"(01){GTIN}(10)EXC1", "脊椎", "A1001")
    scan(page, f"(01){GTIN}(10)EXC1")
    submit_document(page)

    nav(page, "換貨")
    expect(page).to_have_url(base + "/exchange")
    page.get_by_role("button", name="開立換貨單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/exchange/\d+$"))
    expect(page.get_by_role("heading", name=re.compile("EXC-0001"))).to_be_visible()
    scan(page, f"(01){GTIN}(10)EXC1")
    submit_document(page)

    look_up(page, "EXC1")
    assert table_rows(page, 0) == [["A1001", "脊椎椎弓根螺釘", CO, "", "1"], ["A1001", "脊椎椎弓根螺釘", "冠亞倉（原廠倉）", "", "-1"]]
    rows = table_rows(page, 1)
    assert [r[1] for r in rows] == ["IN-0001", "IN-0001", "EXC-0001"]  # the binding scan and the second scan
    with page.expect_navigation():
        page.get_by_role("link", name="EXC-0001").click()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()


def test_a_lot_nobody_scanned_says_so(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    look_up(page, "NOPE")
    expect(page.get_by_text("找不到批號 NOPE")).to_be_visible()
