"""Ticket #11「對帳」 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

Put a tray in 冠亞暫存倉, upload an EC report that disagrees, read the difference table.
Run only these with `uv run pytest -m e2e tests/e2e/test_ticket11_e2e.py`.
"""

# ruff: noqa: F811
import io
import re
import sqlite3
from pathlib import Path

import pytest
from openpyxl import Workbook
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


# ======================================================================= verification journeys

NAME_A = "脊椎椎弓根螺釘"
NAME_B = "人工椎間盤"
WAREHOUSES = ["冠亞暫存倉", "天誠寄存倉", "林口長庚", "台北長庚", "基隆長庚"]
FULL_HEADER = ["品項編碼", "品項名稱", "規格", *WAREHOUSES, "冠亞倉", "天誠倉", "已使用", "序號"]


def write_csv(path: Path, rows: list[list], encoding: str = "utf-8-sig", header=None) -> Path:
    import csv

    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows([header or FULL_HEADER, *rows])
    path.write_bytes(buf.getvalue().encode(encoding))
    return path


def write_xlsx(path: Path, rows: list[list], title_rows: int = 2) -> Path:
    wb = Workbook()
    ws = wb.active
    for i in range(title_rows):
        ws.append([f"EC 按倉庫庫存報表 第 {i + 1} 列標題"])
    ws.append(FULL_HEADER)
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def rowf(code, name, spec="", cells=(0, 0, 0, 0, 0), supplier=(0, 0), used=0, seq=1):
    return [code, name, spec, *cells, *supplier, used, seq]


def upload(page: Page, path: Path):
    """Choose the file and press 上傳對帳; the page answers with a fresh load."""
    page.set_input_files("input[type=file]", path)
    with page.expect_navigation():
        page.get_by_role("button", name="上傳對帳").click()


def db_dump(tmp_path: Path) -> dict:
    """Every row of every table except the activity log (which records each request by design)."""
    con = sqlite3.connect(tmp_path / "e2e.db")
    try:
        names = [r[0] for r in con.execute("select name from sqlite_master where type='table' order by name")]
        return {
            n: sorted(con.execute(f'select * from "{n}"').fetchall(), key=repr)
            for n in names
            if n != "activity_log" and not n.startswith("sqlite_")
        }
    finally:
        con.close()


def db_rows(tmp_path: Path, sql: str):
    con = sqlite3.connect(tmp_path / "e2e.db")
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def stock_loose(page: Page, base: str, pieces: int):
    """`pieces` pieces of lot EXTRA1 into 冠亞暫存倉 by an inbound document (binds the real GTIN on the way)."""
    nav(page, "入庫")
    page.get_by_role("button", name="開立入庫單").click()
    bind_via_panel(page, f"(01){GTIN}(10)EXTRA1", "脊椎", "A1001")
    for _ in range(pieces - 1):
        scan(page, f"(01){GTIN}(10)EXTRA1")
    submit_document(page)


def watch_dialogs(page: Page) -> list[str]:
    seen: list[str] = []
    page.on("dialog", lambda d: (seen.append(d.message), d.dismiss()))
    return seen


