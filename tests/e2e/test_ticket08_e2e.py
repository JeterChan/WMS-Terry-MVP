# ruff: noqa: F811
"""Ticket #8「退回與補貨清單」 in a real browser: baseline -> loan -> return -> replenishment list -> next loan.

Reuses the live-server fixture and page helpers of the #6 end-to-end tests.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket08_e2e.py`.
"""

import re
from urllib.parse import quote

import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import (  # noqa: F401  (fresh_server is a fixture)
    page_update,
    CO,
    fresh_server,
    login,
    loan_opened,
    make_tray,
    nav,
    open_loan,
    submit_document,
    table_rows,
    upload_master,
)

pytestmark = pytest.mark.e2e

HOSPITAL = "林口長庚"
NAME = "脊椎椎弓根螺釘"
ALREADY = "此借出單已建立退回單"


def tray_url(base: str, warehouse: str, tray_no: str) -> str:
    return (
        f"{base}/warehouses/{quote(warehouse, safe='')}/trays/{quote(tray_no, safe='')}"
    )


def tray_rows(page: Page, base: str, warehouse: str, tray_no: str) -> list[list[str]]:
    page.goto(tray_url(base, warehouse, tray_no))
    return table_rows(page) if page.locator("table").count() else []


def ship_tray(page: Page, base: str, tray_no: str, to: str = HOSPITAL):
    open_loan(page, base, tray_no, CO, to)
    loan_opened(page, base)
    submit_document(page)


def create_return_for(page: Page, base: str, number: str):
    """On the 退回 list, press 建立退回單 in the row of the loan `number`."""
    nav(page, "退回")
    expect(page).to_have_url(base + "/returns")
    with page_update(page):
        page.locator("table tbody tr", has_text=number).get_by_role(
            "button", name="建立退回單"
        ).click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/returns/\d+$"))


def set_used(page: Page, lot: str, value: str, *, press_enter: bool = False):
    """Type a used count into the row of `lot` and save it (button, or Enter in the field)."""
    row = page.locator("table tbody tr", has_text=lot)
    box = row.locator("input[name=used]")
    box.fill(value)
    with page_update(page):
        if press_enter:
            box.press("Enter")
        else:
            row.get_by_role("button", name="儲存").click()


def used_values(page: Page) -> dict[str, str]:
    """{lot: value in the used-count box} of a draft return."""
    out = {}
    for row in page.locator("table tbody tr").all():
        out[row.locator("td").nth(2).inner_text().strip()] = row.locator(
            "input[name=used]"
        ).input_value()
    return out


