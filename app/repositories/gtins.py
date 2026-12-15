from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import GtinBinding


class GtinRepo:
    def __init__(self, session: Session):
        self.session = session

    def get(self, gtin: str) -> GtinBinding | None:
        return self.session.get(GtinBinding, gtin)

    def for_item(self, item_code: str) -> GtinBinding | None:
        return self.session.scalar(select(GtinBinding).where(GtinBinding.item_code == item_code))

    def add(self, gtin: str, item_code: str, user_id: int) -> GtinBinding | None:
        """Insert the binding; None when a concurrent request took the GTIN or the item first.

        On that conflict the session is rolled back, so call this on a session with no other
        pending changes (bind_gtin does).
        """
        binding = GtinBinding(gtin=gtin, item_code=item_code, bound_by=user_id)
        self.session.add(binding)
        try:
            self.session.flush()
        except IntegrityError:
            self.session.rollback()
            return None
        return binding
