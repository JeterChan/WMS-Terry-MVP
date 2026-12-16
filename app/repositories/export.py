from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from app.models import (
    ActivityLog,
    Document,
    DocumentLine,
    Feedback,
    GtinBinding,
    Item,
    Movement,
    Photo,
    User,
)

# Export sheet name -> (model, columns that hold a user id). Every such column is followed by the
# account name, so an analyst can tell whose actions they are looking at. The users table itself
# (password hashes, session versions) is never exported.
SHEETS: dict[str, tuple[type, tuple[str, ...]]] = {
    "movements": (Movement, ("created_by",)),
    "documents": (Document, ("created_by",)),
    "document_lines": (DocumentLine, ()),
    "items": (Item, ()),
    "gtin_bindings": (GtinBinding, ("bound_by",)),
    "photos": (Photo, ("uploaded_by",)),
    "activity_log": (ActivityLog, ("user_id",)),
    "feedback": (Feedback, ("user_id",)),
}


class ExportRepo:
    """Read-only dump of the evidence tables for the researcher's xlsx export."""

    def __init__(self, session: Session):
        self.session = session

    @staticmethod
    def sheets() -> list[str]:
        return list(SHEETS)

    def rows(self, table: str) -> tuple[list[str], list[tuple]]:
        """(column names, data rows) of one export sheet, oldest first."""
        model, user_cols = SHEETS[table]
        columns, names, joins = [], [], []
        for column in model.__table__.columns:
            columns.append(getattr(model, column.key))
            names.append(column.key)
            if column.key in user_cols:
                account = aliased(User)
                joins.append((account, getattr(model, column.key)))
                columns.append(account.username)
                names.append(f"{column.key}_username")
        stmt = select(*columns)
        for account, fk in joins:
            stmt = stmt.outerjoin(account, account.id == fk)
        pk = list(model.__table__.primary_key.columns)
        stmt = stmt.order_by(*(getattr(model, c.key) for c in pk))
        return names, [tuple(r) for r in self.session.execute(stmt)]
