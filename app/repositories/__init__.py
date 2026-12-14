from sqlalchemy.orm import Session

from app.repositories.gtins import GtinRepo
from app.repositories.items import ItemRepo
from app.repositories.users import UserRepo
from app.repositories.warehouses import WarehouseRepo


class Repositories:
    """Composite handed to the business-operation layer.

    Only this package touches SQLAlchemy queries; services and pages go
    through these repositories.
    """

    def __init__(self, session: Session):
        self.session = session
        self.users = UserRepo(session)
        self.items = ItemRepo(session)
        self.gtins = GtinRepo(session)
        self.warehouses = WarehouseRepo(session)

    def commit(self) -> None:
        self.session.commit()
