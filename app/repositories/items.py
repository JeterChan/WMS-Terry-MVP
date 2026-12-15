from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Item


def _like_pattern(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class ItemRepo:
    def __init__(self, session: Session):
        self.session = session

    def get(self, code: str) -> Item | None:
        return self.session.get(Item, code)

    def search(self, q: str, limit: int = 20) -> list[Item]:
        """Items whose code or name contains q (case-insensitive); empty q lists all."""
        stmt = select(Item).order_by(Item.code).limit(limit)
        if q:
            pattern = _like_pattern(q)
            stmt = stmt.where(
                or_(Item.code.ilike(pattern, escape="\\"), Item.name.ilike(pattern, escape="\\"))
            )
        return list(self.session.scalars(stmt))

    def upsert(self, code: str, name: str, spec: str | None) -> bool:
        """Create or update the item; True when it was created. spec=None keeps a stored spec."""
        item = self.get(code)
        if item is None:
            self.session.add(Item(code=code, name=name, spec=spec or "", registered=True))
            self.session.flush()
            return True
        item.name = name
        if spec is not None:
            item.spec = spec
        self.session.flush()
        return False
