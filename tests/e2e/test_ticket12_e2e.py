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
    loan_opened,
    make_tray,
    nav,
    open_loan,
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


# ======================================================================================
# Independent verification (see docs/test-plans/ticket-12.md): a whole lot history built through the UI
# ======================================================================================

from urllib.parse import quote  # noqa: E402

import httpx  # noqa: E402

from test_ticket07_e2e import stock_loose_at  # noqa: E402
from test_ticket08_e2e import create_return_for, set_used  # noqa: E402

HOSP = "林口長庚"
AWKWARD = "A%2Fb ?#"
LOT = "25M145"
NAME = "脊椎椎弓根螺釘"


def movement_rows(page: Page) -> list[list[str]]:
    return table_rows(page)  # the last table


def reverse_row(page: Page, index: int):
    """Press 沖銷 in the index-th movement row and accept the confirm dialog."""
    row = page.locator("table").last.locator("tbody tr").nth(index)
    page.once("dialog", lambda d: d.accept())
    with page.expect_navigation():
        row.get_by_role("button", name="沖銷").click()


def build_history(page: Page, base: str):
    """tray AWKWARD (2 pieces, baseline), 1 loose piece (inbound), loan, return with 1 used, exchange of the loose piece."""
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, AWKWARD, lots=(LOT, LOT))  # BASE-0001
    stock_loose_at(page, base, "冠亞倉", [LOT])  # IN-0001: the GTIN is bound by now
    open_loan(page, base, AWKWARD, CO, HOSP)  # OUT-0001
    loan_opened(page, base)
    submit_document(page)
    create_return_for(page, base, "OUT-0001")  # RET-0001
    set_used(page, LOT, "1")
    submit_document(page)
    nav(page, "換貨")  # EXC-0001
    page.get_by_role("button", name="開立換貨單").click()
    scan(page, f"(01){GTIN}(10){LOT}")
    submit_document(page)


def test_build_a_lot_history_search_it_follow_links_reverse_and_refuse_a_second_reversal(page: Page, fresh_server):
    base = fresh_server
    build_history(page, base)
    stale = page.context.new_page()
    stale.goto(base + "/")
    look_up(stale, LOT)  # a second tab that will still offer 沖銷 after the first reversal

    look_up(page, LOT)
    expect(page).to_have_url(base + "/lots?lot=" + LOT)
    # where the lot is now: hand-computed (1 piece home in the tray, 1 used, 2 baseline counter-pieces; the exchanged one nets out)
    assert table_rows(page, 0) == [
        ["A1001", NAME, CO, AWKWARD, "1"],
        ["A1001", NAME, "已使用（已用掉）", "", "1"],
        ["A1001", NAME, "期初（期初的對沖）", "", "-2"],
    ]
    rows = movement_rows(page)
    assert [r[1] for r in rows] == ["BASE-0001", "BASE-0001", "IN-0001", "OUT-0001", "RET-0001", "RET-0001", "EXC-0001"]
    times = [r[0] for r in rows]
    assert times == sorted(times) and all(re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", t) for t in times)
    assert all(r[-2] == "E2E 倉管" for r in rows)  # operator
    assert rows[3][4:7] == [f"{CO}・{AWKWARD}", f"{HOSP}・{AWKWARD}", "2"]
    assert rows[6][4:7] == [CO, "冠亞倉", "1"]

    # the document link opens that document
    with page.expect_navigation():
        page.locator("table").nth(1).get_by_role("link", name="OUT-0001").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile(r"OUT-0001\s+已送出"))
    page.go_back()
    # the tray link of the awkward number opens that tray (not a decoded cousin of it)
    with page.expect_navigation():
        page.locator("table").first.get_by_role("link", name=AWKWARD).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {AWKWARD}")
    assert [r[2] for r in table_rows(page)] == [LOT]
    page.go_back()
    with page.expect_navigation():
        page.locator("table").nth(1).locator("tbody tr").nth(3).get_by_role("link", name=AWKWARD).last.click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {AWKWARD}")
    expect(page.get_by_text("尚無內容。")).to_be_visible()  # the loan's pieces came home or were used: the hospital copy is empty
    page.go_back()

    # reverse the exchange (last row): the loose piece is back, the supplier owes again
    reverse_row(page, 6)
    expect(page).to_have_url(base + "/lots?lot=" + LOT)
    rows = movement_rows(page)
    assert len(rows) == 8 and "已沖銷" in rows[6][-1] and rows[7][-1].startswith("沖銷 #")
    assert (rows[7][4], rows[7][5], rows[7][1]) == ("冠亞倉", CO, "EXC-0001")  # opposite direction, same document
    assert table_rows(page, 0) == [
        ["A1001", NAME, CO, "", "1"],
        ["A1001", NAME, CO, AWKWARD, "1"],
        ["A1001", NAME, "已使用（已用掉）", "", "1"],
        ["A1001", NAME, "冠亞倉（原廠倉）", "", "-1"],
        ["A1001", NAME, "期初（期初的對沖）", "", "-2"],
    ]
    assert page.locator("table").nth(1).locator("tbody tr").nth(6).get_by_role("button", name="沖銷").count() == 0

    # the other tab still shows the button; pressing it is refused, and nothing was added
    stale_row = stale.locator("table").nth(1).locator("tbody tr").nth(6)
    stale.once("dialog", lambda d: d.accept())
    with stale.expect_navigation():
        stale_row.get_by_role("button", name="沖銷").click()
    expect(stale.locator("p.error")).to_have_text("這筆異動已經沖銷過，不能再沖銷")
    assert len(movement_rows(stale)) == 8
    page.reload()
    assert len(movement_rows(page)) == 8

    # the reversal can be corrected once more (a reversal of a reversal): the exchange stands again
    reverse_row(page, 7)
    assert len(movement_rows(page)) == 9
    assert table_rows(page, 0) == [
        ["A1001", NAME, CO, AWKWARD, "1"],
        ["A1001", NAME, "已使用（已用掉）", "", "1"],
        ["A1001", NAME, "期初（期初的對沖）", "", "-2"],
    ]