def test_journey_inbound_baseline_loan_then_only_the_differences_in_every_report_format(
    page: Page, fresh_server, tmp_path
):
    base = fresh_server
    login(page, base)
    upload_master(page, base)

    # --- the ledger: 2 loose pieces + tray S-02 (1 piece) in 冠亞暫存倉, tray S-01 (3 pieces) shipped to 林口長庚
    stock_loose(page, base, 2)
    make_tray(page, base, "S-01", first_bind=False, lots=("LOTA", "LOTA", "LOTB"))
    make_tray(page, base, "S-02", first_bind=False, lots=("LOTC",))
    open_loan(page, base, "S-01", CO, "林口長庚")
    loan_opened(page, base)
    submit_document(page)
    # PoC now: A1001 冠亞暫存倉 = 3, 林口長庚 = 3; B2002 nowhere
    before = db_dump(tmp_path)

    # --- 對帳 is in the nav; the page explains itself and shows no result yet
    nav(page, "對帳")
    expect(page).to_have_url(base + "/reconcile")
    expect(page.locator("html")).to_have_attribute("lang", "zh-Hant")
    expect(page.get_by_role("heading", level=1)).to_have_text("對帳")
    expect(page.get_by_text("比對 冠亞暫存倉、天誠寄存倉、林口長庚、台北長庚、基隆長庚")).to_be_visible()
    expect(page.get_by_text("原廠倉不參與")).to_be_visible()
    expect(page.get_by_text("對帳只讀取，不會改動任何資料")).to_be_visible()
    expect(page.locator("table")).to_have_count(0)
    expect(page.locator("input[type=file]")).to_have_attribute("accept", ".xlsx,.csv")
    expect(page.locator("input[type=file]")).to_have_attribute("required", "")

    # --- report 1: some agree, some do not (EC also carries supplier-warehouse numbers that must be ignored)
    r1 = write_csv(
        tmp_path / "r1.csv",
        [
            rowf("A1001", NAME_A, "6.0x50mm", (4, 0, 3, 1, 0), supplier=(999, 5), used=8),  # 冠亞暫存倉 4 vs 3; 台北長庚 1 vs 0
            rowf("B2002", NAME_B, "L 12mm", (0, 7, 0, 0, 0), seq=2),  # EC only
        ],
    )
    upload(page, r1)
    expect(page.get_by_role("heading", name="差異")).to_be_visible()
    expect(page.get_by_text("報表共 2 個品項，3 筆差異。")).to_be_visible()
    assert [h.strip() for h in page.locator("thead th").all_inner_texts()] == ["品項編碼", "品項名稱", "倉庫", "EC 數量", "PoC 數量"]
    assert table_rows(page) == [
        ["A1001", NAME_A, "冠亞暫存倉", "4", "3"],
        ["A1001", NAME_A, "台北長庚", "1", "0"],
        ["B2002", NAME_B, "天誠寄存倉", "7", "0"],
    ]
    # the agreeing 林口長庚 row (3 = 3) and the supplier columns never show up
    expect(page.get_by_role("cell", name="林口長庚")).to_have_count(0)
    expect(page.get_by_role("cell", name="冠亞倉")).to_have_count(0)

    # --- report 2: A1001 is missing from the report altogether: the PoC-only item is listed for both warehouses
    r2 = write_csv(tmp_path / "r2.csv", [rowf("B2002", NAME_B, "L 12mm", seq=1)])
    upload(page, r2)
    expect(page.get_by_text("報表共 1 個品項，2 筆差異。")).to_be_visible()
    assert table_rows(page) == [
        ["A1001", NAME_A, "冠亞暫存倉", "0", "3"],
        ["A1001", NAME_A, "林口長庚", "0", "3"],
    ]

    # --- report 3: an xlsx (title rows above the header, numbers and text mixed) that matches exactly
    r3 = write_xlsx(
        tmp_path / "r3.xlsx",
        [
            rowf("A1001", NAME_A, "6.0x50mm", (3, "0", 3, None, ""), supplier=(500, 500)),
            rowf("B2002", NAME_B, "L 12mm", seq=2),
        ],
    )
    upload(page, r3)
    expect(page.get_by_text("報表共 2 個品項，全部一致。")).to_be_visible()
    expect(page.locator("table")).to_have_count(0)
    expect(page.locator(".success")).to_have_text("報表共 2 個品項，全部一致。")

    # --- report 4: the same figures as a cp950 CSV with thousands separators on the zeros
    r4 = write_csv(
        tmp_path / "r4.csv",
        [rowf("A1001", NAME_A, "6.0x50mm", (3, "0", 3, "", "0")), rowf("B2002", NAME_B)],
        encoding="cp950",
    )
    upload(page, r4)
    expect(page.locator(".success")).to_have_text("報表共 2 個品項，全部一致。")

    # --- the ledger moves on: tray S-02 goes to 台北長庚; the same report 3 now disagrees in two places
    open_loan(page, base, "S-02", CO, "台北長庚")
    loan_opened(page, base)
    submit_document(page)
    nav(page, "對帳")
    upload(page, r3)
    assert table_rows(page) == [
        ["A1001", NAME_A, "冠亞暫存倉", "3", "2"],
        ["A1001", NAME_A, "台北長庚", "0", "1"],
    ]
    assert db_dump(tmp_path) != before  # the loan did write; the point is what follows
    after_loan = db_dump(tmp_path)

    # --- reconciling writes nothing: every table is as the loan left it (the activity log records the requests)
    upload(page, r1)
    upload(page, r2)
    assert db_dump(tmp_path) == after_loan
    items = db_rows(tmp_path, "select code from items order by code")
    assert items == [("A1001",), ("B2002",)]
    posts = db_rows(tmp_path, "select method, status_code from activity_log where path = '/reconcile' order by id")
    assert posts.count(("POST", 200)) == 7 and ("GET", 200) in posts

    # --- the 出貨盤 and warehouse pages still show the ledger untouched
    page.goto(base + "/trays")
    assert sorted(r[:2] for r in table_rows(page)) == [["S-01", "林口長庚"], ["S-02", "台北長庚"]]


