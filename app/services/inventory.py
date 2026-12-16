"""The movement ledger: write movements, derive what any location currently holds."""

import unicodedata
from dataclasses import dataclass
from datetime import date

from app.models import Document, Movement, User, Warehouse
from app.repositories import ANY_TRAY, AnyTray, LotBalance, Repositories, TrayLocation
from app.services.errors import InvalidInput, NotFound
from app.textutil import has_control_chars

Location = tuple[str, str | None]  # (warehouse code, tray number or None)

MAX_QTY = 1_000_000
MAX_TRAY_NO_LENGTH = 50


@dataclass
class MoveSpec:
    item_code: str
    lot: str | None
    mfg_date: date | None
    exp_date: date | None
    qty: int
    frm: Location
    to: Location


def post(repos: Repositories, *, document: Document, specs: list[MoveSpec], user: User) -> None:
    """Append one movement per spec. Quantities are positive; sums may still go negative."""
    for spec in specs:
        if spec.qty <= 0:
            raise ValueError("異動數量必須是正整數")
    repos.movements.add_many(
        [
            Movement(
                document_id=document.id,
                item_code=s.item_code,
                lot=s.lot,
                mfg_date=s.mfg_date,
                exp_date=s.exp_date,
                qty=s.qty,
                from_wh=s.frm[0],
                from_tray=s.frm[1],
                to_wh=s.to[0],
                to_tray=s.to[1],
                created_by=user.id,
            )
            for s in specs
        ]
    )


def content(repos: Repositories, warehouse: str, tray: str | None | AnyTray = ANY_TRAY) -> list[LotBalance]:
    """What a location holds now, per item and lot. Negative balances are reported, not blocked."""
    return repos.movements.sums(warehouse=warehouse, tray=tray)


def lot_qty(repos: Repositories, warehouse: str, item_code: str, lot: str) -> int:
    """Net pieces of one item+lot in a whole warehouse; may be zero or negative."""
    return sum(b.qty for b in content(repos, warehouse) if b.item_code == item_code and b.lot == lot)


def warehouses(repos: Repositories, kind: str) -> list[Warehouse]:
    return repos.warehouses.list(kind)


def company_warehouse_content(repos: Repositories, code: str) -> list[LotBalance]:
    """Content page data for a company warehouse (NotFound for anything else)."""
    warehouse = None if has_control_chars(code) else repos.warehouses.get(code)
    if warehouse is None or warehouse.kind != "company":
        raise NotFound(f"找不到公司倉庫 {code}")
    return content(repos, code)


def trays(repos: Repositories, tray_no: str | None = None) -> list[TrayLocation]:
    """Which 出貨盤 exist and where each one is now; with `tray_no`, only where that tray is."""
    if tray_no is not None:
        try:
            tray_no = clean_tray_no(tray_no)
        except InvalidInput:
            return []
    return repos.movements.trays(tray_no)


_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"))  # zero-width characters, removed
_LINE_SEPARATORS = ("\u2028", "\u2029")


def clean_tray_no(text: str | None) -> str:
    """A 出貨盤編號 typed by hand, in its one canonical form.

    Unicode NFKC (full-width letters become ASCII), zero-width characters removed, trimmed;
    then it must be non-empty, bounded, and free of control characters and line separators.
    """
    tray_no = unicodedata.normalize("NFKC", text or "").translate(_INVISIBLE).strip()
    if not tray_no:
        raise InvalidInput("請輸入出貨盤編號")
    if has_control_chars(tray_no) or any(c in tray_no for c in _LINE_SEPARATORS):
        raise InvalidInput("出貨盤編號不可包含控制字元")
    if len(tray_no) > MAX_TRAY_NO_LENGTH:
        raise InvalidInput(f"出貨盤編號不可超過 {MAX_TRAY_NO_LENGTH} 字")
    return tray_no


def tray_warehouse(repos: Repositories, code: str) -> Warehouse:
    """A warehouse a 出貨盤 can sit in: a company warehouse, or a hospital warehouse while on loan."""
    warehouse = None if has_control_chars(code) else repos.warehouses.get(code)
    if warehouse is None or warehouse.kind not in ("company", "hospital"):
        raise NotFound(f"找不到倉庫 {code}")
    return warehouse


def tray_content(repos: Repositories, warehouse: str, tray_no: str) -> list[LotBalance]:
    """What one 出貨盤 holds in a company or hospital warehouse, per item and lot; loose stock is not mixed in."""
    tray_warehouse(repos, warehouse)  # NotFound unless it is a company or hospital warehouse
    try:
        tray_no = clean_tray_no(tray_no)
    except InvalidInput:
        raise NotFound("找不到出貨盤") from None
    return content(repos, warehouse, tray_no)


def check_qty(qty: int) -> int:
    if not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= MAX_QTY:
        raise InvalidInput(f"數量必須是 1 到 {MAX_QTY:,} 的整數")
    return qty


def parse_qty(text: str) -> int:
    """A quantity typed into a form: ASCII digits only, then the same range check as check_qty."""
    text = text.strip()
    if not (text.isascii() and text.isdigit() and len(text) <= 9):
        raise InvalidInput(f"數量必須是 1 到 {MAX_QTY:,} 的整數")
    return check_qty(int(text))