def test_reversing_a_loan_movement_brings_the_tray_back_to_the_company_warehouse(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=(LOT, LOT))
    open_loan(page, base, "S-01", CO, HOSP)
    loan_opened(page, base)
    submit_document(page)
    page.goto(base + "/trays")
    assert table_rows(page) == [["S-01", HOSP, "1", "2"]]
    look_up(page, LOT)
    assert table_rows(page, 0)[0][2:] == [HOSP, "S-01", "2"]
    reverse_row(page, 2)
    assert table_rows(page, 0)[0][2:] == [CO, "S-01", "2"]
    page.goto(base + "/trays")
    assert table_rows(page) == [["S-01", CO, "1", "2"]]
    open_loan(page, base, "S-01", CO, "台北長庚")  # the tray is no longer at a hospital
    loan_opened(page, base)


def test_an_exchange_end_to_end_for_the_second_company_warehouse(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("FIRST",))  # binds the GTIN
    stock_loose_at(page, base, "天誠倉", ["X1", "X2"])
    nav(page, "換貨")
    expect(page.locator("select[name=from_wh] option")).to_have_text([f"{CO}（退回 冠亞倉）", "天誠寄存倉（退回 天誠倉）"])
    expect(page.get_by_text("尚無換貨單。")).to_be_visible()
    page.select_option("select[name=from_wh]", "天誠寄存倉")
    page.get_by_role("button", name="開立換貨單").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile(r"EXC-0001\s+草稿"))
    expect(page.get_by_text("天誠寄存倉 → 天誠倉")).to_be_visible()
    scan(page, f"(01){GTIN}(10)X1")
    scan(page, f"(01){GTIN}(10)X1")  # a second scan is a second piece, nothing there to exchange it with: still just a line
    assert len(table_rows(page)) == 2
    page.get_by_role("button", name="刪除").last.click()
    assert len(table_rows(page)) == 1
    submit_document(page)
    expect(page.get_by_role("button", name="送出", exact=True)).to_have_count(0)
    # the stale draft page cannot submit again
    nav(page, "換貨")
    assert table_rows(page, 0) == [["EXC-0001", "天誠寄存倉", "天誠倉", "已送出"]]
    look_up(page, "X1")
    assert [r[1] for r in movement_rows(page)] == ["IN-0001", "EXC-0001"]
    expect(page.get_by_text("各處加總都是 0")).to_be_visible()
    look_up(page, "X2")
    assert table_rows(page, 0)[0][2] == "天誠寄存倉"  # the piece nobody exchanged is still there
    # a second exchange from the first warehouse gets the next number
    nav(page, "換貨")
    page.select_option("select[name=from_wh]", CO)
    page.get_by_role("button", name="開立換貨單").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile(r"EXC-0002\s+草稿"))