def test_bad_files_get_a_chinese_message_change_nothing_and_leave_the_form_usable(page: Page, fresh_server, tmp_path):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    stock_loose(page, base, 1)
    before = db_dump(tmp_path)
    nav(page, "對帳")

    # the browser itself blocks a submit without a file
    page.get_by_role("button", name="上傳對帳").click()
    expect(page).to_have_url(base + "/reconcile")
    expect(page.locator(".error")).to_have_count(0)

    good = write_csv(tmp_path / "good.csv", [rowf("A1001", NAME_A, "", (1, 0, 0, 0, 0))])
    short_header = tmp_path / "short.csv"
    short_header.write_text("品項編碼,品項名稱,冠亞暫存倉,天誠寄存倉,林口長庚,台北長庚\nA1001,x,1,0,0,0\n", encoding="utf-8")
    cases = {
        "notes.txt": ("品項編碼\n".encode(), "xlsx 或 CSV"),
        "fake.xlsx": (b"this is not a zip file", "xlsx"),
        "empty.csv": (b"", "品項編碼"),
        "header-only.csv": ((",".join(FULL_HEADER) + "\n").encode(), "沒有任何品項"),
        "short.csv": (short_header.read_bytes(), "基隆長庚"),
        "text-qty.csv": (
            ((",".join(FULL_HEADER) + "\n") + "A1001,x,,很多,0,0,0,0,0,0,0,1\n").encode("utf-8"),
            "數量欄位不是數字",
        ),
        "control.csv": (
            ((",".join(FULL_HEADER) + "\n") + "A\x001,x,,0,0,0,0,0,0,0,0,1\n").encode("utf-8"),
            "控制字元",
        ),
        "utf16.csv": ((",".join(FULL_HEADER) + "\n1").encode("utf-16"), ""),
    }
    for name, (data, fragment) in cases.items():
        page.set_input_files("input[type=file]", files={"name": name, "mimeType": "application/octet-stream", "buffer": data})
        with page.expect_navigation():
            page.get_by_role("button", name="上傳對帳").click()
        error = page.locator(".error")
        expect(error).to_be_visible()
        expect(error).to_contain_text(fragment)
        assert re.search(r"[一-鿿]", error.inner_text()), name
        expect(page.locator("table")).to_have_count(0)
        expect(page.get_by_role("link", name="對帳")).to_be_visible()  # nav and page chrome intact
        expect(page.get_by_role("link", name="這裡不符合實際")).to_be_visible()

    # 11 MB: refused by the size cap, the page stays up
    big = tmp_path / "big.csv"
    big.write_bytes(b"x" * (11 * 1024 * 1024))
    page.set_input_files("input[type=file]", big)
    with page.expect_navigation():
        page.get_by_role("button", name="上傳對帳").click()
    expect(page.locator(".error")).to_have_text("檔案超過 10 MB 上限")

    # after every refusal the form still works
    upload(page, good)
    expect(page.locator(".error")).to_have_count(0)
    expect(page.get_by_text("全部一致")).to_be_visible()
    assert db_dump(tmp_path) == before


