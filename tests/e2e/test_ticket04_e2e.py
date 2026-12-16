"""Ticket #4 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

The scanner gun is emulated the way a keyboard-wedge gun behaves: characters typed into the focused
input, then Enter. Run only these with `uv run pytest -m e2e tests/e2e/test_ticket04_e2e.py`.
"""

import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect
from test_ticket06_e2e import page_update

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
REAL_FIXTURE = (
    ROOT / "tests" / "fixtures" / "ec_report.csv"
)  # items A1001 脊椎椎弓根螺釘, B2002 人工椎間盤
USERNAME, DISPLAY, PASSWORD = "e2e-user", "E2E 倉管", "correct horse battery"

REAL_LABEL = "(01)04719886972191(11)260204(10)25M145"  # the real label from the spec
GTIN = "04719886972191"
GTIN2 = "09876543210982"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_server(workdir: Path):
    db = workdir / "e2e.db"
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{db}",
        "ENV": "dev",
        "SECRET_KEY": "e2e-secret-key-not-for-prod",
    }

    def run(*args):
        return subprocess.run(
            args, cwd=ROOT, env=env, check=True, capture_output=True, text=True
        )

    run(sys.executable, "-m", "alembic", "upgrade", "head")
    run(
        sys.executable,
        "-c",
        "from sqlalchemy.orm import Session\n"
        "from app.config import Settings\n"
        "from app.db import make_engine\n"
        "from app.repositories import Repositories\n"
        "from app.services.accounts import create_user\n"
        "s = Session(make_engine(Settings().database_url))\n"
        f"create_user(Repositories(s), {USERNAME!r}, {DISPLAY!r}, {PASSWORD!r})\n",
    )
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn exited early:\n{proc.stdout.read()}")
        try:
            if httpx.get(base + "/login", timeout=1).status_code == 200:
                return base, proc
        except httpx.TransportError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("uvicorn did not come up")


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture
def fresh_server(tmp_path):
    """An empty database per test, so document numbers and quantities are exact."""
    base, proc = _start_server(tmp_path)
    try:
        yield base
    finally:
        _stop(proc)


# ----------------------------------------------------------------- page helpers


def login(page: Page, base: str):
    page.goto(base + "/login")
    page.fill("input[name=username]", USERNAME)
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    expect(page).to_have_url(base + "/")


def nav(page: Page, name: str):
    page.locator("nav").get_by_role("link", name=name, exact=True).click()


def upload_master(page: Page, base: str):
    nav(page, "品項")
    expect(page).to_have_url(base + "/items")
    page.set_input_files(
        "input[type=file]",
        files={
            "name": "ec_report.csv",
            "mimeType": "text/csv",
            "buffer": REAL_FIXTURE.read_bytes(),
        },
    )
    page.get_by_role("button", name="上傳匯入").click()
    expect(page.locator(".success")).to_have_text("匯入完成：新增 2、更新 0")


def scan_box(page: Page):
    return page.locator("input[name=raw]:not([type=hidden])")


def scan(page: Page, text: str):
    """Emulate the gun: type into whatever has focus (no click, no fill), then Enter."""
    expect(scan_box(page)).to_be_focused()
    page.keyboard.type(text)
    with page_update(page):
        page.keyboard.press("Enter")


def open_new_inbound(
    page: Page, base: str, supplier: str | None = None, company: str | None = None
):
    nav(page, "入庫")
    expect(page).to_have_url(base + "/inbound")
    if supplier:
        page.select_option("select[name=from_wh]", supplier)
    if company:
        page.select_option("select[name=to_wh]", company)
    page.get_by_role("button", name="開立入庫單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/inbound/\d+$"))


def line_rows(page: Page):
    # the scanned-lines table is the last table on the page (the bind panel's search results come first)
    return page.locator("table").last.locator("tbody tr")


def line_cells(page: Page, index: int) -> list[str]:
    row = line_rows(page).nth(index)
    return [c.strip() for c in row.locator("td").all_inner_texts()]


def line_qtys(page: Page) -> list[str]:
    return [
        line_rows(page).nth(i).locator("input[name=qty]").input_value()
        for i in range(line_rows(page).count())
    ]


def table_rows(page: Page) -> list[list[str]]:
    return [
        [c.strip() for c in row.locator("td").all_inner_texts()]
        for row in page.locator("table tbody tr").all()
    ]


