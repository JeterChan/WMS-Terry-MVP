from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Warehouse


class WarehouseRepo:
    def __init__(self, session: Session):
        self.session = session

    def get(self, code: str) -> Warehouse | None:
        return self.session.get(Warehouse, code)

    def list(self, kind: str | None = None) -> list[Warehouse]:
        stmt = select(Warehouse).order_by(Warehouse.code)
        if kind is not None:
            stmt = stmt.where(Warehouse.kind == kind)
        return list(self.session.scalars(stmt))

    def ensure(self, code: str, kind: str, paired_with: str | None) -> None:
        """Add the warehouse unless it already exists."""
        if self.get(code) is None:
            self.session.add(Warehouse(code=code, kind=kind, paired_with=paired_with))
            self.session.flush()
