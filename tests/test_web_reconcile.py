import io
import zipfile

import pytest
from openpyxl import Workbook

from app.services import documents
from app.services.catalog import MAX_COLUMNS, MAX_DATA_ROWS

HEADER = ["品項編碼", "品項名稱", "規格", "冠亞暫存倉", "天誠寄存倉", "林口長庚", "台北長庚", "基隆長庚"]


def csv_report(*rows) -> bytes:
    lines = [",".join(HEADER)] + [",".join(str(c) for c in r) for r in rows]
    return ("\n".join(lines) + "\n").encode()


def xlsx_report(*rows, header=HEADER) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(header)
    for r in rows:
        ws.append(list(r))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def post_report(client, data: bytes, filename="ec.csv"):
    return client.post("/reconcile", files={"file": (filename, data, "application/octet-stream")})


@pytest.fixture
def stocked(repos, user, bound_item, scan):
    """PoC: 冠亞暫存倉 holds 2 pieces of A1 脊椎螺釘."""
    doc = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.add_line(repos, doc, scan("L2"))
    documents.submit_simple(repos, doc, user)


def test_the_reconcile_page_needs_a_login(client):
    for r in (
        client.get("/reconcile", follow_redirects=False),
        client.post("/reconcile", files={"file": ("r.csv", b"x")}, follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_the_page_offers_an_upload_form_and_names_the_warehouses_it_compares(logged_in_client):
    r = logged_in_client.get("/reconcile")
    assert r.status_code == 200
    assert 'type="file"' in r.text and 'enctype="multipart/form-data"' in r.text and 'action="/reconcile"' in r.text
    for name in ("冠亞暫存倉", "天誠寄存倉", "林口長庚", "台北長庚", "基隆長庚"):
        assert name in r.text


def test_an_upload_shows_a_table_of_only_the_differences(logged_in_client, stocked):
    r = post_report(
        logged_in_client,
        csv_report(("A1", "脊椎螺釘", "6.0", 2, 0, 1, 0, 0), ("Z9", "只有EC", "", 0, 4, 0, 0, 0)),
    )
    assert r.status_code == 200
    for heading in ("品項編碼", "品項名稱", "倉庫", "EC 數量", "PoC 數量"):
        assert heading in r.text
    assert "只有EC" in r.text and "天誠寄存倉" in r.text  # EC has it, the PoC does not
    assert "林口長庚" in r.text  # EC 1, PoC 0
    assert "2 筆差異" in r.text
    assert "冠亞暫存倉</td>" not in r.text  # A1 agrees there (2 = 2): not listed


def test_a_poc_only_item_is_listed(logged_in_client, stocked):
    r = post_report(logged_in_client, csv_report(("B2", "別的品項", "", 0, 0, 0, 0, 0)))
    assert r.status_code == 200 and "脊椎螺釘" in r.text and "冠亞暫存倉" in r.text


def test_when_everything_agrees_the_page_says_so(logged_in_client, stocked):
    r = post_report(logged_in_client, csv_report(("A1", "脊椎螺釘", "", 2, 0, 0, 0, 0)))
    assert r.status_code == 200 and "全部一致" in r.text and "<table" not in r.text


def test_an_xlsx_report_works_and_its_formula_looking_text_is_shown_as_text(logged_in_client):
    wb = Workbook()
    ws = wb.active
    ws.append(HEADER)
    ws.append(["A1", None, "", 0, 0, 3, 0, 0])
    ws["B2"].value = "=1+1"
    ws["B2"].data_type = "s"  # real text that merely looks like a formula
    out = io.BytesIO()
    wb.save(out)
    r = post_report(logged_in_client, out.getvalue(), "ec.xlsx")
    assert r.status_code == 200 and "=1+1" in r.text


def test_names_are_escaped(logged_in_client):
    r = post_report(logged_in_client, csv_report(("A1", "<script>alert(1)</script>", "", 0, 0, 1, 0, 0)))
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text


@pytest.mark.parametrize(
    "data,filename,message",
    [
        (b"x" * 100, "ec.xlsx", "xlsx"),  # not a zip at all: spoofed extension
        (b"PK\x03\x04" + b"\x00" * 50, "ec.xlsx", "xlsx"),
        (xlsx_report(("A1", "x", "", 0, 0, 1, 0, 0)), "ec.csv", "編碼"),  # xlsx bytes under a .csv name
        (b"a,b\n1,2\n", "ec.txt", "xlsx 或 CSV"),
        (b"a,b\n1,2\n", "ec.csv", "品項編碼"),
        (csv_report().replace("林口長庚".encode(), b"X"), "ec.csv", "林口長庚"),  # a tracked warehouse column missing
        (csv_report(), "ec.csv", "沒有任何品項"),
        (csv_report(("A1\x00", "x", "", 0, 0, 1, 0, 0)), "ec.csv", "控制字元"),
        (csv_report(("A1", "x", "", "abc", 0, 1, 0, 0)), "ec.csv", "數量欄位"),
    ],
)
def test_a_bad_report_is_refused_with_a_message_and_a_400(logged_in_client, data, filename, message):
    r = post_report(logged_in_client, data, filename)
    assert r.status_code == 400 and message in r.text


def test_no_file_is_a_422(logged_in_client):
    assert logged_in_client.post("/reconcile").status_code == 422
    assert logged_in_client.post("/reconcile", data={"x": "y"}).status_code == 422


def test_oversize_uploads_are_refused_before_or_while_reading(logged_in_client):
    r = post_report(logged_in_client, b"x" * (10 * 1024 * 1024 + 1))
    assert r.status_code == 400 and "10 MB" in r.text
    r = logged_in_client.post(
        "/reconcile", files={"file": ("r.csv", csv_report())}, headers={"Content-Length": str(50 * 1024 * 1024)}
    )
    assert r.status_code == 400 and "10 MB" in r.text
    r = logged_in_client.post(
        "/reconcile", files={"file": ("r.csv", b"x" * (11 * 1024 * 1024))}, headers={"Content-Length": "100"}
    )
    assert r.status_code == 400 and "10 MB" in r.text


def test_a_zip_bomb_is_refused(logged_in_client):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", b"0" * (60 * 1024 * 1024))
    assert len(buf.getvalue()) < 10 * 1024 * 1024
    r = post_report(logged_in_client, buf.getvalue(), "ec.xlsx")
    assert r.status_code == 400 and "xlsx" in r.text


def test_too_many_columns_or_rows_are_refused(logged_in_client):
    wide = xlsx_report(("A1", "x", "", 0, 0, 1, 0, 0), header=HEADER + [f"c{i}" for i in range(MAX_COLUMNS)])
    assert post_report(logged_in_client, wide, "ec.xlsx").status_code == 400
    tall = csv_report(*[(f"I{i}", "x", "", 0, 0, 0, 0, 0) for i in range(MAX_DATA_ROWS + 1)])
    r = post_report(logged_in_client, tall)
    assert r.status_code == 400 and "列" in r.text


def test_reconciling_changes_nothing_in_the_database(logged_in_client, repos, stocked):
    before = {t: repos.export.rows(t) for t in ("movements", "documents", "document_lines", "items", "gtin_bindings")}
    post_report(logged_in_client, csv_report(("NEW1", "新品項", "規格", 0, 0, 5, 0, 0)))
    repos.rollback()
    after = {t: repos.export.rows(t) for t in before}
    assert after == before and repos.items.get("NEW1") is None


def test_a_post_from_another_origin_is_forbidden(logged_in_client):
    r = logged_in_client.post(
        "/reconcile", files={"file": ("r.csv", csv_report())}, headers={"Origin": "http://evil.example"}
    )
    assert r.status_code == 403


def test_the_nav_link_leads_to_the_page(logged_in_client):
    assert 'href="/reconcile"' in logged_in_client.get("/").text
    assert logged_in_client.get("/reconcile").status_code == 200
