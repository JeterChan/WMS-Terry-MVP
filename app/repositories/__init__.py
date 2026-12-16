from sqlalchemy.orm import Session

from app.repositories.activity import ActivityRepo
from app.repositories.documents import DocumentRepo
from app.repositories.export import ExportRepo
from app.repositories.gtins import GtinRepo
from app.repositories.items import ItemRepo
from app.repositories.photos import PhotoRepo
from app.repositories.movements import ANY_TRAY, AnyTray, LotBalance, MovementRepo, TrayLocation, WarehouseItemTotal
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
        self.documents = DocumentRepo(session)
        self.movements = MovementRepo(session)
        self.photos = PhotoRepo(session)
        self.activity = ActivityRepo(session)
        self.export = ExportRepo(session)

    def commit(self) -> None:
        self.session.commit()

    def rollback(self) -> None:
        self.session.rollback()


__all__ = ["ANY_TRAY", "AnyTray", "LotBalance", "Repositories", "TrayLocation", "WarehouseItemTotal"]
