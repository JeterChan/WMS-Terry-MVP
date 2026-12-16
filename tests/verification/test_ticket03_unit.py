"""Independent verification of ticket #3「品項主檔匯入」 (spec #1, stories 8-10).

Maps to docs/test-plans/ticket-03.md. Service-level tests run on in-memory SQLite via the
shared `repos` fixture; HTTP tests go through TestClient (the smoke seam).
Fixtures are built from the real EC header (33 columns incl. 序號) in tests/fixtures/ec_report.csv.
"""

import ast
import csv
import inspect
import io
import re
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app.services import catalog
from app.services.catalog import (
    MAX_COLUMNS,
    MAX_DATA_ROWS,
    MAX_UPLOAD_BYTES,
    TRACKED_WAREHOUSES,
    EcRow,
    import_items,
    parse_ec_report,
    search_items,
)
from app.services.errors import ReportFormatError

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
REAL_FIXTURE = ROOT / "tests" / "fixtures" / "ec_report.csv"

# The real EC header: 33 columns, ends with the 序號 running number.
EC_HEADER = next(csv.reader(io.StringIO(REAL_FIXTURE.read_text(encoding="utf-8-sig"))))
assert len(EC_HEADER) == 33 and EC_HEADER[-1] == "序號" and EC_HEADER[0] == "品項編碼"


def ec_row(code, name, spec="", seq=1, **qty):
    """A full-width 33-column data row; qty keyed by warehouse name (other columns left blank)."""
    row = [""] * len(EC_HEADER)
    row[EC_HEADER.index("品項編碼")] = code
    row[EC_HEADER.index("品項名稱")] = name
    row[EC_HEADER.index("規格")] = spec
    for wh, value in qty.items():
        row[EC_HEADER.index(wh)] = value
    row[EC_HEADER.index("序號")] = seq
    return row


def ec_csv(rows, encoding="utf-8-sig", header=EC_HEADER, newline="\n") -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator=newline).writerows([header, *rows])
    return buf.getvalue().encode(encoding)


