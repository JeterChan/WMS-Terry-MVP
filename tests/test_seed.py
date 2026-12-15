from app.seed import WAREHOUSES, seed_warehouses


def test_seeding_twice_does_not_duplicate_warehouses(session, repos):
    seed_warehouses(session)
    seed_warehouses(session)
    assert {w.code for w in repos.warehouses.list()} == {code for code, _, _ in WAREHOUSES}
    assert len(repos.warehouses.list()) == 9


def test_warehouses_can_be_filtered_by_kind(repos):
    assert {w.code for w in repos.warehouses.list("hospital")} == {"林口長庚", "台北長庚", "基隆長庚"}