def test_return_journey_from_loan_to_replenishment_list_and_next_loan(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("LOTA", "LOTA", "LOTB", "LOTC"))
    ship_tray(page, base, "S-01")

    # a tab that keeps showing the return list from before the return exists
    stale = page.context.new_page()
    stale.goto(base + "/returns")
    expect(stale.get_by_role("button", name="建立退回單")).to_have_count(1)

    # --- 退回 is in the nav; the loan to return is listed with its hospital and tray
    nav(page, "退回")
    expect(page).to_have_url(base + "/returns")
    expect(page.get_by_role("heading", level=1)).to_have_text("退回")
    listed = table_rows(page, 0)
    assert len(listed) == 1 and listed[0][:4] == ["OUT-0001", CO, HOSPITAL, "S-01"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", listed[0][4])
    expect(page.get_by_text("沒有進行中的退回單。")).to_be_visible()
    expect(page.get_by_text("尚無已送出的退回單。")).to_be_visible()

    # --- open RET-0001: hospital -> original company warehouse, the same tray, lines = what the loan delivered
    create_return_for(page, base, "OUT-0001")
    return_url = page.url
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"RET-0001\s+草稿")
    )
    expect(
        page.get_by_text(f"{HOSPITAL} → {CO}・出貨盤 S-01・退回借出單 OUT-0001")
    ).to_be_visible()
    rows = table_rows(page)
    assert [r[:6] for r in rows] == [
        ["A1001", NAME, "LOTA", "2026-02-04", "", "2"],
        ["A1001", NAME, "LOTB", "2026-02-04", "", "1"],
        ["A1001", NAME, "LOTC", "2026-02-04", "", "1"],
    ]
    assert used_values(page) == {
        "LOTA": "0",
        "LOTB": "0",
        "LOTC": "0",
    }  # the default is nothing used
    assert tray_rows(page, base, CO, "S-01") == []  # nothing is back yet ...
    assert (
        len(tray_rows(page, base, HOSPITAL, "S-01")) == 3
    )  # ... the tray is still at the hospital
    page.goto(return_url)

    # --- used counts: out of range, negative, not a number, full-width digits are all refused with a message
    for bad, message in (
        ("3", "用掉件數必須是 0 到 2 的整數"),
        ("-1", "用掉件數必須是 0 以上的整數"),
        ("abc", "用掉件數必須是 0 以上的整數"),
        ("１", "用掉件數必須是 0 以上的整數"),
        ("1.5", "用掉件數必須是 0 以上的整數"),
    ):
        row = page.locator("table tbody tr", has_text="LOTA")
        row.locator("input[name=used]").fill(bad)
        with page_update(page):
            row.get_by_role("button", name="儲存").click()
        expect(page.locator(".error")).to_have_text(message)
        expect(row.locator("input[name=used]")).to_have_class("unsaved")  # marked as not saved
        page.reload()
        assert used_values(page)["LOTA"] == "0"  # the refused value was not kept
    # an empty box is stopped by the browser before it reaches the server
    page.goto(return_url)
    page.locator("table tbody tr", has_text="LOTA").locator("input[name=used]").fill("")
    page.locator("table tbody tr", has_text="LOTA").get_by_role(
        "button", name="儲存"
    ).click()
    expect(page).to_have_url(return_url)
    expect(page.locator("input[name=used]:invalid")).to_have_count(1)

    # --- the valid counts: LOTA 1 of 2 (with Enter), LOTC 1 of 1; LOTB stays 0
    page.goto(return_url)
    set_used(page, "LOTA", "1", press_enter=True)
    set_used(page, "LOTC", "1")
    expect(page.locator(".error")).to_have_count(0)
    assert used_values(page) == {"LOTA": "1", "LOTB": "0", "LOTC": "1"}

    # --- 需要實物核對: the button needs a reason; spaces only are refused by the server
    page.get_by_role("button", name="需要實物核對").click()
    expect(page).to_have_url(return_url)  # the browser holds the empty box back
    expect(page.locator("input[name=reason]:invalid")).to_have_count(1)
    page.locator("input[name=reason]").fill("   ")
    with page_update(page):
        page.get_by_role("button", name="需要實物核對").click()
    expect(page.locator(".error")).to_have_text("請填寫需要實物核對的原因")
    page.locator("input[name=reason]").fill("照片看不清楚 LOTB 數量")
    with page_update(page):
        page.get_by_role("button", name="需要實物核對").click()
    expect(page.get_by_text("需要實物核對：照片看不清楚 LOTB 數量")).to_be_visible()
    assert used_values(page) == {
        "LOTA": "1",
        "LOTB": "0",
        "LOTC": "1",
    }  # flagging keeps the counts

    # --- nothing has moved before the submit
    assert [r[2:6:3] for r in tray_rows(page, base, HOSPITAL, "S-01")] == [
        ["LOTA", "2"],
        ["LOTB", "1"],
        ["LOTC", "1"],
    ]
    assert tray_rows(page, base, CO, "S-01") == []
    page.goto(return_url)

    # --- submit: the page locks and offers the replenishment list
    submit_document(page)
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"RET-0001\s+已送出")
    )
    expect(
        page.get_by_text("需要實物核對：照片看不清楚 LOTB 數量")
    ).to_be_visible()  # the flag stays
    expect(page.get_by_role("button", name="送出", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="儲存")).to_have_count(0)
    expect(page.locator("input[name=used]")).to_have_count(0)
    assert [r[:8] for r in table_rows(page)] == [  # loaned, used, back
        ["A1001", NAME, "LOTA", "2026-02-04", "", "2", "1", "1"],
        ["A1001", NAME, "LOTB", "2026-02-04", "", "1", "0", "1"],
        ["A1001", NAME, "LOTC", "2026-02-04", "", "1", "1", "0"],
    ]

    # --- the replenishment list: item code, item name, lot, quantity of what was used
    with page_update(page):
        page.get_by_role("link", name="補貨清單").click()
    expect(page).to_have_url(return_url + "/replenishment")
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"補貨清單\s+RET-0001")
    )
    assert [h.strip() for h in page.locator("table thead th").all_inner_texts()] == [
        "品項編碼",
        "品項名稱",
        "批號",
        "數量",
    ]
    assert table_rows(page) == [
        ["A1001", NAME, "LOTA", "1"],
        ["A1001", NAME, "LOTC", "1"],
    ]

    # --- the company tray is loaned minus used, the hospital tray is empty
    page.get_by_role("link", name="回退回單 RET-0001").click()
    page.get_by_role("link", name=f"查看 {CO} 的出貨盤 S-01").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("出貨盤 S-01")
    expect(
        page.get_by_text(f"{CO}（只列這個出貨盤內的材料，不含散貨）")
    ).to_be_visible()
    assert table_rows(page) == [
        ["A1001", NAME, "LOTA", "2026-02-04", "", "1"],
        ["A1001", NAME, "LOTB", "2026-02-04", "", "1"],
    ]
    page.goto(tray_url(base, HOSPITAL, "S-01"))
    expect(page.get_by_text("尚無內容。")).to_be_visible()
    page.goto(base + "/trays")
    assert table_rows(page) == [
        ["S-01", CO, "2", "2"]
    ]  # the tray is home, two pieces in two lots

    # --- the loan has left the open list on both pages, and the return is listed as submitted
    nav(page, "借出")
    expect(page.get_by_text("目前沒有尚未退回的借出單。")).to_be_visible()
    nav(page, "退回")
    expect(page.get_by_text("目前沒有尚未退回的借出單。")).to_be_visible()
    done = table_rows(page, 0)
    assert len(done) == 1 and done[0][:3] == ["RET-0001", CO, "S-01"]
    page.get_by_role("link", name="補貨清單").click()
    expect(page).to_have_url(return_url + "/replenishment")

    # --- the stale tab still offers the button of the returned loan: pressing it is refused
    with stale.expect_navigation():
        stale.get_by_role("button", name="建立退回單").click()
    expect(stale.locator(".error")).to_have_text(ALREADY)
    expect(stale.get_by_text("目前沒有尚未退回的借出單。")).to_be_visible()
    stale.goto(base + "/returns")
    expect(stale.get_by_role("button", name="建立退回單")).to_have_count(0)

    # --- the same loan cannot be returned again by a direct post either
    resp = page.request.post(
        base + "/returns",
        form={"loan_id": "2"},
        headers={"Origin": base},
        max_redirects=0,
    )
    assert resp.status in (400, 404, 409)
    resp = page.request.post(
        base + f"/returns/{return_url.rsplit('/', 1)[1]}/submit",
        headers={"Origin": base},
        max_redirects=0,
    )
    assert resp.status == 409 and "單據已送出" in resp.text()
    assert len(tray_rows(page, base, CO, "S-01")) == 2  # nothing moved a second time

    # --- the next loan of the tray is prefilled with what came back (no LOTC) and says what is missing
    open_loan(page, base, "S-01", CO, "台北長庚")
    loan_opened(page, base)
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0002\s+草稿")
    )
    assert [(r[2], r[5], r[6]) for r in table_rows(page, 1)] == [
        ("LOTA", "1", "帶入"),
        ("LOTB", "1", "帶入"),
    ]
    expect(page.get_by_role("heading", name="此盤比上次出貨少了")).to_be_visible()
    assert [(r[2], r[5]) for r in table_rows(page, 0)] == [
        ("LOTA", "1"),
        ("LOTC", "1"),
    ]  # the same as the replenishment list
    next_loan_url = page.url
    submit_document(page)

    # --- a second tab opened before the new return exists: the draft is offered on the second try
    nav(page, "退回")
    stale2 = page.context.new_page()
    stale2.goto(base + "/returns")
    create_return_for(page, base, "OUT-0002")
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"RET-0002\s+草稿")
    )
    draft_url = page.url
    with stale2.expect_navigation():
        stale2.get_by_role("button", name="建立退回單").click()
    expect(stale2.locator(".error")).to_have_text(ALREADY)
    expect(stale2.get_by_role("link", name="繼續退回單 RET-0002")).to_have_attribute(
        "href", draft_url.replace(base, "")
    )
    page.goto(base + "/returns")
    drafts = table_rows(page, 1)
    assert [r[:4] for r in drafts] == [
        ["RET-0002", CO, "台北長庚", "S-01"]
    ]  # one draft only
    # a draft return keeps its loan open and the tray at the hospital
    expect(
        page.locator("table").first.get_by_role("link", name="OUT-0002")
    ).to_be_visible()
    page.goto(next_loan_url)
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()
    open_loan(page, base, "S-01", CO, "基隆長庚", nav_first=True)
    expect(page.locator(".error")).to_have_text("出貨盤 S-01 目前在 台北長庚")


