import csv
import io
import re
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import islice

from openpyxl import load_workbook

from app.gs1 import GS1Data, parse_gs1
from app.models import Item, User
from app.textutil import has_control_chars, strip_control_chars
from app.repositories import Repositories
from app.services.errors import GtinConflict, NotFound, ReportFormatError

TRACKED_WAREHOUSES = ("冠亞暫存倉", "天誠寄存倉", "林口長庚", "台北長庚", "基隆長庚")

CODE_HEADER = "品項編碼"
NAME_HEADER = "品項名稱"
SPEC_HEADER = "規格"

# Limits against hostile uploads; a real EC report has ~33 columns and a few thousand rows.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
RATIO_CHECK_MIN_BYTES = 10 * 1024 * 1024
MAX_DATA_ROWS = 20_000
MAX_COLUMNS = 200
MAX_HEADER_SEARCH_ROWS = 100


@dataclass
class EcRow:
    item_code: str
    name: str
    spec: str | None  # None: the report has no 規格 column, keep the stored spec
    qty_by_warehouse: dict[str, int]


_QTY = re.compile(r"-?[0-9]{1,12}(\.0+)?")


def _to_qty(cell: str) -> int:
    """A whole number, thousands separators allowed, blank is 0; anything else is refused."""
    text = cell.replace(",", "").strip()
    if not text:
        return 0
    if not _QTY.fullmatch(text):
        raise ReportFormatError(f"數量欄位不是數字：{cell}")
    return int(float(text))


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _checked_rows(rows: Iterable[Sequence[object]]) -> Iterator[list[str]]:
    """Yield text rows lazily, refusing sheets that are wider than any real report."""
    for row in rows:
        cells = list(islice(row, MAX_COLUMNS + 1))  # never look past one cell over the cap
        while cells and cells[-1] in (None, ""):  # sparse sheets are padded with empties
            cells.pop()
        if len(cells) > MAX_COLUMNS:
            raise ReportFormatError(f"欄數超過 {MAX_COLUMNS} 欄，檔案不像 EC 報表")
        yield [_cell_text(v) for v in cells]


def _rows_to_ec(rows: Iterable[list[str]], require_warehouses: bool = False) -> list[EcRow]:
    iterator = iter(rows)
    header = None
    for scanned, row in enumerate(iterator):
        if CODE_HEADER in row:
            header = row
            break
        if scanned >= MAX_HEADER_SEARCH_ROWS:
            break
    if header is None:
        raise ReportFormatError(f"找不到含「{CODE_HEADER}」的表頭列")
    col = {name: i for i, name in enumerate(header)}
    if NAME_HEADER not in col:
        raise ReportFormatError(f"表頭缺少「{NAME_HEADER}」欄")
    if require_warehouses:
        missing = [w for w in TRACKED_WAREHOUSES if w not in col]
        if missing:
            raise ReportFormatError(f"表頭缺少倉庫欄：{'、'.join(missing)}")

    def cell(row: list[str], name: str) -> str:
        i = col.get(name)
        return row[i] if i is not None and i < len(row) else ""

    result = []
    for count, row in enumerate(iterator, start=1):
        if count > MAX_DATA_ROWS:
            raise ReportFormatError(f"資料列超過 {MAX_DATA_ROWS:,} 列，檔案不像 EC 報表")
        code = cell(row, CODE_HEADER).strip()
        if not code:
            continue
        result.append(
            EcRow(
                item_code=code,
                name=cell(row, NAME_HEADER).strip(),
                spec=cell(row, SPEC_HEADER).strip() if SPEC_HEADER in col else None,
                qty_by_warehouse={w: _to_qty(cell(row, w)) for w in TRACKED_WAREHOUSES},
            )
        )
    return result


