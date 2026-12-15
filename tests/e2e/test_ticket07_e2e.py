"""Ticket #7「借出規則」 in a real browser: expiry prompt, 移出此件 and borrowing from another tray.

Reuses the live-server fixture and page helpers of the #6 end-to-end tests.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket07_e2e.py`.
"""

import re
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from playwright.sync_api import Page, expect

from test_ticket06_e2e import (  # noqa: F401  (fresh_server is a fixture)
    CO,
    GTIN,
    ROOT,
    fresh_server,
    login,
    loan_opened,
    make_tray,
    nav,
    new_baseline,
    open_loan,
    scan,
    scan_box,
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


# =====================================================================================
# Independent verification (tests/verification pair: docs/test-plans/ticket-07.md)
# =====================================================================================

GTIN3 = "00000000000017"  # never bound: an unlisted item
REASON_PROMPT = "效期剩不到一年，請填原因"


def taiwan_today() -> date:
    return datetime.now(timezone(timedelta(hours=8))).date()


def one_year_later(d: date) -> date:
    if (d.month, d.day) == (2, 29):
        return date(d.year + 1, 2, 28)
    return date(d.year + 1, d.month, d.day)


def yymmdd(d: date) -> str:
    return d.strftime("%y%m%d")


def label(lot: str, exp: date | None = None, mfg: str | None = None, gtin: str = GTIN) -> str:
    s = f"(01){gtin}(10){lot}"
    if mfg:
        s += f"(11){mfg}"
    if exp:
        s += f"(17){yymmdd(exp)}"
    return s


def tray_label(lot: str) -> str:
    """The label of a piece that make_tray put into a tray (same dates, so it nets out of that tray exactly)."""
    return label(lot, mfg="260204")


def rows_with(page: Page, text: str) -> list[list[str]]:
    return [r for r in table_rows(page) if any(text in c for c in r)]


def tray_url(base: str, warehouse: str, tray_no: str) -> str:
    return f"{base}/warehouses/{quote(warehouse, safe='')}/trays/{quote(tray_no, safe='')}"


def lots_on(page: Page, url: str) -> list[str]:
    """Lot names listed on a tray or warehouse page (third column of its table)."""
    page.goto(url)
    return [r[2] for r in table_rows(page)] if page.locator("table").count() else []


def stock_loose_at(page: Page, base: str, supplier: str, lots: list[str]):
    """An inbound document: the lots arrive as loose stock in the supplier's paired company warehouse."""
    nav(page, "入庫")
    page.select_option("select[name=from_wh]", supplier)
    page.get_by_role("button", name="開立入庫單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/inbound/\d+$"))
    for lot in lots:
        scan(page, f"(01){GTIN}(10){lot}")
    submit_document(page)