def test_nothing_used_restores_the_tray_and_everything_used_empties_it(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-07", lots=("P1", "P1", "P2"))

    # --- nothing used: the page can be submitted as it is, the tray is whole again, the list is empty
    ship_tray(page, base, "S-07")
    create_return_for(page, base, "OUT-0001")
    first_return = page.url
    submit_document(page)
    page.goto(first_return + "/replenishment")
    expect(page.get_by_text("這次退回沒有消耗，不需要補貨。")).to_be_visible()
    expect(page.locator("table")).to_have_count(0)
    assert [(r[2], r[5]) for r in tray_rows(page, base, CO, "S-07")] == [
        ("P1", "2"),
        ("P2", "1"),
    ]
    assert tray_rows(page, base, HOSPITAL, "S-07") == []

    # --- the same tray again, now everything is used up (the loaned count is the upper bound)
    ship_tray(page, base, "S-07", "基隆長庚")
    create_return_for(page, base, "OUT-0002")
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"RET-0002\s+草稿")
    )
    set_used(page, "P1", "2")
    set_used(page, "P2", "1")
    submit_document(page)
    with page_update(page):
        page.get_by_role("link", name="補貨清單").click()
    assert table_rows(page) == [["A1001", NAME, "P1", "2"], ["A1001", NAME, "P2", "1"]]
    assert tray_rows(page, base, CO, "S-07") == []
    assert tray_rows(page, base, HOSPITAL, "S-07") == []
    assert tray_rows(page, base, "基隆長庚", "S-07") == []

    # --- an empty tray can be opened for loan but not shipped
    open_loan(page, base, "S-07", CO, HOSPITAL)
    loan_opened(page, base)
    # the block 「此盤比上次出貨少了」 repeats what the second return consumed; the tray itself has no lines
    expect(page.get_by_role("heading", name="此盤比上次出貨少了")).to_be_visible()
    assert [(r[2], r[5]) for r in table_rows(page, 0)] == [("P1", "2"), ("P2", "1")]
    expect(page.locator("table")).to_have_count(1)  # only the block: the tray has no lines to list
    page.get_by_role("button", name="送出", exact=True).click()
    expect(page.locator(".error")).to_have_text("單據沒有任何行，不能送出")

    # --- the two returns are listed, newest first, each with its replenishment list
    nav(page, "退回")
    done = table_rows(page, -1)
    assert [r[0] for r in done] == ["RET-0002", "RET-0001"]