def xlsx_bytes(rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def by_code(rows):
    return {r.item_code: r for r in rows}


SAMPLE_ROWS = [
    ec_row(
        "A1001",
        "脊椎椎弓根螺釘",
        "6.0x50mm",
        1,
        合計="1,300",
        冠亞倉=500,
        冠亞暫存倉="1,234",
        基隆長庚=46,
        天誠寄存倉=0,
        林口長庚=20,
    ),
    ec_row("B2002", "人工椎間盤", "L 12mm", 2, 合計=15, 台北長庚=3, 林口長庚=5),
]


# =========================================================== AC1 formats / encodings


def test_real_fixture_utf8_bom_header_has_33_columns_and_parses():
    rows = parse_ec_report(REAL_FIXTURE.read_bytes(), "ec_report.csv")
    assert [r.item_code for r in rows] == ["A1001", "B2002"]
    assert rows[0].qty_by_warehouse == {
        "冠亞暫存倉": 1234,
        "天誠寄存倉": 0,
        "林口長庚": 20,
        "台北長庚": 0,
        "基隆長庚": 46,
    }


def test_bom_is_not_glued_onto_the_first_header_cell():
    # If the BOM survived, the header cell would be '﻿品項編碼' and no header would be found.
    assert REAL_FIXTURE.read_bytes().startswith(b"\xef\xbb\xbf")
    assert parse_ec_report(REAL_FIXTURE.read_bytes(), "x.csv")


def test_utf8_without_bom_is_read():
    rows = parse_ec_report(ec_csv(SAMPLE_ROWS, encoding="utf-8"), "r.csv")
    assert by_code(rows)["A1001"].name == "脊椎椎弓根螺釘"


def test_cp950_full_33_column_report_equals_utf8_bom_parse():
    utf8 = parse_ec_report(ec_csv(SAMPLE_ROWS, "utf-8-sig"), "r.csv")
    big5 = parse_ec_report(ec_csv(SAMPLE_ROWS, "cp950"), "r.csv")
    assert big5 == utf8 and len(big5) == 2


def test_cp950_bytes_are_not_valid_utf8_so_the_fallback_is_really_exercised():
    data = ec_csv(SAMPLE_ROWS, "cp950")
    with pytest.raises(UnicodeDecodeError):
        data.decode("utf-8-sig")
    assert by_code(parse_ec_report(data, "r.csv"))["B2002"].spec == "L 12mm"


def test_crlf_line_endings_and_quoted_multiline_name():
    rows = [ec_row("A1", "螺釘,加長\n(含墊片)", "6.0", 1, 冠亞暫存倉="2,000")]
    [r] = parse_ec_report(ec_csv(rows, newline="\r\n"), "r.csv")
    assert r.name == "螺釘,加長\n(含墊片)" and r.qty_by_warehouse["冠亞暫存倉"] == 2000


@pytest.mark.parametrize("filename", ["R.CSV", "report.Csv", "報表 2026.csv"])
def test_extension_matching_is_case_insensitive_csv(filename):
    assert parse_ec_report(ec_csv(SAMPLE_ROWS), filename)


def test_extension_matching_is_case_insensitive_xlsx():
    assert parse_ec_report(
        xlsx_bytes([["品項編碼", "品項名稱"], ["A1", "n"]]), "R.XLSX"
    )


@pytest.mark.parametrize("filename", ["r.xls", "r.txt", "r.pdf", "r", "", "csv"])
def test_other_file_types_rejected_with_chinese_message(filename):
    with pytest.raises(ReportFormatError, match="xlsx 或 CSV"):
        parse_ec_report(ec_csv(SAMPLE_ROWS), filename)


@pytest.mark.parametrize(
    "data",
    [
        "品項編碼,品項名稱\nA1,n\n".encode("utf-16"),  # Excel 'Unicode text'
        b"\xff\xff\xff",
        b"\x81\x20",
    ],
)
def test_undecodable_csv_gives_friendly_error_not_a_crash(data):
    with pytest.raises(ReportFormatError, match="編碼"):
        parse_ec_report(data, "r.csv")


# =========================================================== AC2 header row / ignored columns


def test_only_code_name_spec_and_five_tracked_warehouses_are_read():
    [r, _] = parse_ec_report(ec_csv(SAMPLE_ROWS), "r.csv")
    assert (
        set(r.qty_by_warehouse)
        == set(TRACKED_WAREHOUSES)
        == {"冠亞暫存倉", "天誠寄存倉", "林口長庚", "台北長庚", "基隆長庚"}
    )
    assert {f for f in r.__dataclass_fields__} == {
        "item_code",
        "name",
        "spec",
        "qty_by_warehouse",
    }


def test_serial_number_and_other_columns_are_ignored_even_when_garbage():
    rows = [
        ec_row(
            "A1",
            "螺釘",
            "6.0",
            seq="第一筆",
            合計="n/a",
            冠亞倉="???",
            不合格品倉="-",
            天誠倉="x",
            林口長庚=7,
        ),
    ]
    [r] = parse_ec_report(ec_csv(rows), "r.csv")
    assert r.item_code == "A1" and r.qty_by_warehouse["林口長庚"] == 7


def test_serial_number_column_is_never_taken_for_the_item_code():
    # 序號 is the *last* column; a row whose 品項編碼 is blank must be skipped, not coded "1".
    rows = [ec_row("", "孤兒列", "", 1, 林口長庚=3), ec_row("A1", "螺釘", "", 2)]
    assert [r.item_code for r in parse_ec_report(ec_csv(rows), "r.csv")] == ["A1"]


def test_xlsx_with_title_rows_above_the_real_header_matches_csv_parse():
    title = [
        ["EC 按倉庫庫存報表"] + [None] * 32,
        [],
        ["製表日期", "2026-12-14"] + [None] * 31,
    ]
    data = xlsx_bytes(
        title
        + [EC_HEADER]
        + [
            ec_row(
                "A1001",
                "脊椎椎弓根螺釘",
                "6.0x50mm",
                1,
                合計=1300,
                冠亞暫存倉="1,234",
                基隆長庚=46.0,
                林口長庚=20,
            ),
            ec_row("B2002", "人工椎間盤", "L 12mm", 2, 台北長庚=3, 林口長庚="5"),
        ]
    )
    rows = parse_ec_report(data, "ec.xlsx")
    assert [r.item_code for r in rows] == ["A1001", "B2002"]
    assert rows[0].qty_by_warehouse == {
        "冠亞暫存倉": 1234,
        "天誠寄存倉": 0,
        "林口長庚": 20,
        "台北長庚": 0,
        "基隆長庚": 46,
    }
    assert (
        rows[1].qty_by_warehouse["台北長庚"] == 3
        and rows[1].qty_by_warehouse["林口長庚"] == 5
    )


def test_header_within_first_101_rows_is_found_but_later_is_refused():
    def pad(n):
        return [["說明"]] * n

    ok = xlsx_bytes(pad(100) + [["品項編碼", "品項名稱"], ["A1", "n"]])
    assert parse_ec_report(ok, "r.xlsx")[0].item_code == "A1"
    late = xlsx_bytes(pad(150) + [["品項編碼", "品項名稱"], ["A1", "n"]])
    with pytest.raises(ReportFormatError, match="品項編碼"):
        parse_ec_report(late, "r.xlsx")


def test_missing_header_gives_message_naming_the_header():
    with pytest.raises(ReportFormatError, match="找不到含「品項編碼」的表頭列"):
        parse_ec_report("品名,數量\n螺釘,1\n".encode(), "r.csv")


def test_header_only_report_yields_no_items_and_import_is_0_0(repos):
    rows = parse_ec_report(ec_csv([]), "r.csv")
    assert rows == [] and import_items(repos, rows) == (0, 0)


def test_missing_tracked_warehouse_columns_default_to_zero():
    [r] = parse_ec_report("品項編碼,品項名稱,規格\nA1,螺釘,6\n".encode(), "r.csv")
    assert r.qty_by_warehouse == dict.fromkeys(TRACKED_WAREHOUSES, 0)


def test_values_are_stripped_and_blank_code_rows_skipped():
    data = (
        "品項編碼,品項名稱,規格\n  A1 ,  螺釘 , 6.0 \n,,\n   ,x,y\nA2,骨板,\n".encode()
    )
    rows = parse_ec_report(data, "r.csv")
    assert [(r.item_code, r.name, r.spec) for r in rows] == [
        ("A1", "螺釘", "6.0"),
        ("A2", "骨板", ""),
    ]


# =========================================================== AC3 numbers: thousands separators, blanks = 0


@pytest.mark.parametrize(
    "cell, expected",
    [
        ("1,234", 1234),
        ("12,345,678", 12345678),
        ("", 0),
        ("   ", 0),
        ("0", 0),
        ("500", 500),
        ("1,234.0", 1234),
        (" 7 ", 7),
    ],
)
def test_csv_quantity_cells(cell, expected):
    [r] = parse_ec_report(ec_csv([ec_row("A1", "n", 冠亞暫存倉=cell)]), "r.csv")
    assert r.qty_by_warehouse["冠亞暫存倉"] == expected


@pytest.mark.parametrize(
    "cell, expected",
    [(1234, 1234), (1234.0, 1234), ("1,234", 1234), (None, 0), ("", 0), (0, 0)],
)
def test_xlsx_quantity_cells(cell, expected):
    data = xlsx_bytes([EC_HEADER, ec_row("A1", "n", 冠亞暫存倉=cell)])
    [r] = parse_ec_report(data, "r.xlsx")
    assert r.qty_by_warehouse["冠亞暫存倉"] == expected


def test_cp950_with_thousands_and_blanks_on_all_tracked_columns():
    rows = [
        ec_row(
            "A1",
            "脊椎椎弓根螺釘",
            "6.0",
            1,
            冠亞暫存倉="1,234",
            天誠寄存倉="",
            林口長庚="20",
            台北長庚=" ",
            基隆長庚="12,000",
        )
    ]
    [r] = parse_ec_report(ec_csv(rows, "cp950"), "r.csv")
    assert r.qty_by_warehouse == {
        "冠亞暫存倉": 1234,
        "天誠寄存倉": 0,
        "林口長庚": 20,
        "台北長庚": 0,
        "基隆長庚": 12000,
    }


@pytest.mark.parametrize("cell", ["很多", "abc", "12 pcs", "1,2,x"])
def test_non_numeric_tracked_quantity_is_a_friendly_error(cell):
    with pytest.raises(ReportFormatError, match="數量欄位不是數字"):
        parse_ec_report(ec_csv([ec_row("A1", "n", 林口長庚=cell)]), "r.csv")


@pytest.mark.parametrize("cell", ["inf", "Infinity", "-inf", "1e999"])
def test_infinite_looking_quantity_is_a_friendly_error_not_an_unhandled_exception(cell):
    # float('inf') parses, int(inf) raises OverflowError (not ValueError) -> must still be ReportFormatError.
    with pytest.raises(ReportFormatError):
        parse_ec_report(ec_csv([ec_row("A1", "n", 林口長庚=cell)]), "r.csv")


# =========================================================== AC4 import: 新增 N、更新 M; reimport updates


def test_first_import_creates_second_import_updates_name_and_spec(repos):
    first = parse_ec_report(ec_csv(SAMPLE_ROWS), "r.csv")
    assert import_items(repos, first) == (2, 0)
    changed = [
        ec_row("A1001", "脊椎椎弓根螺釘（新版）", "7.0x55mm", 1),
        ec_row("C3003", "導針", "", 2),
    ]
    assert import_items(repos, parse_ec_report(ec_csv(changed), "r.csv")) == (1, 1)
    [a] = search_items(repos, "A1001")
    assert (a.name, a.spec) == ("脊椎椎弓根螺釘（新版）", "7.0x55mm")
    [b] = search_items(repos, "B2002")  # not in second file: untouched
    assert (b.name, b.spec) == ("人工椎間盤", "L 12mm")


def test_reimport_can_blank_out_a_spec(repos):
    import_items(repos, parse_ec_report(ec_csv([ec_row("A1", "n", "6.0")]), "r.csv"))
    assert import_items(
        repos, parse_ec_report(ec_csv([ec_row("A1", "n", "")]), "r.csv")
    ) == (0, 1)
    assert search_items(repos, "A1")[0].spec == ""


def test_identical_reimport_counts_everything_as_updated(repos):
    rows = parse_ec_report(ec_csv(SAMPLE_ROWS), "r.csv")
    import_items(repos, rows)
    assert import_items(repos, rows) == (0, 2)


def test_csv_and_xlsx_of_same_report_import_to_same_master(repos):
    csv_rows = parse_ec_report(ec_csv(SAMPLE_ROWS), "r.csv")
    xlsx_rows = parse_ec_report(xlsx_bytes([EC_HEADER, *SAMPLE_ROWS]), "r.xlsx")
    assert csv_rows == xlsx_rows
    assert import_items(repos, csv_rows) == (2, 0)
    assert import_items(repos, xlsx_rows) == (0, 2)


def test_item_codes_are_case_sensitive_distinct_keys_and_keep_leading_zeros(repos):
    data = ec_csv(
        [
            ec_row("a1", "小寫", 序號=1),
            ec_row("A1", "大寫", 序號=2),
            ec_row("00123", "前導零", 序號=3),
        ]
    )
    assert import_items(repos, parse_ec_report(data, "r.csv")) == (3, 0)
    assert {i.code for i in search_items(repos, "")} == {"a1", "A1", "00123"}


def test_numeric_item_codes_in_xlsx_are_read_as_text_without_trailing_dot_zero():
    data = xlsx_bytes(
        [
            ["品項編碼", "品項名稱"],
            [12345, "整數碼"],
            [67890.0, "浮點碼"],
            ["X-1", "文字碼"],
        ]
    )
    assert [r.item_code for r in parse_ec_report(data, "r.xlsx")] == [
        "12345",
        "67890",
        "X-1",
    ]


def test_duplicate_code_within_one_file_does_not_crash_and_last_row_wins(repos):
    data = ec_csv([ec_row("A1", "第一", "s1", 1), ec_row("A1", "第二", "s2", 2)])
    created, updated = import_items(repos, parse_ec_report(data, "r.csv"))
    assert created + updated == 2
    [a] = search_items(repos, "A1")
    assert (a.name, a.spec) == ("第二", "s2")


def test_import_is_persisted_after_commit(repos, session):
    import_items(repos, parse_ec_report(ec_csv(SAMPLE_ROWS), "r.csv"))
    session.expire_all()
    assert {i.code for i in search_items(repos, "")} == {"A1001", "B2002"}


def test_imported_items_are_registered_master_items(repos):
    import_items(repos, parse_ec_report(ec_csv(SAMPLE_ROWS), "r.csv"))
    assert all(i.registered for i in search_items(repos, ""))


def test_unicode_and_emoji_names_roundtrip(repos):
    import_items(repos, [EcRow("U1", "骨釘 𠀀 🔩 ① Ⅳ", "φ6.0×50", {})])
    [u] = search_items(repos, "U1")
    assert (u.name, u.spec) == ("骨釘 𠀀 🔩 ① Ⅳ", "φ6.0×50")


# =========================================================== AC5 search


@pytest.fixture
def catalog_items(repos):
    import_items(
        repos,
        [
            EcRow("SCR-001", "椎弓根螺釘", "6.0x50", {}),
            EcRow("PLT-002", "頸椎骨板", "螺釘孔 4", {}),
            EcRow("X_9", "導針 100%", "", {}),
            EcRow("X19", "其他", "", {}),
        ],
    )


def test_search_matches_code_or_name_substring_case_insensitive(repos, catalog_items):
    assert [i.code for i in search_items(repos, "scr-0")] == ["SCR-001"]
    assert [i.code for i in search_items(repos, "骨板")] == ["PLT-002"]
    assert [i.code for i in search_items(repos, "螺釘")] == [
        "SCR-001"
    ]  # PLT-002 only has it in spec


def test_search_does_not_match_spec_only_text(repos, catalog_items):
    assert (
        search_items(repos, "6.0x50") == []
    )  # spec is shown, but search is by code or name only


def test_search_empty_query_lists_everything_ordered_by_code(repos, catalog_items):
    assert [i.code for i in search_items(repos, "")] == [
        "PLT-002",
        "SCR-001",
        "X19",
        "X_9",
    ]
    assert [i.code for i in search_items(repos, "   ")] == [
        "PLT-002",
        "SCR-001",
        "X19",
        "X_9",
    ]


def test_search_treats_like_wildcards_literally(repos, catalog_items):
    assert [i.code for i in search_items(repos, "_")] == [
        "X_9"
    ]  # not 'any single character'
    assert [i.code for i in search_items(repos, "%")] == [
        "X_9"
    ]  # matches the literal % in the name
    assert [i.code for i in search_items(repos, "X_9")] == ["X_9"]  # X19 must not match
    assert search_items(repos, "\\") == []


def test_search_no_match_is_empty_list(repos, catalog_items):
    assert search_items(repos, "不存在的品項") == []


def test_search_limit_is_applied(repos):
    import_items(repos, [EcRow(f"L{i:03d}", f"品{i}", "", {}) for i in range(30)])
    assert len(search_items(repos, "L")) == 20  # default
    assert len(search_items(repos, "L", limit=5)) == 5


def test_search_survives_sql_injection_looking_input(repos, catalog_items):
    assert search_items(repos, "'; DROP TABLE items; --") == []
    assert len(search_items(repos, "")) == 4


# =========================================================== Global constraints: upload hardening


def _rewrite_zip(xlsx: bytes, sheet_edit) -> bytes:
    src, dst = zipfile.ZipFile(io.BytesIO(xlsx)), io.BytesIO()
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            body = src.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                body = sheet_edit(body)
            out.writestr(info.filename, body)
    return dst.getvalue()


GOOD_XLSX = xlsx_bytes([["品項編碼", "品項名稱"], ["A1", "n"]])


def test_exactly_the_size_cap_is_not_refused_for_size():
    data = b"x" * MAX_UPLOAD_BYTES
    with pytest.raises(ReportFormatError) as e:
        parse_ec_report(data, "r.csv")
    assert "10 MB" not in str(e.value)  # refused for being unreadable, not for size
    with pytest.raises(ReportFormatError, match="10 MB"):
        parse_ec_report(data + b"x", "r.csv")


def test_real_compressed_zip_bomb_by_total_uncompressed_size_is_refused():
    bomb = _rewrite_zip(GOOD_XLSX, lambda body: body + b" " * (60 * 1024 * 1024))
    assert len(bomb) < MAX_UPLOAD_BYTES  # small on the wire, huge when unpacked
    with pytest.raises(ReportFormatError, match="解壓縮"):
        parse_ec_report(bomb, "bomb.xlsx")


def test_real_compressed_zip_bomb_by_ratio_is_refused():
    bomb = _rewrite_zip(GOOD_XLSX, lambda body: body + b" " * (30 * 1024 * 1024))
    with pytest.raises(ReportFormatError, match="壓縮比"):
        parse_ec_report(bomb, "bomb.xlsx")


def test_moderately_compressible_sheet_below_10mb_is_not_flagged_as_a_bomb():
    ok = _rewrite_zip(GOOD_XLSX, lambda body: body + b" " * (5 * 1024 * 1024))
    assert [r.item_code for r in parse_ec_report(ok, "r.xlsx")] == ["A1"]


def test_xml_external_entity_is_refused_and_does_not_leak(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET-CONTENT")
    xxe = _rewrite_zip(
        GOOD_XLSX,
        lambda b: b.replace(
            b"<worksheet",
            f'<!DOCTYPE x [<!ENTITY e SYSTEM "file://{secret}">]><worksheet'.encode(),
            1,
        ),
    )
    with pytest.raises(ReportFormatError) as e:
        parse_ec_report(xxe, "xxe.xlsx")
    assert "TOP-SECRET" not in str(e.value)


def test_billion_laughs_entity_expansion_is_refused_quickly():
    laughs = (
        b'<!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
        b'<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;"><!ENTITY d "&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;">]><worksheet'
    )
    bomb = _rewrite_zip(GOOD_XLSX, lambda b: b.replace(b"<worksheet", laughs, 1))
    start = time.monotonic()
    with pytest.raises(ReportFormatError):
        parse_ec_report(bomb, "laughs.xlsx")
    assert time.monotonic() - start < 5


def test_openpyxl_is_running_with_defusedxml_installed():
    import openpyxl.xml

    assert openpyxl.xml.DEFUSEDXML is True
    import defusedxml  # noqa: F401  (declared dependency)


def test_row_limit_boundary_20000_ok_20001_refused_for_csv():
    def report(n):
        return ec_csv([ec_row(f"A{i}", "n", 序號=i) for i in range(n)])

    assert len(parse_ec_report(report(MAX_DATA_ROWS), "r.csv")) == MAX_DATA_ROWS
    with pytest.raises(ReportFormatError, match="20,000"):
        parse_ec_report(report(MAX_DATA_ROWS + 1), "r.csv")


def test_blank_code_rows_still_count_toward_the_row_cap():
    rows = [["品項編碼", "品項名稱"]] + [["", ""]] * (MAX_DATA_ROWS + 1)
    data = "\n".join(",".join(r) for r in rows).encode()
    with pytest.raises(ReportFormatError, match="20,000"):
        parse_ec_report(data, "r.csv")


def test_column_limit_boundary_200_ok_201_refused_for_header_and_data_rows():
    header = ["品項編碼", "品項名稱"] + [f"c{i}" for i in range(MAX_COLUMNS - 2)]
    assert len(header) == MAX_COLUMNS
    ok = (",".join(header) + "\nA1,螺釘\n").encode()
    assert parse_ec_report(ok, "r.csv")[0].item_code == "A1"
    wide_header = (",".join(header + ["extra"]) + "\nA1,螺釘\n").encode()
    with pytest.raises(ReportFormatError, match="200"):
        parse_ec_report(wide_header, "r.csv")
    wide_data = (
        ",".join(header) + "\nA1,螺釘," + ",".join(["z"] * MAX_COLUMNS) + "\n"
    ).encode()
    with pytest.raises(ReportFormatError, match="200"):
        parse_ec_report(wide_data, "r.csv")
    with pytest.raises(ReportFormatError, match="200"):
        parse_ec_report(xlsx_bytes([header + ["extra"], ["A1", "螺釘"]]), "r.xlsx")


def test_trailing_empty_columns_do_not_count_toward_the_column_cap():
    header = ["品項編碼", "品項名稱"] + [""] * 400
    assert (
        parse_ec_report((",".join(header) + "\nA1,螺釘\n").encode(), "r.csv")[0].name
        == "螺釘"
    )


def test_20000_row_report_imports_in_reasonable_time(repos):
    rows = parse_ec_report(
        ec_csv([ec_row(f"A{i:05d}", f"品{i}", 序號=i) for i in range(MAX_DATA_ROWS)]),
        "r.csv",
    )
    start = time.monotonic()
    assert import_items(repos, rows) == (MAX_DATA_ROWS, 0)
    assert import_items(repos, rows) == (0, MAX_DATA_ROWS)
    assert time.monotonic() - start < 60


def test_xlsx_with_a_wrong_dimension_tag_is_still_read_completely():
    import re

    good = xlsx_bytes(
        [
            ["品項編碼", "品項名稱", "規格", "冠亞暫存倉"],
            ["A1", "n", "s", 5],
            ["A2", "n2", "s2", 6],
        ]
    )
    wrong = _rewrite_zip(
        good,
        lambda b: re.sub(rb'<dimension ref="[^"]*"\s*/>', b'<dimension ref="A1"/>', b),
    )
    assert [r.item_code for r in parse_ec_report(wrong, "r.xlsx")] == ["A1", "A2"]


# =========================================================== HTTP smoke seam


def upload(client, data: bytes, filename: str = "ec_report.csv", field: str = "file"):
    return client.post(
        "/items/import", files={field: (filename, data, "application/octet-stream")}
    )


@pytest.fixture
def lenient_client(app, user_with_password):
    """Logged-in client that returns 500 responses instead of re-raising server exceptions."""
    c = TestClient(
        app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
    )
    assert (
        c.post(
            "/login",
            data={"username": "alice", "password": "pw"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    return c


def rows_in(html: str) -> list[str]:
    return re.findall(r"<tr><td>([^<]*)</td>", html)


def test_nav_links_to_items_page_and_page_is_chinese(logged_in_client):
    home = logged_in_client.get("/").text
    assert '<a href="/items">品項</a>' in home
    page = logged_in_client.get("/items")
    assert page.status_code == 200 and '<html lang="zh-Hant">' in page.text
    for label in ("品項", "匯入 EC", "上傳匯入", "搜尋", "尚無品項"):
        assert label in page.text
    assert 'name="file"' in page.text and 'name="q"' in page.text


def test_anonymous_cannot_see_or_import(client):
    for r in (
        client.get("/items", follow_redirects=False),
        client.get("/items?q=a", follow_redirects=False),
        client.post(
            "/items/import",
            files={"file": ("r.csv", ec_csv(SAMPLE_ROWS))},
            follow_redirects=False,
        ),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_anonymous_import_does_not_create_items(client, session, repos):
    client.post(
        "/items/import",
        files={"file": ("r.csv", ec_csv(SAMPLE_ROWS))},
        follow_redirects=False,
    )
    assert search_items(repos, "") == []


def test_logged_out_session_can_no_longer_use_items(logged_in_client):
    logged_in_client.post("/logout", follow_redirects=False)
    assert logged_in_client.get("/items", follow_redirects=False).status_code == 303


def test_import_post_rejects_foreign_missing_and_null_origin(logged_in_client, repos):
    files = {"file": ("r.csv", ec_csv(SAMPLE_ROWS))}
    for headers in (
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver.evil.example"},
    ):
        assert (
            logged_in_client.post(
                "/items/import", files=files, headers=headers
            ).status_code
            == 403
        )
    no_origin = TestClient(logged_in_client.app, cookies=logged_in_client.cookies)
    assert no_origin.post("/items/import", files=files).status_code == 403
    assert search_items(repos, "") == []


def test_import_post_accepts_same_origin_referer_fallback(logged_in_client, repos):
    c = TestClient(logged_in_client.app, cookies=logged_in_client.cookies)
    r = c.post(
        "/items/import",
        files={"file": ("r.csv", ec_csv(SAMPLE_ROWS))},
        headers={"Referer": "http://testserver/items"},
    )
    assert r.status_code == 200 and "新增 2、更新 0" in r.text


def test_http_upload_real_33_column_csv_utf8_bom_then_reimport_with_changes(
    logged_in_client,
):
    r = upload(logged_in_client, REAL_FIXTURE.read_bytes())
    assert r.status_code == 200 and "匯入完成：新增 2、更新 0" in r.text
    assert rows_in(r.text) == ["A1001", "B2002"]
    changed = ec_csv(
        [ec_row("A1001", "改名後的螺釘", "9.9", 1), ec_row("N1", "新品", "", 2)]
    )
    r2 = upload(logged_in_client, changed)
    assert "新增 1、更新 1" in r2.text
    page = logged_in_client.get("/items").text
    assert "改名後的螺釘" in page and "9.9" in page and "脊椎椎弓根螺釘" not in page
    assert "人工椎間盤" in page  # absent from the second file: kept


def test_http_upload_cp950_csv_with_thousands_and_blanks(logged_in_client):
    data = ec_csv(
        [ec_row("K1", "脊椎椎弓根螺釘", "6.0", 1, 冠亞暫存倉="1,234", 林口長庚="")],
        "cp950",
    )
    r = upload(logged_in_client, data)
    assert (
        r.status_code == 200
        and "新增 1、更新 0" in r.text
        and "脊椎椎弓根螺釘" in r.text
    )


def test_http_upload_xlsx_with_title_row(logged_in_client):
    data = xlsx_bytes([["EC 按倉庫庫存"], [], EC_HEADER, *SAMPLE_ROWS])
    r = upload(logged_in_client, data, "ec.xlsx")
    assert r.status_code == 200 and "新增 2、更新 0" in r.text
    again = upload(logged_in_client, data, "ec.xlsx")
    assert "新增 0、更新 2" in again.text


def test_http_search_by_code_and_by_name_after_xlsx_import(logged_in_client):
    upload(logged_in_client, xlsx_bytes([EC_HEADER, *SAMPLE_ROWS]), "ec.xlsx")
    assert rows_in(logged_in_client.get("/items", params={"q": "a1001"}).text) == [
        "A1001"
    ]
    assert rows_in(logged_in_client.get("/items", params={"q": "椎間盤"}).text) == [
        "B2002"
    ]
    both = logged_in_client.get("/items", params={"q": ""}).text
    assert rows_in(both) == ["A1001", "B2002"]
    miss = logged_in_client.get("/items", params={"q": "沒有"}).text
    assert "找不到符合「沒有」的品項" in miss and rows_in(miss) == []


def test_http_search_box_keeps_the_query(logged_in_client):
    upload(logged_in_client, REAL_FIXTURE.read_bytes())
    assert 'value="螺釘"' in logged_in_client.get("/items", params={"q": "螺釘"}).text


def test_page_lists_up_to_200_but_search_still_finds_any_item(logged_in_client, repos):
    import_items(repos, [EcRow(f"M{i:04d}", f"品{i}", "", {}) for i in range(250)])
    assert len(rows_in(logged_in_client.get("/items").text)) == 200
    assert rows_in(logged_in_client.get("/items", params={"q": "M0249"}).text) == [
        "M0249"
    ]


def test_item_text_is_html_escaped_in_list_and_in_search_echo(logged_in_client):
    evil = ec_csv(
        [ec_row("E1", "<script>alert(1)</script>", '"><img src=x onerror=1>', 1)]
    )
    upload(logged_in_client, evil)
    page = logged_in_client.get("/items").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert "<img src=x" not in page
    echoed = logged_in_client.get("/items", params={"q": "<b>x</b>"}).text
    assert "<b>x</b>" not in echoed and "&lt;b&gt;" in echoed


@pytest.mark.parametrize(
    "data, filename, expect",
    [
        ("品名,數量\n螺釘,1\n".encode(), "bad.csv", "品項編碼"),
        (b"", "empty.csv", "品項編碼"),
        (b"%PDF-1.4 hello", "scan.pdf", "xlsx 或 CSV"),
        (b"PK\x03\x04 not really", "broken.xlsx", "xlsx"),
        (b"\x00\x01\x02\x03" * 100, "noise.xlsx", "xlsx"),
        (b"\xff\xfe\x00\x00", "weird.csv", "編碼"),
        ("品項編碼,品項名稱,林口長庚\nA1,螺釘,很多\n".encode(), "qty.csv", "數量"),
    ],
)
def test_http_bad_files_get_400_with_a_chinese_reason_and_change_nothing(
    logged_in_client, data, filename, expect
):
    r = upload(logged_in_client, data, filename)
    assert r.status_code == 400
    assert (
        re.search(r'<p class="error">[^<]*[一-鿿][^<]*</p>', r.text)
        and expect in r.text
    )
    assert "<nav>" in r.text and 'name="file"' in r.text  # still a usable page
    assert "尚無品項" in logged_in_client.get("/items").text


def test_http_bad_file_leaves_existing_items_untouched_even_if_error_is_on_a_late_row(
    logged_in_client,
):
    upload(logged_in_client, REAL_FIXTURE.read_bytes())
    rows = [
        ec_row("A1001", "不該被套用的新名稱", "x", 1),
        ec_row("Z9", "新品", 序號=2),
        ec_row("Q1", "壞列", 林口長庚="很多", 序號=3),
    ]
    assert upload(logged_in_client, ec_csv(rows)).status_code == 400
    page = logged_in_client.get("/items").text
    assert "脊椎椎弓根螺釘" in page and "不該被套用" not in page and "Z9" not in page


@pytest.mark.parametrize("cell", ["inf", "1e999"])
def test_http_infinite_quantity_is_a_400_not_a_500(lenient_client, cell):
    r = upload(lenient_client, ec_csv([ec_row("A1", "n", 林口長庚=cell)]))
    assert r.status_code == 400 and "數量" in r.text


@pytest.mark.parametrize(
    "blob",
    [
        b"",
        b"PK",
        b"PK\x05\x06" + b"\x00" * 18,
        b"\x89PNG\r\n",
        b"{}",
        bytes(range(256)) * 50,
    ],
)
@pytest.mark.parametrize("filename", ["a.xlsx", "a.csv"])
def test_http_garbage_never_causes_a_server_error(lenient_client, blob, filename):
    assert upload(lenient_client, blob, filename).status_code in (400, 422)


def test_http_no_file_part_wrong_field_name_and_non_multipart_are_friendly(
    logged_in_client,
):
    for r in (
        logged_in_client.post("/items/import"),
        upload(logged_in_client, b"x", "r.csv", field="upload"),
        logged_in_client.post("/items/import", data={"file": "text"}),
    ):
        assert (
            r.status_code == 422
            and "請選擇要上傳的檔案" in r.text
            and "<nav>" in r.text
        )


def test_http_upload_of_exactly_10mb_is_accepted_and_one_byte_more_is_refused(
    logged_in_client,
):
    head = "品項編碼,品項名稱\n"
    body = [f"B{i:03d},{'n' * 100_000}\n" for i in range(104)]
    pad = MAX_UPLOAD_BYTES - len((head + "".join(body)).encode())
    assert 0 < pad < 131_000
    exact = (head + "".join(body) + f"LAST,{'n' * (pad - 5)}").encode()
    assert len(exact) == MAX_UPLOAD_BYTES
    ok = upload(logged_in_client, exact)
    assert ok.status_code == 200 and "新增 105、更新 0" in ok.text
    over = upload(logged_in_client, exact + b"n")
    assert over.status_code == 400 and "10 MB" in over.text


def test_http_real_zip_bomb_and_xxe_xlsx_are_refused(logged_in_client):
    bomb = _rewrite_zip(GOOD_XLSX, lambda b: b + b" " * (60 * 1024 * 1024))
    r = upload(logged_in_client, bomb, "bomb.xlsx")
    assert r.status_code == 400 and "已拒絕" in r.text
    xxe = _rewrite_zip(
        GOOD_XLSX,
        lambda b: b.replace(
            b"<worksheet",
            b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/hosts">]><worksheet',
            1,
        ),
    )
    assert upload(logged_in_client, xxe, "xxe.xlsx").status_code == 400
    assert "尚無品項" in logged_in_client.get("/items").text


def test_http_20001_rows_refused_with_row_cap_message(logged_in_client):
    data = ec_csv([ec_row(f"A{i}", "n", 序號=i) for i in range(MAX_DATA_ROWS + 1)])
    r = upload(logged_in_client, data)
    assert r.status_code == 400 and "20,000" in r.text
    assert "尚無品項" in logged_in_client.get("/items").text


# =========================================================== Global constraints: layering (static)


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text())


def test_catalog_service_does_not_touch_sqlalchemy_or_the_session():
    tree = _tree(APP / "services" / "catalog.py")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
            assert not any(
                m.startswith("sqlalchemy") or m.startswith("app.repositories.")
                for m in mods
            ), mods
        if isinstance(node, ast.Attribute):
            assert node.attr not in {
                "session",
                "execute",
                "scalars",
                "scalar",
                "query",
            }, node.lineno


def test_catalog_data_operations_take_repos_first_and_parser_is_pure():
    for name in ("import_items", "search_items"):
        first = next(
            iter(inspect.signature(getattr(catalog, name)).parameters.values())
        )
        assert first.name == "repos", name
    params = list(inspect.signature(catalog.parse_ec_report).parameters)
    assert params == ["data", "filename", "require_warehouses"]  # pure function (flag added by ticket #11): no repos, no I/O


def test_items_repo_is_the_only_place_that_queries_items():
    offenders = []
    for path in APP.rglob("*.py"):
        if "repositories" in path.parts:
            continue
        for node in ast.walk(_tree(path)):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("sqlalchemy")
            ):
                if {a.name for a in node.names} & {
                    "select",
                    "or_",
                    "and_",
                    "func",
                    "text",
                }:
                    offenders.append((path.name, node.lineno))
    assert not offenders


def test_items_page_layer_only_calls_catalog_services():
    tree = _tree(APP / "web" / "items_routes.py")
    repo_attrs = {"items", "users", "warehouses", "movements", "documents"}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "repos"
        ):
            assert node.attr not in repo_attrs, (
                node.lineno
            )  # repos.items.* belongs to the service layer
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("app.repositories."), node.module
            assert not (
                node.module == "app.models" and "Item" in {a.name for a in node.names}
            )
    called = {
        n.func.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "catalog"
    }
    assert {"search_items", "parse_ec_report", "import_items"} <= called


def test_item_repo_exposes_no_delete():
    from app.repositories.items import ItemRepo

    assert not [n for n in dir(ItemRepo) if n.startswith(("delete", "remove"))]


# =========================================================== re-verification after 5f10ae2: strict quantities, headers, width


@pytest.mark.parametrize(
    "cell",
    [
        "1.9",
        "1.5",
        "0.1",
        "1_000",
        "1e3",
        "1E3",
        "0x10",
        "inf",
        "-inf",
        "nan",
        "1 2",
        "١٢٣",
        "1,2.5",
        "9" * 13,
        "--1",
        "+5",
    ],
)
def test_quantities_must_be_whole_numbers_csv(cell):
    with pytest.raises(ReportFormatError, match="數量欄位不是數字"):
        parse_ec_report(ec_csv([ec_row("A1", "n", 林口長庚=cell)]), "r.csv")


@pytest.mark.parametrize("cell", [1.9, 0.5, "1_000", "1e3"])
def test_quantities_must_be_whole_numbers_xlsx(cell):
    data = xlsx_bytes([EC_HEADER, ec_row("A1", "n", 台北長庚=cell)])
    with pytest.raises(ReportFormatError):
        parse_ec_report(data, "r.xlsx")


@pytest.mark.parametrize(
    "cell, expected",
    [
        ("1.0", 1),
        ("1,234.00", 1234),
        ("-5", -5),
        ("007", 7),
        ("999,999,999,999", 999_999_999_999),
    ],
)
def test_whole_number_spellings_still_accepted(cell, expected):
    [r] = parse_ec_report(ec_csv([ec_row("A1", "n", 基隆長庚=cell)]), "r.csv")
    assert r.qty_by_warehouse["基隆長庚"] == expected


def test_xlsx_whole_valued_floats_are_accepted():
    [r] = parse_ec_report(
        xlsx_bytes([EC_HEADER, ec_row("A1", "n", 台北長庚=1000.0, 林口長庚=1e3)]),
        "r.xlsx",
    )
    assert r.qty_by_warehouse["台北長庚"] == r.qty_by_warehouse["林口長庚"] == 1000


def test_garbage_in_an_untracked_column_is_still_ignored_after_strict_quantities():
    [r] = parse_ec_report(
        ec_csv(
            [
                ec_row(
                    "A1", "n", 合計="1.9", 冠亞倉="1e3", 不合格品倉="0x10", seq="1_000"
                )
            ]
        ),
        "r.csv",
    )
    assert r.item_code == "A1"


def test_header_without_name_column_is_rejected_for_csv_and_xlsx():
    with pytest.raises(ReportFormatError, match="品項名稱"):
        parse_ec_report("品項編碼,規格,林口長庚\nA1,6.0,5\n".encode(), "r.csv")
    with pytest.raises(ReportFormatError, match="品項名稱"):
        parse_ec_report(
            xlsx_bytes([["報表"], ["品項編碼", "規格"], ["A1", "6.0"]]), "r.xlsx"
        )


def test_http_header_without_name_column_is_400_and_leaves_existing_names_alone(
    logged_in_client,
):
    upload(logged_in_client, REAL_FIXTURE.read_bytes())
    r = upload(logged_in_client, "品項編碼,規格\nA1001,9.9\nZ9,x\n".encode())
    assert r.status_code == 400 and "品項名稱" in r.text and "<nav>" in r.text
    page = logged_in_client.get("/items").text
    assert "脊椎椎弓根螺釘" in page and "6.0x50mm" in page and "Z9" not in page


def test_missing_spec_column_keeps_existing_spec_and_still_updates_name(repos):
    import_items(
        repos,
        parse_ec_report(
            ec_csv(
                [ec_row("A1", "舊名", "6.0x50", 1), ec_row("A2", "二號", "L 12", 2)]
            ),
            "r.csv",
        ),
    )
    rows = parse_ec_report(
        "品項編碼,品項名稱,林口長庚\nA1,新名,5\nA3,全新品,2\n".encode(), "r.csv"
    )
    assert import_items(repos, rows) == (1, 1)
    [a1] = search_items(repos, "A1")
    assert (a1.name, a1.spec) == ("新名", "6.0x50")
    [a2] = search_items(repos, "A2")
    assert (a2.name, a2.spec) == ("二號", "L 12")  # not in the file: untouched
    [a3] = search_items(repos, "A3")
    assert (a3.name, a3.spec) == (
        "全新品",
        "",
    )  # new item without a spec column gets ''


def test_missing_spec_column_in_xlsx_keeps_spec_too(repos):
    import_items(repos, [EcRow("A1", "舊名", "6.0x50", {})])
    rows = parse_ec_report(
        xlsx_bytes([["EC"], ["品項編碼", "品項名稱"], ["A1", "新名"]]), "r.xlsx"
    )
    assert import_items(repos, rows) == (0, 1)
    assert (search_items(repos, "A1")[0].name, search_items(repos, "A1")[0].spec) == (
        "新名",
        "6.0x50",
    )


def test_present_but_blank_spec_column_still_blanks_the_spec(repos):
    import_items(repos, [EcRow("A1", "n", "6.0x50", {})])
    import_items(
        repos, parse_ec_report("品項編碼,品項名稱,規格\nA1,n,\n".encode(), "r.csv")
    )
    assert search_items(repos, "A1")[0].spec == ""


def test_http_missing_spec_column_keeps_specs(logged_in_client):
    upload(logged_in_client, REAL_FIXTURE.read_bytes())
    r = upload(logged_in_client, "品項編碼,品項名稱\nA1001,改名螺釘\n".encode())
    assert r.status_code == 200 and "新增 0、更新 1" in r.text
    page = logged_in_client.get("/items").text
    assert "改名螺釘" in page and "6.0x50mm" in page


def _with_dimension(xlsx: bytes, ref: str | None) -> bytes:
    import re

    def edit(body):
        body = re.sub(rb'<dimension ref="[^"]*"\s*/>', b"", body)
        return (
            body
            if ref is None
            else body.replace(
                b"<sheetViews>", f'<dimension ref="{ref}"/><sheetViews>'.encode(), 1
            )
        )

    return _rewrite_zip(xlsx, edit)


@pytest.mark.parametrize(
    "ref", ["A1", "A1:A1", "A1:B2", None, "A1:XFD1048576", "A1:ZZ99999"]
)
def test_xlsx_is_read_completely_whatever_the_dimension_tag_says(ref):
    good = xlsx_bytes(
        [
            ["EC 報表"],
            EC_HEADER,
            ec_row("A1", "n", "s", 1, 林口長庚="1,200"),
            ec_row("A2", "n2", "s2", 2),
            ec_row("A3", "n3", "", 3),
        ]
    )
    start = time.monotonic()
    rows = parse_ec_report(_with_dimension(good, ref), "r.xlsx")
    assert [r.item_code for r in rows] == ["A1", "A2", "A3"] and rows[
        0
    ].qty_by_warehouse["林口長庚"] == 1200
    assert time.monotonic() - start < 10


def test_xlsx_wider_than_the_cap_is_still_refused_when_dimension_lies_small():
    header = ["品項編碼", "品項名稱"] + [f"c{i}" for i in range(MAX_COLUMNS)]
    wide = _with_dimension(xlsx_bytes([header, ["A1", "n"]]), "A1:B2")
    with pytest.raises(ReportFormatError, match="200"):
        parse_ec_report(wide, "r.xlsx")


def test_xlsx_with_exactly_200_columns_and_a_lying_dimension_is_read():
    header = ["品項編碼", "品項名稱"] + [f"c{i}" for i in range(MAX_COLUMNS - 2)]
    rows = parse_ec_report(
        _with_dimension(xlsx_bytes([header, ["A1", "n"]]), "A1"), "r.xlsx"
    )
    assert rows[0].item_code == "A1"
