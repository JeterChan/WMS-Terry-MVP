"""Ticket #6「借出（基本）」 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

The scanner gun is emulated as a keyboard wedge: characters typed into the focused input, then Enter.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket06_e2e.py`.
"""

import os
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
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
CO = "冠亞暫存倉"
CO2 = "天誠寄存倉"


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


REMOVE_CELL = "效期換貨\n破損\n挪到其他出貨盤\n其他\n 移出此件"  # #7: the 移出此件 control in a prefilled row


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


@contextmanager
def page_update(page: Page):
    """Wait for what a click or Enter does: the loan page swaps parts of itself, other pages reload."""
    before = page.evaluate(
        "() => { window.__same_document = true; return Number(document.getElementById('workbench')?.dataset.swaps || 0) }"
    )
    yield
    page.wait_for_function(
        "n => !window.__same_document || Number(document.getElementById('workbench')?.dataset.swaps || 0) > n",
        arg=before,
    )
    page.wait_for_load_state()


def scan_box(page: Page):
    return page.locator("input[name=raw]:not([type=hidden])")


def scan(page: Page, text: str):
    """Emulate the gun: type into whatever has focus (no click, no fill), then Enter."""
    expect(scan_box(page)).to_be_focused()
    page.keyboard.type(text)
    with page_update(page):
        page.keyboard.press("Enter")


def bind_via_panel(page: Page, label: str, search: str, item_code: str):
    """Scan an unbound GTIN, search the master, bind it to `item_code` through the panel."""
    scan(page, label)
    expect(page.get_by_role("heading", name="新的條碼：請綁定品項")).to_be_visible()
    page.locator("input[name=q]").fill(search)
    page.get_by_role("button", name="搜尋", exact=True).click()
    with page_update(page):
        page.locator("table tbody tr", has_text=item_code).get_by_role(
            "button", name="綁定並加入"
        ).click()


def table_rows(page: Page, index: int = -1) -> list[list[str]]:
    table = (
        page.locator("table").nth(index) if index >= 0 else page.locator("table").last
    )
    return [
        [c.strip() for c in row.locator("td").all_inner_texts()]
        for row in table.locator("tbody tr").all()
    ]


def submit_document(page: Page):
    with page_update(page):
        page.get_by_role("button", name="送出", exact=True).click()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()


def new_baseline(page: Page, base: str, tray_no: str, company: str | None = None):
    nav(page, "期初")
    expect(page).to_have_url(base + "/baseline")
    if company:
        page.select_option("select[name=to_wh]", company)
    page.fill("input[name=tray_no]", tray_no)
    page.get_by_role("button", name="開立期初單").click()
    expect(page).to_have_url(re.compile(re.escape(base) + r"/baseline/\d+$"))


def make_tray(
    page: Page, base: str, tray_no: str, *, first_bind: bool = True, lots=("25M145",)
):
    """A submitted 期初 for `tray_no` in 冠亞暫存倉 (the first scan of the real GTIN binds it to A1001)."""
    new_baseline(page, base, tray_no)
    for i, lot in enumerate(lots):
        label = f"(01){GTIN}(11)260204(10){lot}"
        if i == 0 and first_bind:
            bind_via_panel(page, label, "脊椎", "A1001")
        else:
            scan(page, label)
    submit_document(page)


def open_loan(
    page: Page,
    base: str,
    tray_no: str,
    frm: str | None = None,
    to: str | None = None,
    *,
    nav_first=True,
):
    """Fill the 借出 form from the nav and press the button; the caller checks where it lands."""
    if nav_first:
        nav(page, "借出")
    expect(page).to_have_url(base + "/loans")
    if frm:
        page.select_option("select[name=from_wh]", frm)
    if to:
        page.select_option("select[name=to_wh]", to)
    page.fill("input[name=tray_no]", tray_no)
    page.get_by_role("button", name="開立借出單").click()


def loan_opened(page: Page, base: str):
    expect(page).to_have_url(re.compile(re.escape(base) + r"/loans/\d+$"))


# ----------------------------------------------------------------- tests


