"""Reconciliation: compare an EC 按倉庫庫存 report with what the movement ledger says.

Read-only: nothing here writes movements, items or documents.
"""

from dataclasses import dataclass

from app.repositories import Repositories
from app.services.catalog import TRACKED_WAREHOUSES, EcRow, parse_ec_report
from app.services.errors import ReportFormatError
from app.services.inventory import LotTrace, trace_lot  # noqa: F401  (the lot trace is read here too, as the plan lists it)
from app.textutil import has_control_chars


@dataclass
class Diff:
    item_code: str
    name: str
    warehouse: str
    ec_qty: int
    poc_qty: int


def reconcile(repos: Repositories, rows: list[EcRow]) -> list[Diff]:
    """Every (item, tracked warehouse) where EC and the PoC ledger disagree.

    The PoC quantity is the item's net pieces in the warehouse over all lots and all trays.
    Items only EC knows (PoC 0) and items only the PoC knows (EC 0) are listed too.
    """
    ec: dict[tuple[str, str], int] = {}
    names: dict[str, str] = {}
    for row in rows:
        if has_control_chars(row.item_code) or has_control_chars(row.name):
            raise ReportFormatError("報表的品項編碼或名稱含有控制字元，已拒絕")
        names.setdefault(row.item_code, row.name)
        for warehouse in TRACKED_WAREHOUSES:
            key = (row.item_code, warehouse)
            ec[key] = ec.get(key, 0) + row.qty_by_warehouse.get(warehouse, 0)
    poc: dict[tuple[str, str], int] = {}
    for total in repos.movements.warehouse_item_totals(list(TRACKED_WAREHOUSES)):
        poc[(total.item_code, total.warehouse)] = total.qty
        names[total.item_code] = total.item_name  # the master name wins for items the PoC knows
    order = {w: i for i, w in enumerate(TRACKED_WAREHOUSES)}
    return [
        Diff(code, names[code], warehouse, ec.get((code, warehouse), 0), poc.get((code, warehouse), 0))
        for code, warehouse in sorted(ec.keys() | poc.keys(), key=lambda k: (k[0], order[k[1]]))
        if ec.get((code, warehouse), 0) != poc.get((code, warehouse), 0)
    ]


@dataclass
class ReconcileResult:
    compared: int  # item rows read from the report
    diffs: list[Diff]


def reconcile_report(repos: Repositories, data: bytes, filename: str) -> ReconcileResult:
    """Read an uploaded EC report (same hardened reader as the item import) and reconcile it.

    The report must name all 5 tracked warehouses and hold at least one item row; an empty
    report would read as "EC has nothing" and flag the whole ledger.
    """
    rows = parse_ec_report(data, filename, require_warehouses=True)
    if not rows:
        raise ReportFormatError("報表內沒有任何品項資料")
    return ReconcileResult(len(rows), reconcile(repos, rows))