def test_the_return_pages_are_closed_to_visitors_and_foreign_sites(
    page: Page, fresh_server
):
    base = fresh_server
    anonymous = page.context.new_page()
    anonymous.goto(base + "/returns")
    expect(anonymous).to_have_url(base + "/login")
    anonymous.goto(base + "/returns/1/replenishment")
    expect(anonymous).to_have_url(base + "/login")
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-09", lots=("Q1",))
    ship_tray(page, base, "S-09")
    # a post that claims to come from another site is refused and creates nothing
    resp = page.request.post(
        base + "/returns",
        form={"loan_id": "2"},
        headers={"Origin": "http://evil.example"},
        max_redirects=0,
    )
    assert resp.status == 403
    nav(page, "退回")
    expect(page.get_by_text("沒有進行中的退回單。")).to_be_visible()
    # logging out ends the session
    page.get_by_role("button", name="登出").click()
    expect(page).to_have_url(base + "/login")
    page.goto(base + "/returns")
    expect(page).to_have_url(base + "/login")


def test_html_in_lots_and_the_reason_is_inert_on_the_return_pages(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "<b>T/1</b>", lots=("<i>x</i>",))
    ship_tray(page, base, "<b>T/1</b>")
    create_return_for(page, base, "OUT-0001")
    return_url = page.url
    page.locator("input[name=reason]").fill('"><img src=x onerror="window.pwned=1">')
    with page_update(page):
        page.get_by_role("button", name="需要實物核對").click()
    set_used(page, "<i>x</i>", "1")
    submit_document(page)
    for url in (return_url, return_url + "/replenishment", base + "/returns"):
        page.goto(url)
        assert page.locator("main i, main b, main img").count() == 0, url
        assert page.evaluate("window.pwned === undefined"), url
    page.goto(return_url + "/replenishment")
    assert table_rows(page) == [["A1001", NAME, "<i>x</i>", "1"]]
    # the scan box is not on a return page: nothing there takes a barcode
    expect(page.locator("input[name=raw]")).to_have_count(0)


def test_a_count_typed_but_not_saved_is_saved_before_the_return_goes_out(page: Page, fresh_server):
    """「送出」 straight after typing: what is submitted is what the screen shows, or nothing."""
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-09", lots=("P1", "P1"))
    ship_tray(page, base, "S-09")
    create_return_for(page, base, "OUT-0001")
    box = page.locator("table tbody tr", has_text="P1").locator("input[name=used]")

    box.fill("9")
    page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_text("紅框的件數沒有存成功")).to_be_visible()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile("草稿"))

    box.fill("2")
    page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile("已送出"))
    assert page.locator("table tbody tr", has_text="P1").locator("td").nth(6).inner_text() == "2"
