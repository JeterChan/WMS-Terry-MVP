from dataclasses import dataclass
from datetime import date

from sqlalchemy import and_, case, func, select, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Item, Movement


class AnyTray:
    """Sentinel: do not filter by tray (the whole warehouse)."""

    def __repr__(self) -> str:
        return "ANY_TRAY"


ANY_TRAY = AnyTray()


@dataclass
class LotBalance:
    item_code: str
    lot: str | None
    mfg_date: date | None
    exp_date: date | None
    qty: int
    item_name: str = ""


@dataclass
class TrayLocation:
    """A 出貨盤 and where it currently is: net pieces and number of item+lot rows it holds there."""

    warehouse: str
    tray_no: str
    qty: int
    lots: int


@dataclass
class WarehouseItemTotal:
    """Net pieces of one item in one warehouse, over every lot and every tray."""

    warehouse: str
    item_code: str
    item_name: str
    qty: int


class MovementRepo:
    """Movements are append-only (ADR 0001): this repository can add and query, never change."""

    def __init__(self, session: Session):
        self.session = session

    def add_many(self, rows: list[Movement]) -> list[Movement]:
        self.session.add_all(rows)
        self.session.flush()
        return rows

    def get(self, movement_id: int) -> Movement | None:
        return self.session.get(Movement, movement_id)

    def by_lot(self, lot: str) -> list[Movement]:
        """Every movement of this exact lot text, in every warehouse, tray and document, oldest first."""
        return list(
            self.session.scalars(select(Movement).where(Movement.lot == lot).order_by(Movement.created_at, Movement.id))
        )

    def reversals_of(self, movement_ids: list[int]) -> dict[int, int]:
        """Which of these movements were reversed: original id -> id of the movement that reverses it."""
        if not movement_ids:
            return {}
        stmt = select(Movement.reverses_id, Movement.id).where(Movement.reverses_id.in_(movement_ids))
        return {original: reversal for original, reversal in self.session.execute(stmt)}

    def add_reversal(self, row: Movement) -> Movement | None:
        """Append a movement that reverses `row.reverses_id`; None when that one was reversed already.

        The unique index on `reverses_id` decides a race between two reversals of the same movement:
        the loser's insert is undone (inside a savepoint, so nothing else is lost) and reports None.
        """
        try:
            with self.session.begin_nested():
                self.session.add(row)
        except IntegrityError:
            return None
        return row

    def by_document(self, document_id: int) -> list[Movement]:
        """The movements a document wrote, in the order they were written."""
        return list(self.session.scalars(select(Movement).where(Movement.document_id == document_id).order_by(Movement.id)))

    def sums(self, *, warehouse: str, tray: str | None | AnyTray = ANY_TRAY) -> list[LotBalance]:
        """Current content of a location: inflow minus outflow per item, lot and dates.

        tray=ANY_TRAY covers the whole warehouse; tray=None only loose stock outside any tray.
        Groups that net to zero are left out; negative sums are reported as they are.
        """

        def at_location(wh_col, tray_col):
            cond = wh_col == warehouse
            if tray is ANY_TRAY:
                return cond
            return and_(cond, tray_col.is_(None) if tray is None else tray_col == tray)

        inflow = func.sum(case((at_location(Movement.to_wh, Movement.to_tray), Movement.qty), else_=0))
        outflow = func.sum(case((at_location(Movement.from_wh, Movement.from_tray), Movement.qty), else_=0))
        total = inflow - outflow
        stmt = (
            select(
                Movement.item_code,
                Movement.lot,
                Movement.mfg_date,
                Movement.exp_date,
                total.label("qty"),
                Item.name,
            )
            .join(Item, Item.code == Movement.item_code)
            .where((Movement.to_wh == warehouse) | (Movement.from_wh == warehouse))
            .group_by(Movement.item_code, Movement.lot, Movement.mfg_date, Movement.exp_date, Item.name)
            .having(total != 0)
            .order_by(Movement.item_code, Movement.lot, Movement.mfg_date, Movement.exp_date)
        )
        return [
            LotBalance(code, lot, mfg, exp, int(qty), name)
            for code, lot, mfg, exp, qty, name in self.session.execute(stmt)
        ]

    def trays(self, tray_no: str | None = None) -> list[TrayLocation]:
        """Every (warehouse, tray) that currently holds something, optionally for one tray number.

        Loose stock (tray=None) is not a tray. Per-lot balances that net to zero are left out.
        """
        inflow = select(
            Movement.to_wh.label("wh"),
            Movement.to_tray.label("tray"),
            Movement.item_code,
            Movement.lot,
            Movement.mfg_date,
            Movement.exp_date,
            Movement.qty.label("qty"),
        ).where(Movement.to_tray.is_not(None))
        outflow = select(
            Movement.from_wh,
            Movement.from_tray,
            Movement.item_code,
            Movement.lot,
            Movement.mfg_date,
            Movement.exp_date,
            -Movement.qty,
        ).where(Movement.from_tray.is_not(None))
        if tray_no is not None:
            inflow = inflow.where(Movement.to_tray == tray_no)
            outflow = outflow.where(Movement.from_tray == tray_no)
        flows = union_all(inflow, outflow).subquery()
        per_lot = (
            select(
                flows.c.wh,
                flows.c.tray,
                func.sum(flows.c.qty).label("qty"),
            )
            .group_by(flows.c.wh, flows.c.tray, flows.c.item_code, flows.c.lot, flows.c.mfg_date, flows.c.exp_date)
            .having(func.sum(flows.c.qty) != 0)
            .subquery()
        )
        stmt = (
            select(per_lot.c.wh, per_lot.c.tray, func.sum(per_lot.c.qty), func.count())
            .group_by(per_lot.c.wh, per_lot.c.tray)
            .order_by(per_lot.c.wh, per_lot.c.tray)
        )
        return [TrayLocation(wh, tray, int(qty), int(lots)) for wh, tray, qty, lots in self.session.execute(stmt)]

    def warehouse_item_totals(self, warehouses: list[str]) -> list[WarehouseItemTotal]:
        """Per warehouse and item: inflow minus outflow over all lots and trays, nonzero sums only.

        Moves inside one warehouse (tray tags, loose to tray) cancel out. Negative sums are reported.
        """
        inflow = select(Movement.to_wh.label("wh"), Movement.item_code, Movement.qty.label("qty")).where(
            Movement.to_wh.in_(warehouses)
        )
        outflow = select(Movement.from_wh, Movement.item_code, -Movement.qty).where(Movement.from_wh.in_(warehouses))
        flows = union_all(inflow, outflow).subquery()
        total = func.sum(flows.c.qty)
        stmt = (
            select(flows.c.wh, flows.c.item_code, Item.name, total)
            .join(Item, Item.code == flows.c.item_code)
            .group_by(flows.c.wh, flows.c.item_code, Item.name)
            .having(total != 0)
            .order_by(flows.c.item_code, flows.c.wh)
        )
        return [WarehouseItemTotal(wh, code, name, int(qty)) for wh, code, name, qty in self.session.execute(stmt)]
