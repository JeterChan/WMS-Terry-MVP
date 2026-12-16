"""Ticket #3 end-to-end: real uvicorn, real migrated SQLite file, real headless Chromium.

Run only these with `uv run pytest -m e2e tests/e2e/test_ticket03_e2e.py`.
"""

import csv
import io
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
from openpyxl import Workbook
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
REAL_FIXTURE = ROOT / "tests" / "fixtures" / "ec_report.csv"
EC_HEADER = next(csv.reader(io.StringIO(REAL_FIXTURE.read_text(encoding="utf-8-sig"))))
USERNAME, DISPLAY, PASSWORD = "e2e-user", "E2E 倉管", "correct horse battery"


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


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    """Shared by tests that use unique item codes (so counts stay deterministic)."""
    base, proc = _start_server(tmp_path_factory.mktemp("e2e3"))
    try:
        yield base
    finally:
        _stop(proc)


@pytest.fixture
def fresh_server(tmp_path):
    """An empty database, for the full journey with exact counts."""
    base, proc = _start_server(tmp_path)
    try:
        yield base
    finally:
        _stop(proc)


@pytest.fixture
def tag():
    return uuid.uuid4().hex[:6].upper()


# ----------------------------------------------------------------- report builders


def ec_row(code, name, spec="", seq=1, **qty):
    row = [""] * len(EC_HEADER)
    row[EC_HEADER.index("品項編碼")] = code
    row[EC_HEADER.index("品項名稱")] = name
    row[EC_HEADER.index("規格")] = spec
    for wh, value in qty.items():
        row[EC_HEADER.index(wh)] = value
    row[EC_HEADER.index("序號")] = seq
    return row


def csv_file(rows, name="ec.csv", encoding="utf-8-sig"):
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows([EC_HEADER, *rows])
    return {
        "name": name,
        "mimeType": "text/csv",
        "buffer": buf.getvalue().encode(encoding),
    }


def xlsx_file(rows, name="ec.xlsx", title=True):
    wb = Workbook()
    ws = wb.active
    if title:
        ws.append(["EC 按倉庫庫存報表"])
        ws.append([])
    ws.append(EC_HEADER)
    for r in rows:
        ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    return {
        "name": name,
        "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "buffer": out.getvalue(),
    }


# ----------------------------------------------------------------- page helpers


def login(page: Page, base: str):
    page.goto(base + "/login")
    page.fill("input[name=username]", USERNAME)
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    expect(page).to_have_url(base + "/")


def open_items_from_nav(page: Page, base: str):
    page.locator("nav").get_by_role("link", name="品項", exact=True).click()
    expect(page).to_have_url(base + "/items")
    expect(page.get_by_role("heading", name="品項", exact=True)).to_be_visible()


def upload(page: Page, payload):
    page.set_input_files("input[type=file]", files=payload)
    page.get_by_role("button", name="上傳匯入").click()


def search(page: Page, q: str):
    page.fill("input[name=q]", q)
    page.get_by_role("button", name="搜尋").click()


def table_codes(page: Page) -> list[str]:
    return [
        t.strip()
        for t in page.locator("table tbody tr td:first-child").all_inner_texts()
    ]


# ----------------------------------------------------------------- tests


