from alembic import command
from alembic.config import Config

from app.db import make_engine
from app.seed import WAREHOUSES


def test_alembic_upgrade_on_empty_sqlite_seeds_warehouses(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    with make_engine(url).connect() as c:
        rows = c.exec_driver_sql("select code, kind, paired_with from warehouses").fetchall()
    assert {r[0] for r in rows} == {
        "冠亞倉", "天誠倉", "冠亞暫存倉", "天誠寄存倉",
        "林口長庚", "台北長庚", "基隆長庚", "已使用", "期初",
    }
    assert {tuple(r) for r in rows} == set(WAREHOUSES)
    by_code = {r[0]: r for r in rows}
    assert by_code["冠亞倉"][2] == "冠亞暫存倉"
    assert by_code["天誠倉"][2] == "天誠寄存倉"