def test_full_loan_journey_with_a_scanner_gun(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)

    # --- loose stock first: two pieces of EXTRA1 arrive by a normal inbound (binds the real GTIN on the way)
    nav(page, "入庫")
    page.get_by_role("button", name="開立入庫單").click()
    bind_via_panel(page, f"(01){GTIN}(10)EXTRA1", "脊椎", "A1001")
    scan(page, f"(01){GTIN}(10)EXTRA1")
    submit_document(page)

    # --- the baseline tray S-01: two pieces of the real label and one lot with an expiry date
    new_baseline(page, base, "S-01")
    scan(page, REAL_LABEL)
    scan(page, REAL_LABEL)
    scan(page, "]C1" + f"01{GTIN}10LOTB" + "\x1d" + "17301231")
    submit_document(page)

    # --- 借出 is in the nav; the page explains itself and lists nothing yet
    nav(page, "借出")
    expect(page).to_have_url(base + "/loans")
    expect(page.locator("html")).to_have_attribute("lang", "zh-Hant")
    expect(page.get_by_role("heading", level=1)).to_have_text("借出")
    expect(page.locator("select[name=from_wh] option")).to_have_text([CO, CO2])
    expect(page.locator("select[name=to_wh] option")).to_have_text(
        ["台北長庚", "基隆長庚", "林口長庚"]
    )
    expect(page.get_by_text("目前沒有尚未退回的借出單。")).to_be_visible()
    expect(page.get_by_text("沒有進行中的借出單。")).to_be_visible()

    # --- the browser blocks an empty tray number; the server refuses a blank one
    page.get_by_role("button", name="開立借出單").click()
    expect(page).to_have_url(base + "/loans")
    page.fill("input[name=tray_no]", "   ")
    page.get_by_role("button", name="開立借出單").click()
    expect(page.locator(".error")).to_have_text("請輸入出貨盤編號")

    # --- open OUT-0001: 冠亞暫存倉 -> 林口長庚, tray S-01 (typed with spaces)
    open_loan(page, base, " S-01 ", CO, "林口長庚", nav_first=False)
    loan_opened(page, base)
    loan_url = page.url
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0001\s+草稿")
    )
    expect(page.get_by_text("冠亞暫存倉 → 林口長庚・出貨盤 S-01")).to_be_visible()
    expect(scan_box(page)).to_be_focused()  # the gun can fire straight away

    # --- the prefilled lines are exactly the tray's content, with dates kept and no edit controls
    assert table_rows(page) == [
        [
            "A1001",
            "脊椎椎弓根螺釘",
            "25M145",
            "2026-02-04",
            "",
            "2",
            "帶入",
            "0 / 2",
            "",
            REMOVE_CELL,
        ],
        [
            "A1001",
            "脊椎椎弓根螺釘",
            "LOTB",
            "",
            "2030-12-31",
            "1",
            "帶入",
            "0 / 1",
            "",
            REMOVE_CELL,
        ],
    ]
    # #7: the only control on a prefilled line is 移出此件 (reason list + button); no quantity edit or delete
    expect(page.locator("table tbody tr button")).to_have_count(2)
    expect(page.locator("table tbody tr button", has_text="移出此件")).to_have_count(2)
    expect(page.locator("table tbody tr input")).to_have_count(0)

    # --- a second draft for the same tray is fine while it is still in the company warehouse
    other = page.context.new_page()
    login(other, base)
    open_loan(other, base, "S-01", CO, "台北長庚")
    loan_opened(other, base)
    second_url = other.url
    expect(other.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0002\s+草稿")
    )
    stale = page.context.new_page()
    stale.goto(loan_url)  # a tab that will still show the draft after the submit

    # --- rescan a prefilled item: only the confirmed count rises, no new piece
    scan(page, REAL_LABEL)
    assert table_rows(page)[0][5:8] == ["2", "帶入", "1 / 2"]
    assert len(table_rows(page)) == 2
    scan(page, REAL_LABEL)
    assert table_rows(page)[0][5:8] == ["2", "帶入", "2 / 2"]
    assert len(table_rows(page)) == 2  # still no extra piece
    scan(
        page, "]C1" + f"01{GTIN}10LOTB" + "\x1d" + "17301231"
    )  # gun output with prefix and separator
    assert table_rows(page)[1][5:8] == ["1", "帶入", "1 / 1"]
    assert len(table_rows(page)) == 2

    # --- scan something that is not on the tray: a new line, taken from loose stock on submit
    scan(page, f"(01){GTIN}(10)EXTRA1")
    rows = table_rows(page)
    assert len(rows) == 3
    assert rows[2][:3] == ["A1001", "脊椎椎弓根螺釘", "EXTRA1"] and rows[2][6:8] == [
        "補入",
        "",
    ]
    extra = page.locator("table tbody tr", has_text="EXTRA1")
    expect(extra.locator("input[name=qty]")).to_have_value("1")
    expect(extra.get_by_role("button", name="刪除")).to_be_visible()

    # --- nothing has moved yet: the tray is still in the company warehouse
    page.goto(base + "/trays")
    assert table_rows(page) == [["S-01", CO, "2", "3"]]
    page.goto(loan_url)

    # --- submit: the page locks
    submit_document(page)
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0001\s+已送出")
    )
    expect(page.get_by_role("button", name="送出", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="改數量")).to_have_count(0)
    expect(page.get_by_role("button", name="刪除")).to_have_count(0)
    expect(scan_box(page)).to_have_count(0)

    # --- the hospital tray holds prefill + addition
    page.get_by_role("link", name="查看 林口長庚 的出貨盤 S-01 內容").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("出貨盤 S-01")
    expect(
        page.get_by_text("林口長庚（只列這個出貨盤內的材料，不含散貨）")
    ).to_be_visible()
    assert table_rows(page) == [
        ["A1001", "脊椎椎弓根螺釘", "25M145", "2026-02-04", "", "2"],
        ["A1001", "脊椎椎弓根螺釘", "EXTRA1", "", "", "1"],
        ["A1001", "脊椎椎弓根螺釘", "LOTB", "", "2030-12-31", "1"],
    ]

    # --- the company tray is empty
    page.go_back()
    page.get_by_role("link", name="查看 冠亞暫存倉 的出貨盤 S-01").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("出貨盤 S-01")
    expect(page.get_by_text("尚無內容。")).to_be_visible()

    # --- /trays: the tray is at the hospital only; loose stock lost exactly the added piece
    page.goto(base + "/trays")
    assert table_rows(page) == [["S-01", "林口長庚", "3", "4"]]
    page.goto(base + "/warehouses/" + CO)
    rows = table_rows(page)
    assert [
        "A1001",
        "脊椎椎弓根螺釘",
        "EXTRA1",
        "",
        "",
        "1",
    ] in rows  # 2 arrived, 1 shipped
    assert not [r for r in rows if r[2] in ("25M145", "LOTB")]

    # --- a stale tab cannot submit the already submitted loan again
    stale.get_by_role("button", name="送出", exact=True).click()
    expect(stale.locator(".error")).to_contain_text("單據已送出")
    # --- ... nor can it scan or edit
    stale.goto(loan_url)
    expect(stale.get_by_text("已送出，不能再修改。")).to_be_visible()
    resp = page.request.post(
        loan_url + "/scan",
        form={"raw": f"(01){GTIN}(10)LATE"},
        headers={"Origin": base},
        max_redirects=0,
    )
    assert resp.status == 409 and "單據已送出" in resp.text()

    # --- the other draft (same tray) is refused at submit: the tray is at 林口長庚 now
    other.get_by_role("button", name="送出", exact=True).click()
    expect(other.locator(".error")).to_have_text("出貨盤 S-01 目前在 林口長庚")
    expect(other.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0002\s+草稿")
    )
    other.goto(second_url)
    expect(other.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0002\s+草稿")
    )

    # --- opening a loan for the tray at the hospital is refused with the message, form kept
    open_loan(page, base, "S-01", CO, "基隆長庚")
    expect(page).to_have_url(base + "/loans")
    expect(page.locator(".error")).to_have_text("出貨盤 S-01 目前在 林口長庚")
    expect(page.locator("input[name=tray_no]")).to_have_value("S-01")
    expect(page.locator("select[name=to_wh]")).to_have_value("基隆長庚")

    # --- the loan list: OUT-0001 is not yet returned; the refused one created nothing; the draft stays a draft
    page.goto(base + "/loans")
    open_rows = table_rows(page, 0)
    assert len(open_rows) == 1
    assert open_rows[0][:4] == ["OUT-0001", CO, "林口長庚", "S-01"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", open_rows[0][4])
    draft_rows = table_rows(page, 1)
    assert draft_rows == [["OUT-0002", CO, "台北長庚", "S-01"]]
    page.locator("table").first.get_by_role(
        "link", name="S-01"
    ).click()  # the tray link goes to the hospital tray
    expect(page.get_by_role("heading", level=1)).to_have_text("出貨盤 S-01")
    expect(
        page.get_by_text("林口長庚（只列這個出貨盤內的材料，不含散貨）")
    ).to_be_visible()
    page.goto(base + "/loans")
    page.get_by_role("link", name="OUT-0001").click()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()

    # --- still the same after a reload of everything: the document list of 期初 and 入庫 are untouched
    nav(page, "期初")
    assert [r[0] for r in table_rows(page)] == ["BASE-0001"]
    nav(page, "入庫")
    assert [r[0] for r in table_rows(page)] == ["IN-0001"]


def test_double_clicking_submit_ships_the_tray_once(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "D1", lots=("25M145", "L2"))
    open_loan(page, base, "D1", CO, "台北長庚")
    loan_opened(page, base)
    page.get_by_role("button", name="送出", exact=True).dblclick()
    expect(page.get_by_role("heading", level=1)).to_have_text(re.compile(r"已送出"))
    page.goto(base + "/trays")
    assert table_rows(page) == [["D1", "台北長庚", "2", "2"]]
    page.goto(base + "/warehouses/台北長庚/trays/D1")
    assert [r[-1] for r in table_rows(page)] == ["1", "1"]
    # the Back button replays the old draft form; it is refused
    page.go_back()
    page.go_back()
    page.reload()
    expect(page.get_by_text("已送出，不能再修改。")).to_be_visible()
    page.goto(base + "/trays")
    assert table_rows(page) == [["D1", "台北長庚", "2", "2"]]
    nav(page, "借出")
    assert len(table_rows(page, 0)) == 1


def test_a_second_tray_is_unaffected_by_the_first_one_being_at_a_hospital(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, "T1")
    make_tray(page, base, "T2", first_bind=False, lots=("OTHER",))
    open_loan(page, base, "T1", CO, "林口長庚")
    submit_document(page)
    open_loan(page, base, "T2", CO, "林口長庚")  # same hospital, another tray
    loan_opened(page, base)
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0002\s+草稿")
    )
    submit_document(page)
    page.goto(base + "/trays")
    assert table_rows(page) == [
        ["T1", "林口長庚", "1", "1"],
        ["T2", "林口長庚", "1", "1"],
    ]
    # and now both are refused
    for tray_no in ("T1", "T2"):
        open_loan(page, base, tray_no, CO, "基隆長庚")
        expect(page.locator(".error")).to_have_text(f"出貨盤 {tray_no} 目前在 林口長庚")