def test_hostile_item_text_in_a_report_is_shown_as_text_and_runs_nothing(page: Page, fresh_server, tmp_path):
    base = fresh_server
    login(page, base)
    dialogs = watch_dialogs(page)
    nav(page, "對帳")
    payloads = [
        "<img src=x onerror=alert('img')>",
        "<script>window.__ran = 1; alert('script')</script>",
        '"><svg onload=alert(1)>',
        "=HYPERLINK(\"http://evil.example\",\"click\")",
        "+cmd|' /C calc'!A0",
        "@SUM(1+1)",
        "{{ 7*7 }}",
        "</td></tr></table><h1 id=pwned>x</h1>",
    ]
    rows = [rowf(f"X{i}", p, "", (0, 0, 1, 0, 0), seq=i) for i, p in enumerate(payloads)]
    upload(page, write_csv(tmp_path / "hostile.csv", rows))
    expect(page.get_by_text(f"報表共 {len(payloads)} 個品項，{len(payloads)} 筆差異。")).to_be_visible()
    shown = {r[0]: r[1] for r in table_rows(page)}
    assert shown == {f"X{i}": p for i, p in enumerate(payloads)}
    assert page.locator("img").count() == 0 and page.locator("svg").count() == 0 and page.locator("#pwned").count() == 0
    assert page.evaluate("window.__ran === undefined")
    assert page.locator("a[href^='http://evil']").count() == 0
    assert dialogs == []
    # a hostile quantity cell is echoed escaped in the error
    bad = write_csv(tmp_path / "badqty.csv", [rowf("X1", "x", "", ("<img src=x onerror=alert(2)>", 0, 0, 0, 0))])
    upload(page, bad)
    expect(page.locator(".error")).to_contain_text("數量欄位不是數字")
    assert page.locator("img").count() == 0 and dialogs == []


def test_visitors_logged_out_sessions_and_foreign_sites_cannot_reconcile(page: Page, fresh_server, browser, tmp_path):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    stock_loose(page, base, 1)
    csv_file = write_csv(tmp_path / "r.csv", [rowf("A1001", NAME_A, "", (0, 0, 0, 0, 0))])
    payload = {"file": {"name": "r.csv", "mimeType": "text/csv", "buffer": csv_file.read_bytes()}}

    # a visitor with no cookie is sent to the login page for both the page and the upload
    visitor = browser.new_context()
    try:
        v = visitor.new_page()
        v.goto(base + "/reconcile")
        expect(v).to_have_url(base + "/login")
        resp = visitor.request.post(base + "/reconcile", multipart=payload, headers={"Origin": base}, max_redirects=0)
        assert resp.status == 303 and resp.headers["location"] == "/login"
        assert "脊椎" not in resp.text()
    finally:
        visitor.close()

    # the logged-in browser: a post that claims another origin is forbidden and shows nothing
    resp = page.request.post(base + "/reconcile", multipart=payload, headers={"Origin": "http://evil.example"})
    assert resp.status == 403 and "A1001" not in resp.text()
    resp = page.request.post(base + "/reconcile", multipart=payload, headers={"Origin": base})
    assert resp.status == 200 and "脊椎" in resp.text()  # same origin works

    # after logout the same browser is a visitor again
    page.goto(base + "/")
    page.get_by_role("button", name="登出").click()
    expect(page).to_have_url(base + "/login")
    page.goto(base + "/reconcile")
    expect(page).to_have_url(base + "/login")
    resp = page.request.post(base + "/reconcile", multipart=payload, headers={"Origin": base}, max_redirects=0)
    assert resp.status == 303


def test_a_double_clicked_upload_ends_on_one_correct_answer_and_writes_nothing(page: Page, fresh_server, tmp_path):
    base = fresh_server
    login(page, base)
    upload_master(page, base)
    stock_loose(page, base, 2)
    before = db_dump(tmp_path)
    nav(page, "對帳")
    page.set_input_files("input[type=file]", write_csv(tmp_path / "r.csv", [rowf("A1001", NAME_A, "", (5, 0, 0, 0, 0))]))
    page.get_by_role("button", name="上傳對帳").dblclick()
    expect(page.get_by_text("報表共 1 個品項，1 筆差異。")).to_be_visible()
    assert table_rows(page) == [["A1001", NAME_A, "冠亞暫存倉", "5", "2"]]
    page.reload()  # the browser may ask to resend; a reload of the result is a fresh GET or the same answer
    assert db_dump(tmp_path) == before


def test_a_large_report_of_two_thousand_items_is_answered_and_still_readable(page: Page, fresh_server, tmp_path):
    base = fresh_server
    login(page, base)
    nav(page, "對帳")
    rows = [rowf(f"I{i:05d}", f"品項{i}", "", (1, 0, 0, 0, 2), seq=i) for i in range(2000)]
    upload(page, write_csv(tmp_path / "many.csv", rows))
    expect(page.get_by_text("報表共 2000 個品項，4000 筆差異。")).to_be_visible()
    assert page.locator("tbody tr").count() == 4000
    first = table_rows(page)[0]
    assert first == ["I00000", "品項0", "冠亞暫存倉", "1", "0"]
