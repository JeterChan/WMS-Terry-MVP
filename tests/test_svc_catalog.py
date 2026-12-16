import io
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.services.catalog import (
    TRACKED_WAREHOUSES,
    MAX_COLUMNS,
    MAX_DATA_ROWS,
    EcRow,
    import_items,
    parse_ec_report,
    search_items,
)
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


def test_import_items_then_reimport_updates_name_and_spec(repos):
    assert import_items(repos, [EcRow("A1", "螺釘", "6.0", {}), EcRow("A2", "骨板", "", {})]) == (2, 0)
    assert import_items(repos, [EcRow("A1", "螺釘 改", "7.0", {}), EcRow("A3", "導針", "", {})]) == (1, 1)
    [a1] = search_items(repos, "A1")
    assert (a1.name, a1.spec) == ("螺釘 改", "7.0")
    assert {i.code for i in search_items(repos, "")} == {"A1", "A2", "A3"}


def test_import_survives_commit_roundtrip(repos, session):
    import_items(repos, [EcRow("A1", "螺釘", "6.0", {})])
    session.expire_all()
    assert search_items(repos, "螺釘")[0].code == "A1"


def test_search_items_by_code_or_name(repos):
    import_items(
        repos,
        [EcRow("SCR-001", "椎弓根螺釘", "", {}), EcRow("PLT-002", "頸椎骨板", "", {}), EcRow("X9", "導針", "", {})],
    )
    assert [i.code for i in search_items(repos, "scr")] == ["SCR-001"]  # code, case-insensitive
    assert [i.code for i in search_items(repos, "骨板")] == ["PLT-002"]  # name
    assert search_items(repos, "不存在") == []
    assert [i.code for i in search_items(repos, "  導針 ")] == ["X9"]  # surrounding spaces ignored


# --- resource limits (hostile uploads) -------------------------------------


def _forge_uncompressed_size(xlsx: bytes, claimed: int) -> bytes:
    """Rewrite the central-directory size of every member, as a crafted zip would."""
    out = bytearray(xlsx)
    at = out.find(b"PK\x01\x02")
    while at != -1:
        out[at + 24 : at + 28] = claimed.to_bytes(4, "little")
        at = out.find(b"PK\x01\x02", at + 4)
    return bytes(out)


def test_raw_upload_over_10mb_is_rejected_for_csv_and_xlsx():
    big = b"x" * (10 * 1024 * 1024 + 1)
    for name in ("r.csv", "r.xlsx"):
        with pytest.raises(ReportFormatError, match="10 MB"):
            parse_ec_report(big, name)


@pytest.mark.parametrize(
    "claimed, why",
    [
        (60 * 1024 * 1024, "total uncompressed size"),
        (20 * 1024 * 1024, "compression ratio"),
    ],
)
def test_zip_member_declaring_huge_uncompressed_size_is_rejected(claimed, why):
    good = _xlsx([["品項編碼", "品項名稱"], ["A1", "螺釘"]])
    with pytest.raises(ReportFormatError):
        parse_ec_report(_forge_uncompressed_size(good, claimed), "bomb.xlsx")


def test_xlsx_with_xml_entity_expansion_is_rejected():
    good = _xlsx([["品項編碼", "品項名稱"], ["A1", "螺釘"]])
    src, dst = io.BytesIO(good), io.BytesIO()
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            body = zin.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                body = body.replace(
                    b"<worksheet",
                    b'<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]><worksheet',
                    1,
                )
            zout.writestr(info.filename, body)
    with pytest.raises(ReportFormatError):
        parse_ec_report(dst.getvalue(), "entity.xlsx")


def test_too_many_data_rows_is_rejected_for_csv_and_xlsx():
    rows = [["品項編碼", "品項名稱"]] + [[f"A{i}", "n"] for i in range(MAX_DATA_ROWS + 1)]
    csv_data = ("\n".join(",".join(r) for r in rows)).encode()
    with pytest.raises(ReportFormatError, match="20,000"):
        parse_ec_report(csv_data, "r.csv")
    with pytest.raises(ReportFormatError, match="20,000"):
        parse_ec_report(_xlsx(rows), "r.xlsx")


def test_exactly_the_row_limit_is_accepted():
    rows = [["品項編碼", "品項名稱"]] + [[f"A{i}", "n"] for i in range(MAX_DATA_ROWS)]
    assert len(parse_ec_report(_xlsx(rows), "r.xlsx")) == MAX_DATA_ROWS


def test_too_many_columns_is_rejected():
    header = ["品項編碼", "品項名稱"] + [f"c{i}" for i in range(MAX_COLUMNS)]
    csv_data = (",".join(header) + "\nA1,螺釘\n").encode()
    with pytest.raises(ReportFormatError, match="200"):
        parse_ec_report(csv_data, "r.csv")
    with pytest.raises(ReportFormatError, match="200"):
        parse_ec_report(_xlsx([header, ["A1", "螺釘"]]), "r.xlsx")


@pytest.mark.parametrize("cell", ["1.9", "1_000", "0x10", "1e3", "٣", "9" * 13])
def test_quantities_that_are_not_plain_integers_are_rejected(cell):
    data = f"品項編碼,品項名稱,規格,冠亞暫存倉\nA1,螺釘,6.0,{cell}\n".encode()
    with pytest.raises(ReportFormatError, match="數量欄位不是數字"):
        parse_ec_report(data, "r.csv")


def test_negative_and_whole_valued_quantities_are_accepted():
    data = '品項編碼,品項名稱,規格,冠亞暫存倉,林口長庚\nA1,螺釘,6.0,-3,"2,000.0"\n'.encode()
    [r] = parse_ec_report(data, "r.csv")
    assert r.qty_by_warehouse["冠亞暫存倉"] == -3 and r.qty_by_warehouse["林口長庚"] == 2000


def test_report_without_a_name_column_is_rejected():
    with pytest.raises(ReportFormatError, match="品項名稱"):
        parse_ec_report("品項編碼,規格\nA1,6.0\n".encode(), "r.csv")


def test_report_without_a_spec_column_keeps_the_existing_spec(repos):
    import_items(repos, [EcRow("A1", "螺釘", "6.0", {})])
    rows = parse_ec_report("品項編碼,品項名稱\nA1,螺釘 改\nA2,骨板\n".encode(), "r.csv")
    assert import_items(repos, rows) == (1, 1)
    [a1] = search_items(repos, "A1")
    assert (a1.name, a1.spec) == ("螺釘 改", "6.0")
    [a2] = search_items(repos, "A2")
    assert a2.spec == ""