def bind_first_label(page: Page, label: str = REAL_LABEL, search: str = "脊椎"):
    """Scan an unbound GTIN, search the master, bind it to A1001 through the panel."""
    scan(page, label)
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    page.locator("input[name=q]").fill(search)
    page.get_by_role("button", name="搜尋", exact=True).click()
    with page_update(page):
        page.locator("table tbody tr", has_text="A1001").get_by_role(
            "button", name="綁定並加入"
        ).click()


# ----------------------------------------------------------------- tests


def test_full_inbound_journey_with_a_scanner_gun(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)

    # --- open 入庫 from the nav; default pairing: 冠亞倉 -> 冠亞暫存倉, no notice
    nav(page, "入庫")
    expect(page).to_have_url(base + "/inbound")
    expect(page.get_by_role("heading", name="入庫", exact=True)).to_be_visible()
    expect(page.locator("select[name=to_wh] option").first).to_have_text(
        "自動帶出配對倉庫"
    )
    expect(page.locator("select[name=from_wh] option")).to_have_text(
        ["冠亞倉", "天誠倉"]
    )
    expect(page.locator("select[name=to_wh] option")).to_have_text(
        ["自動帶出配對倉庫", "冠亞暫存倉", "天誠寄存倉"]
    )
    expect(page.get_by_text("尚無入庫單。")).to_be_visible()
    page.get_by_role("button", name="開立入庫單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/inbound/\d+$"))
    detail_url = page.url
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"IN-0001\s+草稿")
    )
    expect(page.get_by_text("冠亞倉 → 冠亞暫存倉")).to_be_visible()
    expect(page.get_by_text("配對的倉庫不同")).to_have_count(0)
    expect(scan_box(page)).to_be_focused()  # autofocus: the gun can fire straight away
    expect(page.get_by_text("尚未掃描任何材料。")).to_be_visible()

    # --- a broken scan shows a Chinese error and adds nothing
    scan(page, "hello")
    expect(page.locator(".error")).to_contain_text("無法辨識條碼格式")
    expect(page.get_by_text("尚未掃描任何材料。")).to_be_visible()

    # --- first sight of the real label: GTIN unbound -> bind through the panel
    scan(page, REAL_LABEL)
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    expect(page.get_by_text(f"GTIN {GTIN}，批號 25M145")).to_be_visible()
    expect(page.get_by_text("尚未掃描任何材料。")).to_be_visible()  # nothing added yet
    page.locator("input[name=q]").fill("不存在的品項")
    page.get_by_role("button", name="搜尋", exact=True).click()
    expect(page.get_by_text("找不到符合的品項。")).to_be_visible()
    page.locator("input[name=q]").fill("脊椎")
    page.get_by_role("button", name="搜尋", exact=True).click()
    expect(page.locator("table tbody tr", has_text="A1001")).to_be_visible()
    expect(page.locator("table tbody tr", has_text="B2002")).to_have_count(0)
    with page_update(page):
        page.locator("table tbody tr", has_text="A1001").get_by_role(
            "button", name="綁定並加入"
        ).click()
    assert line_cells(page, 0)[:5] == [
        "A1001",
        "脊椎椎弓根螺釘",
        "25M145",
        "2026-02-04",
        "",
    ]
    assert line_qtys(page) == ["1"]
    expect(scan_box(page)).to_be_focused()

    # --- the same GTIN is now recognised; scanner format with ]C1 prefix and no brackets
    scan(page, "]C1" + "0104719886972191" + "11260204" + "1025M145")
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_have_count(0)
    assert line_qtys(page) == ["1", "1"]  # one scan = one piece, per scan
    # a second lot, bracket format with spaces, with an expiry date
    scan(page, "(01) 04719886972191 (10) LOT2 (17) 301231")
    assert line_cells(page, 2)[:5] == [
        "A1001",
        "脊椎椎弓根螺釘",
        "LOT2",
        "",
        "2030-12-31",
    ]
    scan(page, "(01)04719886972191(10)LOT3")  # this one gets deleted below
    assert line_rows(page).count() == 4

    # --- an unlisted item: bind panel again, but register it as 未建檔 with a reason
    scan(page, f"(01){GTIN2}(10)X9")
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    panel_url = page.url
    page.get_by_role(
        "button", name="以未建檔品項登錄"
    ).click()  # empty: the browser refuses (required)
    expect(page).to_have_url(panel_url)  # still the panel, nothing sent
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    assert line_rows(page).count() == 4
    page.locator("input[name=reason]").fill(
        "   "
    )  # whitespace passes `required`; the server must refuse it
    page.get_by_role("button", name="以未建檔品項登錄").click()
    expect(page.locator(".error")).to_contain_text("請填寫原因")
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    assert line_rows(page).count() == 4
    page.locator("input[name=reason]").fill("新品尚未建檔")
    with page_update(page):
        page.get_by_role("button", name="以未建檔品項登錄").click()
    assert line_rows(page).count() == 5
    cells = line_cells(page, 4)
    assert (
        cells[0] == f"UNREG-{GTIN2}"
        and cells[1] == "未建檔品項"
        and cells[2] == "X9"
        and "新品尚未建檔" in cells
    )

    # --- edit a quantity (a multi-piece pack), including refused values
    first = line_rows(page).nth(0)
    first.locator("input[name=qty]").fill("5")
    with page_update(page):
        first.get_by_role("button", name="改數量").click()
    assert line_qtys(page)[0] == "5"
    for bad in ("0", "-2", "1.5", "abc"):
        line_rows(page).nth(0).locator("input[name=qty]").fill(bad)
        with page_update(page):
            line_rows(page).nth(0).get_by_role("button", name="改數量").click()
        expect(page.locator(".error")).to_contain_text("數量必須是 1 到")
        assert line_qtys(page)[0] == "5", bad  # nothing changed

    # --- delete the LOT3 draft line
    lot3 = page.locator("table tbody tr", has_text="LOT3")
    with page_update(page):
        lot3.get_by_role("button", name="刪除").click()
    expect(page.locator("table tbody tr", has_text="LOT3")).to_have_count(0)
    assert line_rows(page).count() == 4

    # --- stale tabs: loaded while the document was still a draft
    stale = [page.context.new_page() for _ in range(3)]
    for p in stale:
        p.goto(detail_url)

    # --- before submitting, nothing is in the warehouse yet
    page.goto(base + "/warehouses/冠亞暫存倉")
    expect(page.get_by_text("尚無庫存。")).to_be_visible()
    page.goto(detail_url)

    # --- submit: the page locks
    with page_update(page):
        page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"IN-0001\s+已送出")
    )
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()
    expect(page.get_by_role("button", name="送出", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="改數量")).to_have_count(0)
    expect(page.get_by_role("button", name="刪除")).to_have_count(0)
    expect(scan_box(page)).to_have_count(0)

    # --- a stale tab tries to submit again: refused, nothing doubles
    stale[0].get_by_role("button", name="送出", exact=True).click()
    expect(stale[0].locator(".error")).to_contain_text("單據已送出")
    # ... to edit a quantity
    stale[1].locator("table tbody tr").nth(1).locator("input[name=qty]").fill("9")
    stale[1].locator("table tbody tr").nth(1).get_by_role(
        "button", name="改數量"
    ).click()
    expect(stale[1].locator(".error")).to_contain_text("單據已送出，不能再修改")
    # ... to delete a line
    stale[2].locator("table tbody tr").nth(1).get_by_role("button", name="刪除").click()
    expect(stale[2].locator(".error")).to_contain_text("單據已送出，不能再修改")
    # ... and to scan more (a plain POST with the right Origin, as a replayed request would)
    resp = page.request.post(
        detail_url + "/scan",
        form={"raw": "(01)04719886972191(10)LATE"},
        headers={"Origin": base},
        max_redirects=0,
    )
    assert resp.status == 409 and "單據已送出" in resp.text()
    page.goto(detail_url)
    assert line_rows(page).count() == 4

    # --- company warehouse content: per item and lot, separate lots separate rows
    page.get_by_role("link", name="查看 冠亞暫存倉 庫存").click()
    expect(page).to_have_url(re.compile(r"/warehouses/"))
    expect(page.get_by_role("heading", level=1)).to_have_text("冠亞暫存倉")
    rows = table_rows(page)
    assert rows == [
        [
            "A1001",
            "脊椎椎弓根螺釘",
            "25M145",
            "2026-02-04",
            "",
            "6",
        ],  # 5 (edited) + 1 (second scan)
        ["A1001", "脊椎椎弓根螺釘", "LOT2", "", "2030-12-31", "1"],
        [f"UNREG-{GTIN2}", "未建檔品項", "X9", "", "", "1"],
    ]
    page.get_by_role("link", name="所有公司倉庫").click()
    expect(page).to_have_url(base + "/warehouses")
    page.get_by_role("link", name="天誠寄存倉").click()
    expect(page.get_by_text("尚無庫存。")).to_be_visible()

    # --- override the pairing: notice on the document, stock lands in the chosen warehouse
    open_new_inbound(page, base, supplier="冠亞倉", company="天誠寄存倉")
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"IN-0002\s+草稿")
    )
    expect(page.get_by_text("配對的倉庫不同")).to_be_visible()
    expect(page.locator(".error")).to_contain_text("天誠寄存倉")
    expect(page.locator(".error")).to_contain_text("配對倉庫是「冠亞暫存倉」")
    # The gun's terminator is the Enter that `scan` presses. (The old text ended in "\r" as well, which typed
    # one Enter and then pressed another: two submits, and under load the first navigation was aborted.)
    scan(
        page, "]C1" + "01047198869721911126020410" + "25M145"
    )  # bound already: added straight away
    assert line_cells(page, 0)[:3] == ["A1001", "脊椎椎弓根螺釘", "25M145"]
    page.reload()
    expect(
        page.get_by_text("配對的倉庫不同")
    ).to_be_visible()  # the notice is kept on the document
    with page_update(page):
        page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_text("配對的倉庫不同")).to_be_visible()
    page.get_by_role("link", name="查看 天誠寄存倉 庫存").click()
    assert table_rows(page) == [
        ["A1001", "脊椎椎弓根螺釘", "25M145", "2026-02-04", "", "1"]
    ]
    page.goto(base + "/warehouses/冠亞暫存倉")  # the first warehouse is unchanged
    assert [r[-1] for r in table_rows(page)] == ["6", "1", "1"]

    # --- the document list shows both, newest first, both submitted
    nav(page, "入庫")
    assert [[c for c in r[:1] + r[-2:]] for r in table_rows(page)] == [
        ["IN-0002", "天誠寄存倉", "已送出"],
        ["IN-0001", "冠亞暫存倉", "已送出"],
    ]
    page.get_by_role("link", name="IN-0001").click()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()


