import csv
import io
from dataclasses import dataclass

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
    return int(text) if text else 0


def _rows_to_ec(table: list[list[str]]) -> list[EcRow]:
    header_at = next(i for i, row in enumerate(table) if CODE_HEADER in row)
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


def parse_ec_report(data: bytes, filename: str) -> list[EcRow]:
    text = data.decode("utf-8-sig")
    return _rows_to_ec(list(csv.reader(io.StringIO(text))))
