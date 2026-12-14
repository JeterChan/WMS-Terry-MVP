from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import GtinBinding


class GtinRepo:
    def __init__(self, session: Session):
        self.session = session

    def get(self, gtin: str) -> GtinBinding | None:
        return self.session.get(GtinBinding, gtin)

    def for_item(self, item_code: str) -> GtinBinding | None:
        return self.session.scalar(select(GtinBinding).where(GtinBinding.item_code == item_code))

    def add(self, gtin: str, item_code: str, user_id: int) -> GtinBinding:
        binding = GtinBinding(gtin=gtin, item_code=item_code, bound_by=user_id)
        self.session.add(binding)
        self.session.flush()
        return binding
