import pytest

from app.gs1 import GS1Error
from app.services.catalog import EcRow, bind_gtin, import_items, resolve_scan
from app.services.errors import GtinConflict, NotFound

GTIN = "04719886972191"
LABEL = f"(01){GTIN}(11)260204(10)25M145"


@pytest.fixture
def master(repos):
    import_items(repos, [EcRow("A1", "螺釘", "6.0", {}), EcRow("A2", "骨板", "", {})])


def test_unbound_gtin_resolves_to_no_item(repos, master):
    result = resolve_scan(repos, LABEL)
    assert result.item is None
    assert result.data.gtin == GTIN and result.data.lot == "25M145"


def test_bound_gtin_resolves_to_its_item(repos, master, user):
    bind_gtin(repos, GTIN, "A1", user)
    assert resolve_scan(repos, LABEL).item.code == "A1"


def test_unreadable_scan_raises_gs1_error(repos, master):
    with pytest.raises(GS1Error):
        resolve_scan(repos, "hello")


def test_bind_is_one_to_one(repos, master, user):
    bind_gtin(repos, GTIN, "A1", user)
    with pytest.raises(GtinConflict):
        bind_gtin(repos, GTIN, "A2", user)  # GTIN already bound to another item
    with pytest.raises(GtinConflict):
        bind_gtin(repos, "00000000000017", "A1", user)  # item already has another GTIN
    assert resolve_scan(repos, LABEL).item.code == "A1"  # the first binding is untouched


def test_rebinding_the_same_pair_is_harmless(repos, master, user):
    bind_gtin(repos, GTIN, "A1", user)
    bind_gtin(repos, GTIN, "A1", user)
    assert resolve_scan(repos, LABEL).item.code == "A1"


def test_bind_needs_a_real_master_item(repos, user):
    with pytest.raises(NotFound):
        bind_gtin(repos, GTIN, "NOPE", user)


def test_unregistered_placeholder_items_cannot_be_bound(repos, master, user):
    repos.items.get_or_create_unregistered("00000000000017")
    with pytest.raises(NotFound):
        bind_gtin(repos, GTIN, "UNREG-00000000000017", user)