def test_tiancheng_supplier_defaults_to_its_own_paired_warehouse(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    open_new_inbound(page, base, supplier="天誠倉")
    expect(page.get_by_text("天誠倉 → 天誠寄存倉")).to_be_visible()
    expect(page.get_by_text("配對的倉庫不同")).to_have_count(0)
    # choosing the paired warehouse explicitly is not an override either
    open_new_inbound(page, base, supplier="天誠倉", company="天誠寄存倉")
    expect(page.get_by_text("配對的倉庫不同")).to_have_count(0)
    open_new_inbound(page, base, supplier="天誠倉", company="冠亞暫存倉")
    expect(page.get_by_text("配對的倉庫不同")).to_be_visible()


def test_double_clicking_submit_moves_the_stock_once(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    open_new_inbound(page, base)
    bind_first_label(page)
    scan(page, "(01)04719886972191(10)L1")
    page.get_by_role("button", name="送出", exact=True).dblclick()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile(r"已送出"))
    page.goto(base + "/warehouses/冠亞暫存倉")
    assert [r[-1] for r in table_rows(page)] == [
        "1",
        "1",
    ]  # 25M145 and L1, one piece each
    # the Back button replays the old draft form; sending it again is refused
    page.go_back()
    page.reload()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()


def test_html_in_scans_reasons_and_names_is_inert_in_a_real_browser(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    page.on(
        "dialog",
        lambda d: (_ for _ in ()).throw(AssertionError(f"script ran: {d.message}")),
    )
    title_before = None
    open_new_inbound(page, base)
    title_before = page.title()
    # no "(" in the payload: it would end a bracketed lot
    payload = '"><img src=x onerror=document.title=1><script>document.title=2</script>'
    bind_first_label(page, f"(01){GTIN}(10){payload}")
    scan(
        page, f"(01){GTIN2}(10){payload}"
    )  # unlisted: the raw text is echoed into hidden inputs
    page.locator("input[name=reason]").fill(payload)
    with page_update(page):
        page.get_by_role("button", name="以未建檔品項登錄").click()
    page.wait_for_timeout(300)
    assert (
        page.locator("img[src=x]").count() == 0
        and page.locator("main script").count() == 0
    )
    assert page.title() == title_before and "批號追蹤 PoC" in page.title()
    assert (
        payload in line_cells(page, 0)[2]
        and payload in line_cells(page, 1)[-1]
        or payload in " ".join(line_cells(page, 1))
    )
    with page_update(page):
        page.get_by_role("button", name="送出", exact=True).click()
    page.get_by_role("link", name="查看 冠亞暫存倉 庫存").click()
    page.wait_for_timeout(300)
    assert page.locator("img[src=x]").count() == 0 and "批號追蹤 PoC" in page.title()
    assert any(payload in cell for row in table_rows(page) for cell in row)


def test_anonymous_visitors_and_a_logged_out_session_are_sent_to_login(
    page: Page, fresh_server
):
    base = fresh_server
    for path in ("/inbound", "/inbound/1", "/warehouses", "/warehouses/冠亞暫存倉"):
        page.goto(base + path)
        expect(page).to_have_url(base + "/login")
        expect(page.locator("nav")).to_have_count(0)
    r = httpx.post(
        base + "/inbound",
        data={"from_wh": "冠亞倉"},
        headers={"Origin": base},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/login"
    login(page, base)
    page.goto(base + "/inbound")
    page.get_by_role("button", name="登出").click()
    page.goto(base + "/inbound")
    expect(page).to_have_url(base + "/login")


def test_a_cross_site_post_to_inbound_is_refused_by_the_server(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    r = page.request.post(
        base + "/inbound",
        form={"from_wh": "冠亞倉", "to_wh": ""},
        headers={"Origin": "http://evil.example"},
        max_redirects=0,
    )
    assert r.status == 403
    nav(page, "入庫")
    expect(page.get_by_text("尚無入庫單。")).to_be_visible()


def test_a_bind_from_a_stale_tab_after_submit_is_refused_and_binds_nothing(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    open_new_inbound(page, base)
    detail_url = page.url
    scan(page, f"(01){GTIN2}(10)X9")
    page.locator("input[name=reason]").fill("新品尚未建檔")
    with page_update(page):
        page.get_by_role("button", name="以未建檔品項登錄").click()

    # a second tab, still a draft, is showing the bind panel for the real label
    stale = page.context.new_page()
    stale.goto(detail_url)
    scan(stale, REAL_LABEL)
    stale.locator("input[name=q]").fill("脊椎")
    stale.get_by_role("button", name="搜尋", exact=True).click()
    expect(stale.locator("table tbody tr", has_text="A1001")).to_be_visible()

    # the first tab submits
    page.goto(detail_url)
    with page_update(page):
        page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()

    # the stale tab binds: refused, in Chinese, and the GTIN stays unbound
    stale.locator("table tbody tr", has_text="A1001").get_by_role(
        "button", name="綁定並加入"
    ).click()
    expect(stale.locator(".error")).to_contain_text("單據已送出")
    open_new_inbound(page, base)
    scan(page, REAL_LABEL)
    expect(
        page.get_by_role("heading", name="新的條碼：請綁定品項")
    ).to_be_visible()  # still unbound
    assert (
        page.locator("table tbody tr", has_text="A1001").count() == 1
    )  # offered for binding again
    page.goto(base + "/warehouses/冠亞暫存倉")
    assert [r[-1] for r in table_rows(page)] == ["1"]  # only the unlisted X9 piece


def test_a_quantity_typed_but_not_saved_holds_the_submit_back(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    open_new_inbound(page, base)
    bind_first_label(page)
    qty = line_rows(page).nth(0).locator("input[name=qty]")

    qty.fill("5")
    page.get_by_role("button", name="送出", exact=True).click()

    expect(page.get_by_text("紅框的數量改了還沒存")).to_be_visible()
    expect(page.get_by_role("heading", level=1)).to_contain_text("草稿")
    with page_update(page):
        line_rows(page).nth(0).get_by_role("button", name="改數量").click()
    with page_update(page):
        page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_contain_text("已送出")
