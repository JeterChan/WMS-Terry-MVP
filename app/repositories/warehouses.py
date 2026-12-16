from __future__ import annotations

from sqlalchemy import select, update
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

    def lock(self, codes: list[str]) -> None:
        """Hold these warehouse rows until the transaction ends, so competing callers queue up.

        A no-op UPDATE in a fixed (sorted) order: it takes the row lock on PostgreSQL and the
        write lock on SQLite, and reads made afterwards see what the earlier holder committed.
        """
        for code in sorted(codes):
            self.session.execute(
                update(Warehouse)
                .where(Warehouse.code == code)
                .values(kind=Warehouse.kind)
                .execution_options(synchronize_session=False)
            )

    def ensure(self, code: str, kind: str, paired_with: str | None) -> None:
        """Add the warehouse unless it already exists."""
        if self.get(code) is None:
            self.session.add(Warehouse(code=code, kind=kind, paired_with=paired_with))
            self.session.flush()