def test_anonymous_items_redirects_to_login_for_get_and_post(page: Page, live_server):
    page.goto(live_server + "/items")
    expect(page).to_have_url(live_server + "/login")
    expect(page.locator("nav")).to_have_count(0)
    page.goto(live_server + "/items?q=A1001")
    expect(page).to_have_url(live_server + "/login")

    r = httpx.post(
        live_server + "/items/import",
        files={"file": ("ec.csv", REAL_FIXTURE.read_bytes())},
        headers={"Origin": live_server},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_full_journey_csv_then_xlsx_then_reupload_updates_then_search(
    page: Page, fresh_server
):
    base = fresh_server
    login(page, base)
    open_items_from_nav(page, base)
    expect(page.get_by_text("尚無品項，請先上傳 EC 報表。")).to_be_visible()
    expect(page.locator("nav")).to_be_visible()

    # 1) the real 33-column EC csv (UTF-8 with BOM): 2 new
    upload(
        page,
        {
            "name": "ec_report.csv",
            "mimeType": "text/csv",
            "buffer": REAL_FIXTURE.read_bytes(),
        },
    )
    expect(page.locator(".success")).to_have_text("匯入完成：新增 2、更新 0")
    assert table_codes(page) == ["A1001", "B2002"]
    expect(page.locator("table tbody tr", has_text="A1001")).to_contain_text(
        "脊椎椎弓根螺釘"
    )
    expect(page.locator("table tbody tr", has_text="A1001")).to_contain_text("6.0x50mm")

    # 2) xlsx with a title row above the header: A1001 renamed (update), B2002 same (update), C3003 new
    upload(
        page,
        xlsx_file(
            [
                ec_row(
                    "A1001", "脊椎椎弓根螺釘 改良型", "6.5x55mm", 1, 冠亞暫存倉="1,234"
                ),
                ec_row("B2002", "人工椎間盤", "L 12mm", 2, 林口長庚=5),
                ec_row("C3003", "頸椎骨板", "4 孔", 3, 台北長庚=1500),
            ]
        ),
    )
    expect(page.locator(".success")).to_have_text("匯入完成：新增 1、更新 2")
    assert table_codes(page) == ["A1001", "B2002", "C3003"]
    expect(page.locator("table tbody tr", has_text="A1001")).to_contain_text(
        "脊椎椎弓根螺釘 改良型"
    )
    expect(page.locator("table tbody tr", has_text="A1001")).to_contain_text("6.5x55mm")

    # 3) re-upload csv with changed names/spec: all updates, nothing new
    upload(
        page,
        csv_file(
            [
                ec_row("A1001", "螺釘 第三版", "7.0x60mm", 1),
                ec_row("B2002", "人工椎間盤 第三版", "", 2),
                ec_row("C3003", "頸椎骨板 第三版", "6 孔", 3),
            ]
        ),
    )
    expect(page.locator(".success")).to_have_text("匯入完成：新增 0、更新 3")
    expect(page.locator("table tbody tr", has_text="B2002")).to_contain_text(
        "人工椎間盤 第三版"
    )
    expect(page.locator("table tbody tr", has_text="C3003")).to_contain_text("6 孔")
    expect(page.get_by_text("脊椎椎弓根螺釘", exact=False)).to_have_count(0)

    # persisted: a fresh page load (GET) shows the same data, without the banner
    page.goto(base + "/items")
    assert table_codes(page) == ["A1001", "B2002", "C3003"]
    expect(page.locator(".success")).to_have_count(0)

    # 4) search by code (case-insensitive substring) and by name; query stays in the box
    search(page, "c30")
    expect(page).to_have_url(base + "/items?q=c30")
    assert table_codes(page) == ["C3003"]
    expect(page.locator("input[name=q]")).to_have_value("c30")
    search(page, "人工椎間盤")
    assert table_codes(page) == ["B2002"]
    search(page, "第三版")
    assert table_codes(page) == ["A1001", "B2002", "C3003"]
    search(page, "不存在的東西")
    expect(page.get_by_text("找不到符合「不存在的東西」的品項。")).to_be_visible()
    assert table_codes(page) == []
    search(page, "")
    assert table_codes(page) == ["A1001", "B2002", "C3003"]


def test_cp950_csv_with_thousands_separators_and_blanks_uploads_in_the_browser(
    page: Page, live_server, tag
):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    rows = [
        ec_row(
            f"{tag}-1",
            f"脊椎椎弓根螺釘{tag}",
            "6.0x50",
            1,
            冠亞暫存倉="1,234",
            天誠寄存倉="",
            林口長庚="12,000",
            基隆長庚=" ",
        ),
        ec_row(f"{tag}-2", f"人工椎間盤{tag}", "", 2, 台北長庚="3"),
    ]
    upload(page, csv_file(rows, "big5.csv", encoding="cp950"))
    expect(page.locator(".success")).to_have_text("匯入完成：新增 2、更新 0")
    search(page, tag)
    assert table_codes(page) == [f"{tag}-1", f"{tag}-2"]
    expect(page.locator("table tbody tr").first).to_contain_text(
        f"脊椎椎弓根螺釘{tag}"
    )  # decoded, not mojibake


def test_bad_uploads_show_friendly_chinese_errors_and_change_nothing(
    page: Page, live_server, tag
):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    upload(page, csv_file([ec_row(f"{tag}-1", f"原名稱{tag}", "原規格", 1)]))
    expect(page.locator(".success")).to_have_text("匯入完成：新增 1、更新 0")

    bad_cases = [
        (
            {
                "name": "no_header.csv",
                "mimeType": "text/csv",
                "buffer": "品名,數量\n螺釘,1\n".encode(),
            },
            "找不到含「品項編碼」的表頭列",
        ),
        (
            {
                "name": "scan.pdf",
                "mimeType": "application/pdf",
                "buffer": b"%PDF-1.4 x",
            },
            "只支援 xlsx 或 CSV 檔案",
        ),
        (
            {
                "name": "broken.xlsx",
                "mimeType": "application/octet-stream",
                "buffer": b"this is not a zip",
            },
            "無法讀取 xlsx 檔案",
        ),
        (
            {
                "name": "utf16.csv",
                "mimeType": "text/csv",
                "buffer": "品項編碼,品項名稱\nA,b\n".encode("utf-16"),
            },
            "CSV 編碼無法辨識",
        ),
        (
            csv_file(
                [ec_row(f"{tag}-1", "不該寫入的新名稱", "x", 1, 林口長庚="很多")],
                "badqty.csv",
            ),
            "數量欄位不是數字",
        ),
    ]
    for payload, message in bad_cases:
        upload(page, payload)
        expect(page.locator(".error")).to_contain_text(message)
        expect(page.locator(".success")).to_have_count(0)
        expect(page.locator("nav")).to_be_visible()
        expect(
            page.locator("input[type=file]")
        ).to_be_visible()  # can try again straight away

    search(page, tag)
    assert table_codes(page) == [f"{tag}-1"]
    expect(page.locator("table tbody tr")).to_contain_text(f"原名稱{tag}")
    expect(page.get_by_text("不該寫入的新名稱")).to_have_count(0)


def test_infinite_quantity_cell_gets_a_friendly_error_not_a_server_error(
    page: Page, live_server, tag
):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    with page.expect_response("**/items/import") as resp:
        upload(
            page,
            csv_file([ec_row(f"{tag}-1", "n", "", 1, 林口長庚="1e999")], "inf.csv"),
        )
    assert resp.value.status == 400
    expect(page.locator(".error")).to_contain_text("數量")


def test_whole_number_quantities_only_and_header_requirements_in_the_browser(
    page: Page, live_server, tag
):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    upload(page, csv_file([ec_row(f"{tag}-1", f"原名{tag}", "原規格", 1)]))
    expect(page.locator(".success")).to_have_text("匯入完成：新增 1、更新 0")

    for cell in ("1.9", "1_000", "1e3", "0x10"):
        upload(
            page,
            csv_file(
                [ec_row(f"{tag}-1", "不該寫入", "x", 1, 林口長庚=cell)], "frac.csv"
            ),
        )
        expect(page.locator(".error")).to_contain_text("數量欄位不是數字")

    no_name = "品項編碼,規格\n{0}-1,新規格\n".format(tag).encode()
    upload(page, {"name": "noname.csv", "mimeType": "text/csv", "buffer": no_name})
    expect(page.locator(".error")).to_have_text("表頭缺少「品項名稱」欄")

    # no 規格 column: name updates, stored spec is kept, new item gets an empty spec
    no_spec = "品項編碼,品項名稱\n{0}-1,改名{0}\n{0}-2,全新{0}\n".format(tag).encode()
    upload(page, {"name": "nospec.csv", "mimeType": "text/csv", "buffer": no_spec})
    expect(page.locator(".success")).to_have_text("匯入完成：新增 1、更新 1")
    search(page, tag)
    assert table_codes(page) == [f"{tag}-1", f"{tag}-2"]
    row1 = page.locator("table tbody tr", has_text=f"{tag}-1")
    expect(row1).to_contain_text(f"改名{tag}")
    expect(row1).to_contain_text("原規格")
    expect(page.get_by_text("不該寫入")).to_have_count(0)


def test_oversized_upload_is_refused_with_friendly_message(
    page: Page, live_server, tag
):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    body = (
        "品項編碼,品項名稱\n"
        + "".join(f"{tag}-{i},{'n' * 100_000}\n" for i in range(110))
    ).encode()
    assert len(body) > 10 * 1024 * 1024
    upload(page, {"name": "huge.csv", "mimeType": "text/csv", "buffer": body})
    expect(page.locator(".error")).to_have_text("檔案超過 10 MB 上限")
    search(page, tag)
    assert table_codes(page) == []


def test_file_input_is_required_and_picker_is_limited_to_xlsx_csv(
    page: Page, live_server
):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    file_input = page.locator("input[type=file]")
    assert file_input.get_attribute("accept") == ".xlsx,.csv"
    page.get_by_role(
        "button", name="上傳匯入"
    ).click()  # nothing chosen: the browser blocks submit
    expect(page).to_have_url(live_server + "/items")
    assert file_input.evaluate("el => el.validity.valueMissing") is True


def test_item_text_is_rendered_as_text_not_html(page: Page, live_server, tag):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    upload(
        page, csv_file([ec_row(f"{tag}-X", f"<b id='pwn'>{tag}</b>", "<i>s</i>", 1)])
    )
    expect(page.locator(".success")).to_be_visible()
    search(page, tag)
    expect(page.locator("#pwn")).to_have_count(0)
    expect(page.locator("table tbody tr")).to_contain_text(f"<b id='pwn'>{tag}</b>")
    search(page, "<script>window.__x=1</script>")
    expect(
        page.get_by_text("找不到符合「<script>window.__x=1</script>」的品項。")
    ).to_be_visible()
    assert page.evaluate("window.__x") is None


def test_logout_then_items_is_unreachable_again(page: Page, live_server):
    login(page, live_server)
    open_items_from_nav(page, live_server)
    page.get_by_role("button", name="登出").click()
    expect(page).to_have_url(live_server + "/login")
    page.goto(live_server + "/items")
    expect(page).to_have_url(live_server + "/login")
