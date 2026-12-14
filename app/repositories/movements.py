from dataclasses import dataclass
from datetime import date

from sqlalchemy import and_, case, func, select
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