def test_expiry_prompt_through_the_scanner_flow(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP",))
    open_loan(page, base, "S-01")
    loan_opened(page, base)
    loan_url = page.url

    today = taiwan_today()
    target = one_year_later(today)
    day = timedelta(days=1)

    # one day short of a year: the scan is held, the page asks, the reason box has the keyboard
    scan(page, label("SHORT", target - day))
    expect(page.locator(".error")).to_have_text(REASON_PROMPT)
    expect(page.get_by_role("heading", name="效期剩不到一年")).to_be_visible()
    expect(page.locator("input[name=expiry_reason]")).to_be_focused()
    assert not rows_with(page, "SHORT")
    # a blank (spaces only) reason passes the browser's `required` but not the server
    page.keyboard.type("   ")
    with page.expect_navigation():
        page.keyboard.press("Enter")
    expect(page.locator(".error")).to_have_text(REASON_PROMPT)
    assert not rows_with(page, "SHORT")
    # a real reason, typed and sent with the keyboard only
    page.locator("input[name=expiry_reason]").fill("")
    page.keyboard.type("醫師指定，急件")
    with page.expect_navigation():
        page.keyboard.press("Enter")
    (row,) = rows_with(page, "SHORT")
    assert row[2] == "SHORT" and "效期原因：醫師指定，急件" in row[8]
    expect(scan_box(page)).to_be_focused()  # the gun can carry on at once
    expect(page.locator(".error")).to_have_count(0)

    # exactly one year, a year and a day, a far date, only a manufacture date, no date at all: no prompt, no reason kept
    for lot, exp, mfg in (
        ("EXACT", target, None),
        ("PLUS1", target + day, None),
        ("FAR", date(2099, 12, 31), None),
        ("MFGONLY", None, "000101"),
        ("NODATE", None, None),
    ):
        scan(page, label(lot, exp, mfg))
        expect(page.locator(".error")).to_have_count(0)
        (row,) = rows_with(page, lot)
        assert "效期原因" not in row[8], lot

    # an expired piece also goes in with a reason; the gun format with `]C1` and a group separator works too
    scan(page, "]C1" + f"01{GTIN}10OLD\x1d17{yymmdd(today - day)}")
    expect(page.locator(".error")).to_have_text(REASON_PROMPT)
    page.keyboard.type("退貨品，已過期")
    with page.expect_navigation():
        page.keyboard.press("Enter")
    (old,) = rows_with(page, "OLD")
    assert "效期原因：退貨品，已過期" in old[8]

    submit_document(page)
    # the reasons are kept on the submitted loan
    page.goto(loan_url)
    assert "效期原因：醫師指定，急件" in rows_with(page, "SHORT")[0][8]
    assert "效期原因：退貨品，已過期" in rows_with(page, "OLD")[0][8]
    shipped = lots_on(page, tray_url(base, "台北長庚", "S-01"))
    assert sorted(shipped) == sorted(["KEEP", "SHORT", "EXACT", "PLUS1", "FAR", "MFGONLY", "NODATE", "OLD"])


def test_wrong_source_warehouse_is_refused_in_the_loan_flow(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP",))
    stock_loose_at(page, base, "天誠倉", ["ELSEWHERE"])  # a loose piece of ELSEWHERE in 天誠寄存倉 only
    open_loan(page, base, "S-01")
    loan_opened(page, base)
    before = table_rows(page)

    scan(page, label("ELSEWHERE"))
    expect(page.locator(".error")).to_have_text("此材料不在 冠亞暫存倉，目前在 天誠寄存倉")
    assert table_rows(page) == before
    expect(scan_box(page)).to_be_focused()  # the clerk can scan the next piece right away
    scan(page, label("ELSEWHERE"))  # refused again, still no row
    expect(page.locator(".error")).to_have_text("此材料不在 冠亞暫存倉，目前在 天誠寄存倉")
    scan(page, label("NOWHERE"))  # found in neither warehouse: let through
    expect(page.locator(".error")).to_have_count(0)
    assert len(rows_with(page, "NOWHERE")) == 1 and not rows_with(page, "ELSEWHERE")
    submit_document(page)
    assert "ELSEWHERE" in lots_on(page, f"{base}/warehouses/{quote('天誠寄存倉', safe='')}")  # never moved
    assert sorted(lots_on(page, tray_url(base, "台北長庚", "S-01"))) == ["KEEP", "NOWHERE"]


def test_remove_this_piece_with_each_reason_then_rescan_one(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("LA", "LB", "LC", "LD", "LE"))
    open_loan(page, base, "S-01")
    loan_opened(page, base)
    loan_url = page.url

    # the choice offered is exactly the four reasons, in order, on every prefilled line
    options = page.locator("table tbody tr").first.locator("select[name=reason] option")
    expect(options).to_have_text(["效期換貨", "破損", "挪到其他出貨盤", "其他"])
    expect(page.get_by_role("button", name="移出此件")).to_have_count(5)

    for lot, why in (("LA", "效期換貨"), ("LB", "破損"), ("LC", "挪到其他出貨盤"), ("LD", "其他")):
        row = page.locator("table tbody tr", has_text=lot)
        row.locator("select[name=reason]").select_option(why)
        with page.expect_navigation():
            row.get_by_role("button", name="移出此件").click()
        (shown,) = rows_with(page, lot)
        assert f"已移出：{why}" in shown[8], lot
        expect(page.locator("table tbody tr", has_text=lot).get_by_role("button")).to_have_count(0)
    expect(page.get_by_role("button", name="移出此件")).to_have_count(1)  # LE only
    expect(scan_box(page)).to_be_focused()

    # a removed lot scanned again is a new piece taken from loose stock, not a confirmation of the removed line
    scan(page, tray_label("LA"))
    shown = rows_with(page, "LA")
    assert len(shown) == 2 and [r[6] for r in shown] == ["帶入", "補入"]
    assert "已移出" in shown[0][8] and "已移出" not in shown[1][8]
    submit_document(page)

    assert sorted(lots_on(page, tray_url(base, "台北長庚", "S-01"))) == ["LA", "LE"]
    assert lots_on(page, tray_url(base, CO, "S-01")) == []
    assert sorted(lots_on(page, f"{base}/warehouses/{quote(CO, safe='')}")) == ["LB", "LC", "LD"]  # LA is net zero
    page.goto(loan_url)
    assert "已移出：破損" in rows_with(page, "LB")[0][8]
    expect(page.get_by_role("button", name="移出此件")).to_have_count(0)


def test_borrowing_from_another_tray_keeps_the_scanner_focus(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP",))
    make_tray(page, base, "S-02", first_bind=False, lots=("B1", "B2", "B3"))
    open_loan(page, base, "S-01")
    loan_opened(page, base)
    source = page.locator("input[name=source_tray]")
    expect(scan_box(page)).to_be_focused()

    # type the source tray, press Enter: the keyboard goes back to the scan box and the value stays for this scan
    source.click()
    page.keyboard.type("S-02")
    page.keyboard.press("Enter")
    expect(scan_box(page)).to_be_focused()
    expect(source).to_have_value("S-02")
    assert page.url == page.url.split("?")[0] and page.url.endswith(re.search(r"/loans/\d+", page.url).group(0))
    scan(page, tray_label("B1"))
    (row,) = rows_with(page, "B1")
    assert row[6].startswith("補入（取自出貨盤 S-02") and row[5] != ""
    expect(scan_box(page)).to_be_focused()
    expect(source).to_have_value("")  # observation: a successful scan clears the field, it is typed again per piece

    # the loan's own tray is refused, the field keeps what was typed, the gun is ready
    source.click()
    page.keyboard.type("S-01")
    page.keyboard.press("Enter")
    scan(page, tray_label("B2"))
    expect(page.locator(".error")).to_have_text("來源出貨盤不能是這張借出單的出貨盤")
    expect(page.locator("input[name=source_tray]")).to_have_value("S-01")
    expect(scan_box(page)).to_be_focused()
    assert not rows_with(page, "B2")
    # correct it and scan again
    page.locator("input[name=source_tray]").fill("S-02")
    page.keyboard.press("Enter")
    scan(page, tray_label("B2"))
    assert len(rows_with(page, "B2")) == 1 and rows_with(page, "B2")[0][6].startswith("補入（取自出貨盤 S-02")
    # the source tray link opens that tray; before submit nothing has left it
    with page.expect_navigation():
        page.get_by_role("link", name="S-02").first.click()
    assert sorted(r[2] for r in table_rows(page)) == ["B1", "B2", "B3"]
    page.go_back()
    submit_document(page)

    assert sorted(lots_on(page, tray_url(base, "台北長庚", "S-01"))) == ["B1", "B2", "KEEP"]
    assert lots_on(page, tray_url(base, CO, "S-02")) == ["B3"]  # the source tray lost exactly the two pieces
    # the warehouse page counts trays too: only the piece left in S-02, and no loose stock appeared or vanished
    assert lots_on(page, f"{base}/warehouses/{quote(CO, safe='')}") == ["B3"]


def stand_in_return(tmp_path, loan_number: str, keep: dict[str, int]):
    """#8 (return) does not exist yet: write the return into the e2e database through the service layer.

    Of the loan's tray at the hospital, `keep` ({lot: qty}) goes back to the company warehouse, the rest is consumed.
    """
    import sys

    sys.path.insert(0, str(ROOT))
    from sqlalchemy.orm import Session

    from app.db import make_engine
    from app.models import Document
    from app.repositories import Repositories
    from app.services import documents, inventory

    engine = make_engine(f"sqlite:///{tmp_path}/e2e.db")
    with Session(engine) as s:
        repos = Repositories(s)
        loan = s.query(Document).filter(Document.number == loan_number).one()
        user = SimpleNamespace(id=loan.created_by)
        ret = documents.create_document(
            repos, "return", loan.to_wh, loan.from_wh, user, tray_no=loan.tray_no, loan_id=loan.id
        )
        specs = []
        for b in inventory.tray_content(repos, loan.to_wh, loan.tray_no):
            back = min(keep.get(b.lot, 0), b.qty)
            for qty, dest in ((back, (loan.from_wh, loan.tray_no)), (b.qty - back, ("已使用", None))):
                if qty:
                    specs.append(
                        inventory.MoveSpec(
                            b.item_code, b.lot, b.mfg_date, b.exp_date, qty, (loan.to_wh, loan.tray_no), dest
                        )
                    )
        inventory.post(repos, document=ret, specs=specs, user=user)
        repos.commit()
    engine.dispose()


def test_shortfall_hint_when_a_tray_was_borrowed_from(page: Page, fresh_server, tmp_path):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP",))
    make_tray(page, base, "S-02", first_bind=False, lots=("B1", "B2", "B2"))
    make_tray(page, base, "S-03", first_bind=False, lots=("C1",))

    # S-02 goes out (OUT-0001) and comes back complete (stand-in return)
    open_loan(page, base, "S-02", to="基隆長庚")
    loan_opened(page, base)
    submit_document(page)
    stand_in_return(tmp_path, "OUT-0001", {"B1": 1, "B2": 2})

    # no hint for a tray that never shipped, nor one that came back complete
    open_loan(page, base, "S-03")
    loan_opened(page, base)
    expect(page.get_by_role("heading", name="此盤比上次出貨少了")).to_have_count(0)
    open_loan(page, base, "S-02", to="台北長庚")
    loan_opened(page, base)
    expect(page.get_by_role("heading", name="此盤比上次出貨少了")).to_have_count(0)

    # S-01 borrows one B1 and one B2 from S-02 and ships
    open_loan(page, base, "S-01", to="林口長庚")
    loan_opened(page, base)
    for lot in ("B1", "B2"):
        page.locator("input[name=source_tray]").click()
        page.keyboard.type("S-02")
        page.keyboard.press("Enter")
        scan(page, tray_label(lot))
    submit_document(page)

    # opening S-02 again: what it lacks against OUT-0001, lot by lot
    open_loan(page, base, "S-02", to="基隆長庚")
    loan_opened(page, base)
    expect(page.get_by_role("heading", name="此盤比上次出貨少了")).to_be_visible()
    expect(page.get_by_text("OUT-0001").first).to_be_visible()
    block = page.locator("section", has=page.get_by_role("heading", name="此盤比上次出貨少了"))
    rows = [[c.strip() for c in r.locator("td").all_inner_texts()] for r in block.locator("tbody tr").all()]
    assert [(r[2], r[5]) for r in rows] == [("B1", "1"), ("B2", "1")]
    assert all(r[0] == "A1001" and r[1] == "脊椎椎弓根螺釘" for r in rows)
    # the prefill beside it is what the tray holds now
    assert [(r[2], r[5]) for r in rows_in_last_table(page)] == [("B2", "1")]
    # the hint is a draft-page aid: gone once the loan is submitted
    submit_document(page)
    expect(page.get_by_role("heading", name="此盤比上次出貨少了")).to_have_count(0)


def rows_in_last_table(page: Page) -> list[list[str]]:
    return [
        [c.strip() for c in r.locator("td").all_inner_texts()]
        for r in page.locator("table").last.locator("tbody tr").all()
    ]


def test_an_unlisted_item_borrowed_through_the_panel_keeps_its_source_tray(page: Page, fresh_server):
    """Unlisted items always pass through the reason panel; the source tray typed beside the scan box must survive it."""
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP",))
    # S-02 holds one piece of an item that is not in the master (registered as 未建檔 with a reason)
    new_baseline(page, base, "S-02")
    scan(page, label("UL", gtin=GTIN3))
    page.locator("input[name=reason]").fill("新品尚未建檔")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    submit_document(page)

    open_loan(page, base, "S-01")
    loan_opened(page, base)
    page.locator("input[name=source_tray]").click()
    page.keyboard.type("S-02")
    page.keyboard.press("Enter")
    scan(page, label("UL", gtin=GTIN3))
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    page.locator("input[name=reason]").fill("新品尚未建檔")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    (row,) = rows_with(page, "UL")
    assert "取自出貨盤 S-02" in row[6], f"the source tray was lost: {row[6]!r}"
    submit_document(page)
    assert lots_on(page, tray_url(base, CO, "S-02")) == []  # the piece left S-02


def test_all_three_rules_in_one_urgent_loan_and_the_pages_after(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP", "DROP"))
    make_tray(page, base, "S-02", first_bind=False, lots=("BORROW",))
    stock_loose_at(page, base, "天誠倉", ["ELSEWHERE"])
    open_loan(page, base, "S-01")
    loan_opened(page, base)
    loan_url = page.url

    near = taiwan_today() + timedelta(days=30)
    scan(page, label("NEAR", near))
    expect(page.locator(".error")).to_have_text(REASON_PROMPT)
    page.keyboard.type("急件")
    with page.expect_navigation():
        page.keyboard.press("Enter")
    scan(page, label("ELSEWHERE"))
    expect(page.locator(".error")).to_contain_text("此材料不在")
    drop = page.locator("table tbody tr", has_text="DROP")
    drop.locator("select[name=reason]").select_option("破損")
    with page.expect_navigation():
        drop.get_by_role("button", name="移出此件").click()
    page.locator("input[name=source_tray]").click()
    page.keyboard.type("S-02")
    page.keyboard.press("Enter")
    scan(page, tray_label("BORROW"))
    submit_document(page)

    # a second submit from a stale copy of the page changes nothing
    page.goto(loan_url)
    assert sorted(lots_on(page, tray_url(base, "台北長庚", "S-01"))) == ["BORROW", "KEEP", "NEAR"]
    assert lots_on(page, tray_url(base, CO, "S-02")) == []
    # NEAR was scanned without being in stock: it goes out of loose stock as -1 (negative sums are allowed)
    assert lots_on(page, f"{base}/warehouses/{quote(CO, safe='')}") == ["DROP", "NEAR"]
    page.goto(base + "/trays")
    listed = [r for r in table_rows(page)]
    assert any(r[0] == "S-01" and r[1] == "台北長庚" for r in listed)
    assert not any(r[0] == "S-02" for r in listed)


def test_the_panel_search_round_trip_keeps_the_source_tray_in_a_real_browser(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "S-01", lots=("KEEP",))
    new_baseline(page, base, "S-02")
    scan(page, label("UL", gtin=GTIN3))
    page.locator("input[name=reason]").fill("新品尚未建檔")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    submit_document(page)

    open_loan(page, base, "S-01")
    loan_opened(page, base)
    page.locator("input[name=source_tray]").click()
    page.keyboard.type("S-02")
    page.keyboard.press("Enter")
    scan(page, label("UL", gtin=GTIN3))
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    # the search is a GET: after it the panel is still there and every form still names the source tray
    page.locator("input[name=q]").fill("脊椎")
    with page.expect_navigation():
        page.get_by_role("button", name="搜尋", exact=True).click()
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    assert page.locator("input[name=source_tray][type=hidden]").evaluate_all("els => els.map(e => e.value)") == [
        "S-02"
    ] * page.locator("input[name=source_tray][type=hidden]").count()
    assert page.locator("input[name=source_tray][type=hidden]").count() >= 3  # search, bind (one item), unlisted
    page.locator("input[name=reason]").fill("新品尚未建檔")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    (row,) = rows_with(page, "UL")
    assert "取自出貨盤 S-02" in row[6]
    submit_document(page)
    assert lots_on(page, tray_url(base, CO, "S-02")) == []
