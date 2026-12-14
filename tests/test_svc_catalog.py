import io
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.services.catalog import TRACKED_WAREHOUSES, parse_ec_report
from app.services.errors import ReportFormatError

FIXTURE = Path(__file__).parent / "fixtures" / "ec_report.csv"


def test_parse_ec_report_csv():
    rows = parse_ec_report(FIXTURE.read_bytes(), "ec_report.csv")
    assert [r.item_code for r in rows] == ["A1001", "B2002"]
    first = rows[0]
    assert (first.name, first.spec) == ("脊椎椎弓根螺釘", "6.0x50mm")
    # Only the five tracked warehouses are read; other columns (合計, 冠亞倉, 序號...) are ignored.
    assert set(first.qty_by_warehouse) == set(TRACKED_WAREHOUSES)
    assert first.qty_by_warehouse == {
        "冠亞暫存倉": 1234,
        "天誠寄存倉": 0,
        "林口長庚": 20,
        "台北長庚": 0,
        "基隆長庚": 46,
    }


def test_parse_ec_report_cp950_and_commas():
    data = '品項編碼,品項名稱,規格,冠亞暫存倉,林口長庚\nA1,螺釘,6.0x50,"1,234",\n'.encode("cp950")
    [r] = parse_ec_report(data, "r.csv")
    assert r.qty_by_warehouse["冠亞暫存倉"] == 1234
    assert r.qty_by_warehouse["林口長庚"] == 0


def _xlsx(rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_ec_report_xlsx_with_title_row_above_header():
    data = _xlsx(
        [
            ["按倉庫庫存", None, None, None],
            [],
            ["品項編碼", "品項名稱", "規格", "冠亞暫存倉", "天誠寄存倉", "序號"],
            ["A1", "螺釘", "6.0x50", 1234, None, 1],
            ["A2", "骨板", None, "2,000", 5.0, 2],
        ]
    )
    rows = parse_ec_report(data, "report.xlsx")
    assert [r.item_code for r in rows] == ["A1", "A2"]
    assert rows[0].qty_by_warehouse["冠亞暫存倉"] == 1234
    assert rows[0].qty_by_warehouse["天誠寄存倉"] == 0
    assert rows[1].spec == ""
    assert rows[1].qty_by_warehouse["冠亞暫存倉"] == 2000
    assert rows[1].qty_by_warehouse["天誠寄存倉"] == 5


@pytest.mark.parametrize(
    "data, filename",
    [
        ("品名,數量\n螺釘,1\n".encode("utf-8"), "r.csv"),  # no 品項編碼 header row
        (b"", "r.csv"),
        (b"not a spreadsheet", "r.xlsx"),
        (b"anything", "r.pdf"),
        ("品項編碼,品項名稱,冠亞暫存倉\nA1,螺釘,很多\n".encode("utf-8"), "r.csv"),  # non-numeric qty
    ],
)
def test_unreadable_report_is_rejected(data, filename):
    with pytest.raises(ReportFormatError):
        parse_ec_report(data, filename)