@pytest.mark.parametrize("tray_no", ["A/B", "a?b#c", "100%", "..", "冠亞#1"])
def test_a_loaned_tray_with_an_awkward_number_opens_at_the_hospital_from_every_link(
    page: Page, fresh_server, tray_no
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    make_tray(page, base, tray_no)
    open_loan(page, base, tray_no, CO, "基隆長庚")
    loan_opened(page, base)
    submit_document(page)
    # from the finished loan, both ways
    page.get_by_role("link", name=f"查看 基隆長庚 的出貨盤 {tray_no}").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {tray_no}")
    assert [r[2] for r in table_rows(page)] == ["25M145"]
    page.go_back()
    page.get_by_role("link", name=f"查看 冠亞暫存倉 的出貨盤 {tray_no}").click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {tray_no}")
    expect(page.get_by_text("尚無內容。")).to_be_visible()
    # from the loan list
    nav(page, "借出")
    page.locator("table").first.get_by_role("link", name=tray_no, exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {tray_no}")
    assert [r[2] for r in table_rows(page)] == ["25M145"]
    # from the tray listing and its lookup box
    page.goto(base + "/trays")
    page.get_by_role("link", name=tray_no, exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"出貨盤 {tray_no}")
    page.goto(base + "/trays")
    page.fill("input[name=q]", tray_no)
    page.get_by_role("button", name="查詢").click()
    assert [r[:2] for r in table_rows(page)] == [[tray_no, "基隆長庚"]]
    # a second loan is refused with the hand-typed number echoed literally
    open_loan(page, base, tray_no, CO, "台北長庚")
    expect(page.locator(".error")).to_have_text(f"出貨盤 {tray_no} 目前在 基隆長庚")


def test_html_in_the_tray_number_and_lots_is_inert_on_the_loan_pages(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    page.on(
        "dialog",
        lambda d: (_ for _ in ()).throw(AssertionError(f"script ran: {d.message}")),
    )
    upload_master(page, base)
    tray_no = '"><img src=x onerror=document.title=1>'
    lot = '"><img src=x onerror=document.title=2>'
    make_tray(page, base, tray_no, lots=(lot,))
    open_loan(page, base, tray_no, CO, "林口長庚")
    loan_opened(page, base)
    scan(page, f"(01){GTIN}(10){lot}")  # confirms the prefilled line
    expect(page.get_by_role("heading", level=1)).to_have_text(
        re.compile(r"OUT-0001\s+草稿")
    )
    assert table_rows(page)[0][2] == lot and table_rows(page)[0][7] == "1 / 1"
    submit_document(page)
    open_loan(
        page, base, tray_no, CO, "台北長庚"
    )  # refused: the message echoes the number
    expect(page.locator(".error")).to_have_text(f"出貨盤 {tray_no} 目前在 林口長庚")
    for url in ("/loans", "/trays", "/warehouses/林口長庚/trays/", "/loans/1"):
        target = (
            base
            + url
            + (
                f"?no={httpx.QueryParams({'no': tray_no})['no']}"
                if url.endswith("trays/")
                else ""
            )
        )
        page.goto(target)
        page.wait_for_timeout(150)
        assert (
            page.locator("img[src=x]").count() == 0
            and page.locator("main script").count() == 0
        ), url
    assert page.title() != "1" and page.title() != "2"


def test_anonymous_visitors_and_a_logged_out_session_are_sent_to_login(
    page: Page, fresh_server
):
    base = fresh_server
    for path in ("/loans", "/loans/1", "/warehouses/林口長庚/trays/S1"):
        page.goto(base + path)
        expect(page).to_have_url(base + "/login")
        expect(page.locator("nav")).to_have_count(0)
    r = httpx.post(
        base + "/loans",
        data={"from_wh": CO, "to_wh": "林口長庚", "tray_no": "S1"},
        headers={"Origin": base},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/login"
    login(page, base)
    nav(page, "借出")
    page.get_by_role("button", name="登出").click()
    for path in ("/loans", "/warehouses/林口長庚/trays/S1"):
        page.goto(base + path)
        expect(page).to_have_url(base + "/login")


def test_a_cross_site_post_to_loans_is_refused_by_the_server(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    for headers in ({"Origin": "http://evil.example"}, {"Origin": "null"}):
        r = page.request.post(
            base + "/loans",
            form={"from_wh": CO, "to_wh": "林口長庚", "tray_no": "EVIL"},
            headers=headers,
            max_redirects=0,
        )
        assert r.status == 403
    nav(page, "借出")
    expect(page.get_by_text("沒有進行中的借出單。")).to_be_visible()
    expect(page.get_by_text("目前沒有尚未退回的借出單。")).to_be_visible()


def test_the_other_pages_still_work_beside_the_loans(page: Page, fresh_server):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    for name, url, heading in (
        ("入庫", "/inbound", "入庫"),
        ("期初", "/baseline", "期初"),
        ("借出", "/loans", "借出"),
    ):
        nav(page, name)
        expect(page).to_have_url(base + url)
        expect(page.get_by_role("heading", level=1)).to_have_text(heading)
    # a baseline document looks as before: no loan columns, still a tray
    new_baseline(page, base, "S9")
    expect(page.get_by_text("期初 → 冠亞暫存倉・出貨盤 S9")).to_be_visible()
    expect(page.get_by_text("來源")).to_have_count(0)
    expect(page.get_by_text("已確認")).to_have_count(0)
    # an empty tray can be opened as a loan and has nothing to submit
    open_loan(page, base, "NEW", CO, "林口長庚")
    loan_opened(page, base)
    expect(page.get_by_text("出貨盤目前沒有內容，請掃描要出貨的材料。")).to_be_visible()
    page.get_by_role("button", name="送出", exact=True).click()
    expect(page.locator(".error")).to_contain_text("沒有任何行")
