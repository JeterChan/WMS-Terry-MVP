from sqlalchemy.orm import Session

from app.repositories.warehouses import WarehouseRepo

# (code, kind, paired_with)
WAREHOUSES = [
    ("冠亞倉", "supplier", "冠亞暫存倉"),
    ("天誠倉", "supplier", "天誠寄存倉"),
    ("冠亞暫存倉", "company", None),
    ("天誠寄存倉", "company", None),
    ("林口長庚", "hospital", None),
    ("台北長庚", "hospital", None),
    ("基隆長庚", "hospital", None),
    ("已使用", "consumed", None),
    ("期初", "opening", None),
]
CONSUMED = "已使用"
OPENING = "期初"


def seed_warehouses(session: Session) -> None:
    repo = WarehouseRepo(session)
    for code, kind, paired_with in WAREHOUSES:
        repo.ensure(code, kind, paired_with)
    session.commit()
