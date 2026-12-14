import csv
import io
from dataclasses import dataclass

from openpyxl import load_workbook

from app.models import Item
from app.repositories import Repositories
from app.services.errors import ReportFormatError

TRACKED_WAREHOUSES = ("冠亞暫存倉", "天誠寄存倉", "林口長庚", "台北長庚", "基隆長庚")

CODE_HEADER = "品項編碼"


@dataclass
class EcRow:
    item_code: str
    name: str
    spec: str
    qty_by_warehouse: dict[str, int]


def _to_qty(cell: str) -> int:
    text = cell.replace(",", "").strip()
    if not text:
        return 0
    try:
        return int(float(text))
    except ValueError:
        raise ReportFormatError(f"數量欄位不是數字：{cell}") from None


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _rows_to_ec(table: list[list[str]]) -> list[EcRow]:
    header_at = next((i for i, row in enumerate(table) if CODE_HEADER in row), None)
    if header_at is None:
        raise ReportFormatError(f"找不到含「{CODE_HEADER}」的表頭列")
    header = table[header_at]
    col = {name: i for i, name in enumerate(header)}

    def cell(row: list[str], name: str) -> str:
        i = col.get(name)
        return row[i] if i is not None and i < len(row) else ""

    result = []
    for row in table[header_at + 1 :]:
        code = cell(row, CODE_HEADER).strip()
        if not code:
            continue
        result.append(
            EcRow(
                item_code=code,
                name=cell(row, "品項名稱").strip(),
                spec=cell(row, "規格").strip(),
                qty_by_warehouse={w: _to_qty(cell(row, w)) for w in TRACKED_WAREHOUSES},
            )
        )
    return result


def _read_xlsx(data: bytes) -> list[list[str]]:
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise ReportFormatError("無法讀取 xlsx 檔案") from None
    try:
        sheet = workbook.active
        return [[_cell_text(v) for v in row] for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()


def parse_ec_report(data: bytes, filename: str) -> list[EcRow]:
    name = filename.lower()
    if name.endswith(".xlsx"):
        return _rows_to_ec(_read_xlsx(data))
    if not name.endswith(".csv"):
        raise ReportFormatError("只支援 xlsx 或 CSV 檔案")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp950")
        except UnicodeDecodeError:
            raise ReportFormatError("CSV 編碼無法辨識（需為 UTF-8 或 cp950）") from None
    return _rows_to_ec(list(csv.reader(io.StringIO(text))))


def import_items(repos: Repositories, rows: list[EcRow]) -> tuple[int, int]:
    """Create or update items keyed by 品項編碼; returns (created, updated)."""
    created = updated = 0
    for row in rows:
        if repos.items.upsert(row.item_code, row.name, row.spec):
            created += 1
        else:
            updated += 1
    repos.commit()
    return created, updated


def search_items(repos: Repositories, q: str, limit: int = 20) -> list[Item]:
    return repos.items.search(q.strip(), limit=limit)
