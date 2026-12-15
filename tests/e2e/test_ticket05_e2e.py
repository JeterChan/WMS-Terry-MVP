"""Ticket #5 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

The scanner gun is emulated as a keyboard wedge: characters typed into the focused input, then Enter.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket05_e2e.py`.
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

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
REAL_FIXTURE = (
    ROOT / "tests" / "fixtures" / "ec_report.csv"
)  # items A1001 脊椎椎弓根螺釘, B2002 人工椎間盤
USERNAME, DISPLAY, PASSWORD = "e2e-user", "E2E 倉管", "correct horse battery"

REAL_LABEL = "(01)04719886972191(11)260204(10)25M145"  # the real label from the spec
GTIN = "04719886972191"
GTIN_B = "09876543210982"  # bound to B2002 through the panel
GTIN_UNLISTED = "00000000000017"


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
    with page.expect_navigation():
        page.keyboard.press("Enter")


def bind_via_panel(page: Page, label: str, search: str, item_code: str):
    """Scan an unbound GTIN, search the master, bind it to `item_code` through the panel."""
    scan(page, label)
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    page.locator("input[name=q]").fill(search)
    page.get_by_role("button", name="搜尋", exact=True).click()
    with page.expect_navigation():
        page.locator("table tbody tr", has_text=item_code).get_by_role(
            "button", name="綁定並加入"
        ).click()


def line_rows(page: Page):
    # the scanned-lines table is the last table on the page (the bind panel's search results come first)
    return page.locator("table").last.locator("tbody tr")


def line_cells(page: Page, index: int) -> list[str]:
    return [
        c.strip() for c in line_rows(page).nth(index).locator("td").all_inner_texts()
    ]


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


def open_new_baseline(
    page: Page,
    base: str,
    tray_no: str,
    company: str | None = None,
    *,
    nav_first: bool = True,
):
    if nav_first:
        nav(page, "期初")
    expect(page).to_have_url(base + "/baseline")
    if company:
        page.select_option("select[name=to_wh]", company)
    page.fill("input[name=tray_no]", tray_no)
    page.get_by_role("button", name="開立期初單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/baseline/\d+$"))


def submit_document(page: Page):
    with page.expect_navigation():
        page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()


# ----------------------------------------------------------------- tests


def test_full_baseline_journey_with_a_scanner_gun(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)

    # --- loose stock first: two pieces of LOOSE1 arrive by a normal inbound (binds the real GTIN on the way)
    nav(page, "入庫")
    page.get_by_role("button", name="開立入庫單").click()
    bind_via_panel(page, f"(01){GTIN}(10)LOOSE1", "脊椎", "A1001")
    scan(page, f"(01){GTIN}(10)LOOSE1")
    submit_document(page)

    # --- open 期初 from the nav
    nav(page, "期初")
    expect(page).to_have_url(base + "/baseline")
    expect(page.get_by_role("heading", name="期初", exact=True)).to_be_visible()
    expect(page.locator("select[name=to_wh] option")).to_have_text(
        ["冠亞暫存倉", "天誠寄存倉"]
    )
    expect(page.get_by_text("尚無期初單。")).to_be_visible()
    expect(page.locator("input[name=tray_no]")).to_be_visible()

    # --- the browser itself blocks an empty tray number; the server refuses a blank one
    page.get_by_role("button", name="開立期初單").click()
    expect(page).to_have_url(base + "/baseline")
    page.fill("input[name=tray_no]", "   ")
    page.get_by_role("button", name="開立期初單").click()
    expect(page.locator(".error")).to_have_text("請輸入出貨盤編號")
    expect(page.get_by_text("尚無期初單。")).to_be_visible()

    # --- create BASE-0001 for a company warehouse and a hand-typed tray number
    page.select_option("select[name=to_wh]", "冠亞暫存倉")
    page.fill("input[name=tray_no]", " S-01 ")
    page.get_by_role("button", name="開立期初單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/baseline/\d+$"))
    detail_url = page.url
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"BASE-0001\s+草稿")
    )
    expect(page.get_by_text("期初 → 冠亞暫存倉・出貨盤 S-01")).to_be_visible()
    expect(scan_box(page)).to_be_focused()  # the gun can fire straight away
    expect(page.get_by_text("尚未掃描任何材料。")).to_be_visible()

    # --- scans: the real label (bound), the same piece again (adds, never "confirms"), other lots
    scan(page, REAL_LABEL)
    assert line_cells(page, 0)[:5] == [
        "A1001",
        "脊椎椎弓根螺釘",
        "25M145",
        "2026-02-04",
        "",
    ]
    scan(page, REAL_LABEL)
    assert line_qtys(page) == ["1", "1"]
    scan(
        page, "]C1" + f"01{GTIN}10LOTB" + "\x1d" + "17301231"
    )  # raw gun output with prefix and separator
    assert line_cells(page, 2)[:5] == [
        "A1001",
        "脊椎椎弓根螺釘",
        "LOTB",
        "",
        "2030-12-31",
    ]
    scan(page, f"(01) {GTIN} (10) LOTC")  # deleted below
    assert line_rows(page).count() == 4

    # --- an unbound GTIN: the binding panel, search, bind to B2002
    bind_via_panel(page, f"(01){GTIN_B}(10)Y1", "人工", "B2002")
    assert line_cells(page, 4)[:3] == ["B2002", "人工椎間盤", "Y1"]
    scan(page, f"(01){GTIN_B}(10)Y1")  # now recognised, no panel
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_have_count(0)
    assert line_rows(page).count() == 6

    # --- an unlisted GTIN: needs a reason (browser required, then server for blanks), then 未建檔
    scan(page, f"(01){GTIN_UNLISTED}(10)Z9")
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    page.get_by_role("button", name="以未建檔品項登錄").click()
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    page.locator("input[name=reason]").fill("   ")
    page.get_by_role("button", name="以未建檔品項登錄").click()
    expect(page.locator(".error")).to_contain_text("請填寫原因")
    assert line_rows(page).count() == 6
    page.locator("input[name=reason]").fill("新品尚未建檔")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    assert line_rows(page).count() == 7
    cells = line_cells(page, 6)
    assert (
        cells[0] == f"UNREG-{GTIN_UNLISTED}"
        and cells[1] == "未建檔品項"
        and cells[2] == "Z9"
        and "新品尚未建檔" in cells
    )

    # --- edit a quantity (a multi-piece pack): refused values keep it, then 4
    first = line_rows(page).nth(0)
    for bad in ("0", "-2", "1.5", "abc"):
        first.locator("input[name=qty]").fill(bad)
        first.get_by_role("button", name="改數量").click()
        expect(page.locator(".error")).to_contain_text("數量必須是 1 到")
        assert line_qtys(page)[0] == "1", bad
        first = line_rows(page).nth(0)
    first.locator("input[name=qty]").fill("4")
    with page.expect_navigation():
        first.get_by_role("button", name="改數量").click()
    assert line_qtys(page)[0] == "4"

    # --- delete the LOTC row
    with page.expect_navigation():
        page.locator("table tbody tr", has_text="LOTC").get_by_role(
            "button", name="刪除"
        ).click()
    expect(page.locator("table tbody tr", has_text="LOTC")).to_have_count(0)
    assert line_rows(page).count() == 6

    # --- three stale tabs loaded while the document is still a draft
    stale = [page.context.new_page() for _ in range(3)]
    for p in stale:
        p.goto(detail_url)

    # --- before the submit nothing has reached any tray
    page.goto(base + "/trays")
    expect(page.get_by_text("尚無出貨盤。")).to_be_visible()
    page.goto(base + "/warehouses/冠亞暫存倉/trays/S-01")
    expect(page.get_by_text("尚無內容。")).to_be_visible()
    page.goto(detail_url)

    # --- submit: locks the page and offers the tray content
    submit_document(page)
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"BASE-0001\s+已送出")
    )
    expect(page.get_by_role("button", name="送出", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="改數量")).to_have_count(0)
    expect(page.get_by_role("button", name="刪除")).to_have_count(0)
    expect(scan_box(page)).to_have_count(0)

    # --- editing after submit is refused: stale tabs and a replayed POST
    stale[0].get_by_role("button", name="送出", exact=True).click()
    expect(stale[0].locator(".error")).to_contain_text("單據已送出")
    stale[1].locator("table tbody tr").nth(1).locator("input[name=qty]").fill("9")
    stale[1].locator("table tbody tr").nth(1).get_by_role(
        "button", name="改數量"
    ).click()
    expect(stale[1].locator(".error")).to_contain_text("單據已送出，不能再修改")
    stale[2].locator("table tbody tr").nth(1).get_by_role("button", name="刪除").click()
    expect(stale[2].locator(".error")).to_contain_text("單據已送出，不能再修改")
    resp = page.request.post(
        detail_url + "/scan",
        form={"raw": f"(01){GTIN}(10)LATE"},
        headers={"Origin": base},
        max_redirects=0,
    )
    assert resp.status == 409 and "單據已送出" in resp.text()
    page.goto(detail_url)
    assert line_rows(page).count() == 6

    # --- the tray content page, by item and lot; loose stock is not mixed in
    page.get_by_role("link", name="查看出貨盤 S-01 內容").click()
    expect(page).to_have_url(re.compile(r"/warehouses/.+/trays/S-01$"))
    expect(page.get_by_role("heading", level=1)).to_have_text("出貨盤 S-01")
    expect(
        page.get_by_text("冠亞暫存倉（只列這個出貨盤內的材料，不含散貨）")
    ).to_be_visible()
    assert table_rows(page) == [
        ["A1001", "脊椎椎弓根螺釘", "25M145", "2026-02-04", "", "5"],  # 4 (edited) + 1
        ["A1001", "脊椎椎弓根螺釘", "LOTB", "", "2030-12-31", "1"],
        ["B2002", "人工椎間盤", "Y1", "", "", "2"],
        [f"UNREG-{GTIN_UNLISTED}", "未建檔品項", "Z9", "", "", "1"],
    ]
    expect(page.get_by_text("LOOSE1")).to_have_count(0)
    expect(page.get_by_text("LOTC")).to_have_count(0)

    # --- the tray in /trays: where it is, lots and pieces; the row links back to the same page
    page.get_by_role("link", name="所有出貨盤").click()
    expect(page).to_have_url(base + "/trays")
    assert table_rows(page) == [["S-01", "冠亞暫存倉", "4", "9"]]
    page.get_by_role("link", name="S-01").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("出貨盤 S-01")

    # --- look one tray up by number
    page.goto(base + "/trays")
    page.fill("input[name=q]", "  S-01 ")
    page.get_by_role("button", name="查詢").click()
    assert table_rows(page) == [["S-01", "冠亞暫存倉", "4", "9"]]
    page.fill("input[name=q]", "S-99")
    page.get_by_role("button", name="查詢").click()
    expect(page.get_by_text("找不到出貨盤 S-99。")).to_be_visible()
    page.get_by_role("link", name="全部").click()
    assert len(table_rows(page)) == 1

    # --- the warehouse page: its loose stock row is exactly what the inbound made it (2 pieces)
    page.goto(base + "/warehouses/冠亞暫存倉")
    rows = table_rows(page)
    assert ["A1001", "脊椎椎弓根螺釘", "LOOSE1", "", "", "2"] in rows
    assert [
        "A1001",
        "脊椎椎弓根螺釘",
        "25M145",
        "2026-02-04",
        "",
        "5",
    ] in rows  # the tray is stock of the warehouse too
    page.goto(base + "/warehouses/天誠寄存倉")
    expect(page.get_by_text("尚無庫存。")).to_be_visible()

    # --- the document list of 期初
    nav(page, "期初")
    assert table_rows(page) == [["BASE-0001", "冠亞暫存倉", "S-01", "已送出"]]
    page.get_by_role("link", name="BASE-0001").click()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()


def test_a_second_baseline_adds_and_the_same_number_in_another_warehouse_is_a_separate_tray(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)

    nav(page, "期初")
    page.fill("input[name=tray_no]", "S1")
    page.get_by_role("button", name="開立期初單").click()
    bind_via_panel(page, REAL_LABEL, "脊椎", "A1001")
    submit_document(page)

    open_new_baseline(page, base, "S1")  # the same tray again: adds
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"BASE-0002\s+草稿")
    )
    scan(page, REAL_LABEL)
    scan(page, f"(01){GTIN}(10)NEW")
    submit_document(page)

    open_new_baseline(
        page, base, "S1", "天誠寄存倉"
    )  # the same number in the other warehouse
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"BASE-0003\s+草稿")
    )
    expect(page.get_by_text("期初 → 天誠寄存倉・出貨盤 S1")).to_be_visible()
    scan(page, REAL_LABEL)
    submit_document(page)

    page.goto(base + "/trays")
    assert table_rows(page) == [
        ["S1", "冠亞暫存倉", "2", "3"],
        ["S1", "天誠寄存倉", "1", "1"],
    ]
    page.fill("input[name=q]", "S1")
    page.get_by_role("button", name="查詢").click()
    assert len(table_rows(page)) == 2
    page.locator("table tbody tr", has_text="冠亞暫存倉").get_by_role(
        "link", name="S1"
    ).click()
    assert table_rows(page) == [
        ["A1001", "脊椎椎弓根螺釘", "25M145", "2026-02-04", "", "2"],
        ["A1001", "脊椎椎弓根螺釘", "NEW", "", "", "1"],
    ]
    page.go_back()
    page.locator("table tbody tr", has_text="天誠寄存倉").get_by_role(
        "link", name="S1"
    ).click()
    assert table_rows(page) == [
        ["A1001", "脊椎椎弓根螺釘", "25M145", "2026-02-04", "", "1"]
    ]

    nav(page, "期初")
    assert [r[0] for r in table_rows(page)] == ["BASE-0003", "BASE-0002", "BASE-0001"]


def test_double_clicking_submit_fills_the_tray_once(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    nav(page, "期初")
    page.fill("input[name=tray_no]", "D1")
    page.get_by_role("button", name="開立期初單").click()
    bind_via_panel(page, REAL_LABEL, "脊椎", "A1001")
    scan(page, f"(01){GTIN}(10)L1")
    page.get_by_role("button", name="送出", exact=True).dblclick()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile(r"已送出"))
    page.goto(base + "/warehouses/冠亞暫存倉/trays/D1")
    assert [r[-1] for r in table_rows(page)] == [
        "1",
        "1",
    ]  # 25M145 and L1, one piece each
    # the Back button replays the old draft form; it is refused
    page.go_back()
    page.go_back()
    page.reload()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()
    page.goto(base + "/trays")
    assert table_rows(page) == [["D1", "冠亞暫存倉", "2", "2"]]


def test_html_in_the_tray_number_lots_and_reasons_is_inert_in_a_real_browser(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    page.on(
        "dialog",
        lambda d: (_ for _ in ()).throw(AssertionError(f"script ran: {d.message}")),
    )
    title_before = page.title()
    tray_no = '"><img src=x onerror=document.title=1>'
    payload = '"><img src=x onerror=document.title=2><script>document.title=3</script>'
    nav(page, "期初")
    page.fill("input[name=tray_no]", tray_no)
    page.get_by_role("button", name="開立期初單").click()
    scan(page, f"(01){GTIN}(10){payload}")  # unlisted: echoed into hidden inputs
    page.locator("input[name=reason]").fill(payload)
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    submit_document(page)
    for url in ("/baseline", "/trays", "/warehouses/冠亞暫存倉"):
        page.goto(base + url)
        page.wait_for_timeout(200)
        assert (
            page.locator("img[src=x]").count() == 0
            and page.locator("main script").count() == 0
        ), url
        assert (
            "批號追蹤 PoC" in page.title()
            or "出貨盤" in page.title()
            or "庫存" in page.title()
        )
    page.goto(base + "/trays")
    page.get_by_role("link", name=tray_no).click()
    page.wait_for_timeout(300)
    assert (
        page.locator("img[src=x]").count() == 0
        and page.locator("main script").count() == 0
    )
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {tray_no}")
    assert any(payload in cell for row in table_rows(page) for cell in row)
    page.goto(base + "/trays")
    page.fill("input[name=q]", "nope" + tray_no)
    page.get_by_role("button", name="查詢").click()
    assert page.locator("img[src=x]").count() == 0
    assert title_before.endswith("批號追蹤 PoC") or "批號追蹤 PoC" in page.title()


@pytest.mark.parametrize(
    "tray_no",
    [
        "A/B",
        "a?b#c",
        "100%",
        "50%25",
        "%2e%2e",
        "S1/",
        "a b",
        "冠亞#1",
        "&amp;",
        "a+b",
        "..",
        ".",
        "S1/../S2",
        "./S1",
        "...",
        ".%2e",
        "%2e.",
        "%2e",
        "%2E%2E",
        "S1.",
        "..%2f",
        "S1/..",
        "/..",
        "..\\",
    ],
)
def test_every_hand_typed_tray_number_can_be_opened_from_the_listing_in_a_real_browser(
    page: Page, fresh_server, tray_no
):
    base = fresh_server
    login(page, base)
    nav(page, "期初")
    page.fill("input[name=tray_no]", tray_no)
    page.get_by_role("button", name="開立期初單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/baseline/\d+$"))
    scan(page, f"(01){GTIN}(10)ONLY")
    page.locator("input[name=reason]").fill("新品")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    submit_document(page)
    # from the finished document
    page.get_by_role("link", name=f"查看出貨盤 {tray_no} 內容").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {tray_no}")
    assert [r[2] for r in table_rows(page)] == ["ONLY"]
    # from the listing, and through the lookup box
    page.goto(base + "/trays")
    page.get_by_role("link", name=tray_no, exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {tray_no}")
    assert [r[2] for r in table_rows(page)] == ["ONLY"]
    page.goto(base + "/trays")
    page.fill("input[name=q]", tray_no)
    page.get_by_role("button", name="查詢").click()
    assert [r[:2] for r in table_rows(page)] == [[tray_no, "冠亞暫存倉"]]


def test_anonymous_visitors_and_a_logged_out_session_are_sent_to_login(
    page: Page, fresh_server
):
    base = fresh_server
    for path in (
        "/baseline",
        "/baseline/1",
        "/trays",
        "/trays?q=S1",
        "/warehouses/冠亞暫存倉/trays/S1",
    ):
        page.goto(base + path)
        expect(page).to_have_url(base + "/login")
        expect(page.locator("nav")).to_have_count(0)
    r = httpx.post(
        base + "/baseline",
        data={"to_wh": "冠亞暫存倉", "tray_no": "S1"},
        headers={"Origin": base},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/login"
    login(page, base)
    page.goto(base + "/baseline")
    page.get_by_role("button", name="登出").click()
    for path in ("/baseline", "/trays"):
        page.goto(base + path)
        expect(page).to_have_url(base + "/login")


def test_a_cross_site_post_to_baseline_is_refused_by_the_server(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    r = page.request.post(
        base + "/baseline",
        form={"to_wh": "冠亞暫存倉", "tray_no": "EVIL"},
        headers={"Origin": "http://evil.example"},
        max_redirects=0,
    )
    assert r.status == 403
    nav(page, "期初")
    expect(page.get_by_text("尚無期初單。")).to_be_visible()
    page.goto(base + "/trays")
    expect(page.get_by_text("尚無出貨盤。")).to_be_visible()


def test_the_pages_are_traditional_chinese_and_the_nav_leads_to_baseline_and_inbound_still_works(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    expect(page.locator("html")).to_have_attribute("lang", "zh-Hant")
    for name, url, heading in (
        ("期初", "/baseline", "期初"),
        ("入庫", "/inbound", "入庫"),
    ):
        nav(page, name)
        expect(page).to_have_url(base + url)
        expect(page.get_by_role("heading", level=1)).to_have_text(heading)
    page.goto(base + "/trays")
    expect(page.get_by_role("heading", level=1)).to_have_text("出貨盤")
    expect(page.get_by_text("尚無出貨盤。")).to_be_visible()
    expect(page.get_by_role("link", name="期初", exact=True).first).to_be_visible()
    # an inbound document looks and works as before: no tray number anywhere
    nav(page, "入庫")
    page.get_by_role("button", name="開立入庫單").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"IN-0001\s+草稿")
    )
    expect(page.get_by_text("冠亞倉 → 冠亞暫存倉")).to_be_visible()
    expect(page.get_by_text("出貨盤")).to_have_count(0)


@pytest.mark.parametrize(
    "typed, canonical",
    [("Ｓ１", "S1"), ("．．", ".."), ("．", "."), ("S\u200b9", "S9"), ("　Ｔ－１　", "T-1")],
)
def test_a_tray_number_is_stored_in_its_canonical_form_and_opens_in_a_real_browser(page: Page, fresh_server, typed, canonical):
    base = fresh_server
    login(page, base)
    nav(page, "期初")
    page.fill("input[name=tray_no]", typed)
    page.get_by_role("button", name="開立期初單").click()
    expect(page.get_by_text(f"出貨盤 {canonical}", exact=False).first).to_be_visible()
    scan(page, f"(01){GTIN}(10)ONLY")
    page.locator("input[name=reason]").fill("新品")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    submit_document(page)
    page.get_by_role("link", name=f"查看出貨盤 {canonical} 內容").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {canonical}")
    assert [r[2] for r in table_rows(page)] == ["ONLY"]
    page.goto(base + "/trays")
    assert [r[:2] for r in table_rows(page)] == [[canonical, "冠亞暫存倉"]]
    page.fill("input[name=q]", typed)  # the lookup box cleans the same way
    page.get_by_role("button", name="查詢").click()
    assert [r[:2] for r in table_rows(page)] == [[canonical, "冠亞暫存倉"]]
    # the other spelling is the same tray: a second baseline adds to it
    open_new_baseline(page, base, canonical)
    scan(page, f"(01){GTIN}(10)ONLY")
    page.locator("input[name=reason]").fill("新品")
    with page.expect_navigation():
        page.get_by_role("button", name="以未建檔品項登錄").click()
    submit_document(page)
    page.goto(base + "/trays")
    assert table_rows(page) == [[canonical, "冠亞暫存倉", "1", "2"]]


def test_the_direct_tray_urls_work_on_a_real_server(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    for i, (tray_no, lot) in enumerate((("..", "DOTS"), ("S1", "ONE"))):
        nav(page, "期初")
        open_new_baseline(page, base, tray_no, nav_first=False)
        scan(page, f"(01){GTIN}(10){lot}")
        page.locator("input[name=reason]").fill("新品")
        with page.expect_navigation():
            page.get_by_role("button", name="以未建檔品項登錄").click()
        submit_document(page)
    wh = "%E5%86%A0%E4%BA%9E%E6%9A%AB%E5%AD%98%E5%80%89"
    for url, heading, lot in (
        (f"/warehouses/{wh}/trays/?no=..", "出貨盤 ..", "DOTS"),
        (f"/warehouses/{wh}/trays/S1", "出貨盤 S1", "ONE"),
        (f"/warehouses/{wh}/trays/%EF%BC%B3%EF%BC%91", "出貨盤 S1", "ONE"),  # full-width spelling
        (f"/warehouses/{wh}/trays/?no=%EF%BC%B3%EF%BC%91", "出貨盤 S1", "ONE"),
    ):
        page.goto(base + url)
        expect(page.get_by_role("heading", level=1)).to_have_text(heading)
        assert [r[2] for r in table_rows(page)] == [lot], url
    cookies = {c["name"]: c["value"] for c in page.context.cookies()}
    for url in (f"/warehouses/{wh}/trays/?no=", f"/warehouses/{wh}/trays/?no=%E2%80%8B", f"/warehouses/{wh}/trays/"):
        assert httpx.get(base + url, cookies=cookies).status_code == 404, url