def test_a_lot_with_url_characters_is_found_and_the_reversal_returns_to_exactly_that_lot(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("FIRST",))
    lot = "a/b#1?%2F x"
    nav(page, "入庫")
    page.get_by_role("button", name="開立入庫單").click()
    scan(page, f"(01){GTIN}(10){lot}")
    submit_document(page)
    look_up(page, lot)
    expect(page.get_by_role("heading", name="目前位置")).to_be_visible()
    assert len(movement_rows(page)) == 1
    reverse_row(page, 0)
    expect(page).to_have_url(base + "/lots?lot=" + quote(lot, safe=""))
    assert len(movement_rows(page)) == 2
    expect(page.locator("input[name=lot]")).to_have_value(lot)
    expect(page.get_by_text("各處加總都是 0")).to_be_visible()
    look_up(page, lot.upper())
    expect(page.get_by_text("找不到批號")).to_be_visible()  # exact, case-sensitive


def test_the_tray_percent_2f_claim_holds_on_a_real_uvicorn_server(page: Page, fresh_server):
    """The earlier double-decode of a `%2F` tray number is a TestClient artefact, not server behaviour."""
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, AWKWARD, lots=(LOT,))
    look_up(page, LOT)
    link = page.locator("table").first.get_by_role("link", name=AWKWARD).get_attribute("href")
    assert link == f"/warehouses/{quote(CO, safe='')}/trays/{quote(AWKWARD, safe='')}" and "%252F" in link
    cookies = {c["name"]: c["value"] for c in page.context.cookies()}
    with httpx.Client(base_url=base, cookies=cookies, follow_redirects=False) as raw:
        real = raw.get(link)
        assert real.status_code == 200 and f"出貨盤 {AWKWARD}" in real.text and LOT in real.text
        # the single-encoded cousin is a different tray number (A/b ?#): empty, not the same tray
        cousin = raw.get(f"/warehouses/{quote(CO, safe='')}/trays/A%2Fb%20%3F%23")
        assert cousin.status_code == 200 and "出貨盤 A/b ?#" in cousin.text and LOT not in cousin.text


def test_a_reversed_consumption_leaves_the_replenishment_list_and_a_reversed_loan_leaves_nothing_to_return(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("LOTA", "LOTB"))
    open_loan(page, base, "S-01", CO, HOSP)
    loan_opened(page, base)
    submit_document(page)
    create_return_for(page, base, "OUT-0001")
    set_used(page, "LOTA", "1")
    set_used(page, "LOTB", "1")
    submit_document(page)
    replenishment = page.url + "/replenishment"
    page.goto(replenishment)
    assert sorted(r[2] for r in table_rows(page)) == ["LOTA", "LOTB"]
    look_up(page, "LOTB")
    consumed = [i for i, r in enumerate(movement_rows(page)) if r[5].startswith("已使用")]
    assert len(consumed) == 1
    reverse_row(page, consumed[0])
    page.goto(replenishment)
    assert [r[2] for r in table_rows(page)] == ["LOTA"]
    # a loan whose every movement was reversed cannot be returned: the return page has no lines
    make_tray(page, base, "S-02", first_bind=False, lots=("LOTC",))
    open_loan(page, base, "S-02", CO, HOSP)
    loan_opened(page, base)
    submit_document(page)
    look_up(page, "LOTC")
    loan_row = next(i for i, r in enumerate(movement_rows(page)) if r[1] == "OUT-0002")
    reverse_row(page, loan_row)
    create_return_for(page, base, "OUT-0002")
    expect(page.locator("table tbody tr")).to_have_count(0)
