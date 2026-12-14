from pathlib import Path

from app.services.catalog import TRACKED_WAREHOUSES, parse_ec_report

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