def _check_zip_is_not_a_bomb(data: bytes) -> None:
    try:
        members = zipfile.ZipFile(io.BytesIO(data)).infolist()
    except zipfile.BadZipFile:
        raise ReportFormatError("無法讀取 xlsx 檔案") from None
    if sum(m.file_size for m in members) > MAX_UNCOMPRESSED_BYTES:
        raise ReportFormatError("xlsx 解壓縮後過大，已拒絕")
    for m in members:
        if m.file_size > RATIO_CHECK_MIN_BYTES and m.file_size > MAX_COMPRESSION_RATIO * max(
            m.compress_size, 1
        ):
            raise ReportFormatError("xlsx 壓縮比異常，已拒絕")


def _read_xlsx(data: bytes, require_warehouses: bool) -> list[EcRow]:
    _check_zip_is_not_a_bomb(data)
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise ReportFormatError("無法讀取 xlsx 檔案") from None
    try:
        sheet = workbook.active
        sheet.reset_dimensions()  # do not trust the <dimension> tag, in either direction
        rows = sheet.iter_rows(max_col=MAX_COLUMNS + 1, values_only=True)
        return _rows_to_ec(_checked_rows(rows), require_warehouses)
    except ReportFormatError:
        raise
    except Exception:  # malformed or hostile XML (defusedxml refuses entity tricks)
        raise ReportFormatError("無法讀取 xlsx 檔案") from None
    finally:
        workbook.close()


def _read_csv(data: bytes, require_warehouses: bool) -> list[EcRow]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp950")
        except UnicodeDecodeError:
            raise ReportFormatError("CSV 編碼無法辨識（需為 UTF-8 或 cp950）") from None
    try:
        return _rows_to_ec(_checked_rows(csv.reader(io.StringIO(text))), require_warehouses)
    except csv.Error:
        raise ReportFormatError("無法讀取 CSV 檔案") from None


def parse_ec_report(data: bytes, filename: str, require_warehouses: bool = False) -> list[EcRow]:
    """Read an EC report. With require_warehouses, a header without all 5 tracked warehouses is refused
    (a missing column would otherwise read as 0 and make reconciliation invent differences)."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ReportFormatError("檔案超過 10 MB 上限")
    name = filename.lower()
    if name.endswith(".xlsx"):
        return _read_xlsx(data, require_warehouses)
    if name.endswith(".csv"):
        return _read_csv(data, require_warehouses)
    raise ReportFormatError("只支援 xlsx 或 CSV 檔案")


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
    return repos.items.search(strip_control_chars(q).strip(), limit=limit)


@dataclass
class ScanResult:
    data: GS1Data
    item: Item | None  # None: this GTIN is not bound to a master item yet


def resolve_scan(repos: Repositories, raw: str) -> ScanResult:
    """Parse scanner text (raises GS1Error) and look up the item its GTIN is bound to."""
    data = parse_gs1(raw)
    binding = repos.gtins.get(data.gtin)
    return ScanResult(data, repos.items.get(binding.item_code) if binding else None)


def bind_gtin(repos: Repositories, gtin: str, item_code: str, user: User) -> None:
    """Bind a GTIN to a master item. One-to-one: a conflict on either side is refused."""
    if has_control_chars(item_code):
        raise NotFound("找不到品項")
    item = repos.items.get(item_code)
    if item is None or not item.registered:
        raise NotFound(f"找不到品項 {item_code}")
    user_id = user.id
    if _binding_exists_or_conflicts(repos, gtin, item_code):
        return
    if repos.gtins.add(gtin, item_code, user_id) is None:
        # Another request bound one side between our check and our insert: look again.
        if _binding_exists_or_conflicts(repos, gtin, item_code):
            return
        raise GtinConflict(f"GTIN {gtin} 或品項 {item_code} 剛被綁定")
    repos.commit()


def _binding_exists_or_conflicts(repos: Repositories, gtin: str, item_code: str) -> bool:
    """True when this exact pair is already bound; raises GtinConflict when either side is taken."""
    existing = repos.gtins.get(gtin)
    if existing is not None:
        if existing.item_code == item_code:
            return True
        raise GtinConflict(f"GTIN {gtin} 已綁定品項 {existing.item_code}")
    other = repos.gtins.for_item(item_code)
    if other is not None:
        raise GtinConflict(f"品項 {item_code} 已綁定 GTIN {other.gtin}")
    return False
