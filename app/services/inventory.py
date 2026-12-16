"""The movement ledger: write movements, derive what any location currently holds."""

import unicodedata
from dataclasses import dataclass
from datetime import date

from app.models import Document, Movement, User, Warehouse
from app.repositories import ANY_TRAY, AnyTray, LotBalance, Repositories, TrayLocation
from app.services.errors import AlreadyReversed, InvalidInput, NotFound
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


# ----------------------------------------------------------------------------- lot trace and reversal

MAX_LOT_LENGTH = 50
KIND_ORDER = ("company", "hospital", "consumed", "supplier", "opening")  # real stock first, bookkeeping places last


def clean_lot(text: str | None) -> str:
    """A 批號 typed by hand: trimmed, zero-width characters removed, bounded, no control characters.

    Case and every other character are kept exactly as typed, so it matches the stored lot text exactly.
    """
    lot = (text or "").translate(_INVISIBLE).strip()
    if not lot:
        raise InvalidInput("請輸入批號")
    if has_control_chars(lot) or any(c in lot for c in _LINE_SEPARATORS):
        raise InvalidInput("批號不可包含控制字元")
    if len(lot) > MAX_LOT_LENGTH:
        raise InvalidInput(f"批號不可超過 {MAX_LOT_LENGTH} 字")
    return lot


@dataclass
class LotLocation:
    """Where a lot is now: net pieces of one item in one warehouse (and tray), not zero."""

    item_code: str
    item_name: str
    warehouse: str
    kind: str  # the warehouse's kind: company, hospital, consumed, supplier, opening
    tray_no: str | None
    qty: int


@dataclass
class LotTrace:
    movements: list[Movement]  # oldest first, reversals included
    current: list[LotLocation]
    reversed_by: dict[int, int]  # movement id -> id of the movement that reverses it
    kinds: dict[str, str]  # warehouse code -> kind, for the places the trace mentions


def lot_history(repos: Repositories, lot: str) -> list[Movement]:
    """Every movement of a lot, in every warehouse, tray and document, oldest first (read only)."""
    return repos.movements.by_lot(clean_lot(lot))


def trace_lot(repos: Repositories, lot: str) -> LotTrace:
    """A lot's whole flow and where it is now. Read only: nothing is written."""
    movements = lot_history(repos, lot)
    balances: dict[tuple[str, str, str | None], int] = {}
    for m in movements:
        out_key, in_key = (m.item_code, m.from_wh, m.from_tray), (m.item_code, m.to_wh, m.to_tray)
        balances[out_key] = balances.get(out_key, 0) - m.qty
        balances[in_key] = balances.get(in_key, 0) + m.qty
    kinds = {w.code: w.kind for w in repos.warehouses.list()}
    names: dict[str, str] = {}
    current = []
    for (item_code, warehouse, tray_no), qty in balances.items():
        if qty == 0:
            continue
        if item_code not in names:
            item = repos.items.get(item_code)
            names[item_code] = item.name if item else ""
        current.append(LotLocation(item_code, names[item_code], warehouse, kinds.get(warehouse, ""), tray_no, qty))
    current.sort(
        key=lambda c: (
            KIND_ORDER.index(c.kind) if c.kind in KIND_ORDER else len(KIND_ORDER),
            c.item_code,
            c.warehouse,
            c.tray_no or "",
        )
    )
    return LotTrace(movements, current, repos.movements.reversals_of([m.id for m in movements]), kinds)


def get_movement(repos: Repositories, movement_id: int) -> Movement:
    movement = repos.movements.get(movement_id) if isinstance(movement_id, int) and movement_id >= 1 else None
    if movement is None:
        raise NotFound("找不到這筆異動紀錄")
    return movement


def reverse(repos: Repositories, movement: Movement | int, user: User) -> Movement:
    """Correct a wrong movement by appending its opposite; the original is never touched.

    The new movement runs the other way, carries the same item, lot, dates, quantity and document,
    and points at the original. A movement can be reversed once; a reversal may itself be reversed once.
    """
    movement_id = movement if isinstance(movement, int) and not isinstance(movement, bool) else getattr(movement, "id", None)
    original = get_movement(repos, movement_id)
    # Queue behind every other writer of these warehouses (loans, returns, other reversals) so that two
    # simultaneous reversals of one movement meet one after the other; the unique index is the backstop.
    repos.warehouses.lock([original.from_wh, original.to_wh])
    if repos.movements.reversals_of([original.id]):
        repos.rollback()
        raise AlreadyReversed("這筆異動已經沖銷過，不能再沖銷")
    reversal = repos.movements.add_reversal(
        Movement(
            document_id=original.document_id,
            item_code=original.item_code,
            lot=original.lot,
            mfg_date=original.mfg_date,
            exp_date=original.exp_date,
            qty=original.qty,
            from_wh=original.to_wh,
            from_tray=original.to_tray,
            to_wh=original.from_wh,
            to_tray=original.from_tray,
            reverses_id=original.id,
            created_by=user.id,
        )
    )
    if reversal is None:
        repos.rollback()
        raise AlreadyReversed("這筆異動已經沖銷過，不能再沖銷")
    repos.commit()
    return reversal
