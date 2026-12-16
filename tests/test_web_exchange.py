import pytest

from app.services import documents, inventory
from app.services.catalog import EcRow, import_items

GTIN = "04719886972191"


def label(lot, gtin=GTIN):
    return f"(01){gtin}(10){lot}"


def lots(repos, warehouse):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse)}


@pytest.fixture
def master(repos):
    import_items(repos, [EcRow("A1", "脊椎螺釘", "6.0x50", {})])


def test_exchange_pages_require_login(client):
    for r in (
        client.get("/exchange", follow_redirects=False),
        client.post("/exchange", data={"from_wh": "冠亞暫存倉"}, follow_redirects=False),
        client.get("/exchange/1", follow_redirects=False),
        client.post("/exchange/1/scan", data={"raw": label("L1")}, follow_redirects=False),
        client.post("/exchange/1/submit", follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_exchange_flow_from_form_to_the_supplier_warehouse(logged_in_client, repos, user, master):
    client = logged_in_client
    page = client.get("/exchange")
    assert page.status_code == 200 and "換貨" in page.text
    r = client.post("/exchange", data={"from_wh": "冠亞暫存倉"}, follow_redirects=False)
    assert r.status_code == 303
    path = r.headers["location"]
    assert path.startswith("/exchange/")
    r = client.post(f"{path}/scan", data={"raw": label("L1")}, follow_redirects=False)  # unbound GTIN: bind panel
    assert r.status_code == 200 and "綁定" in r.text
    r = client.post(f"{path}/bind", data={"raw": label("L1"), "item_code": "A1"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post(f"{path}/submit", follow_redirects=False)
    assert r.status_code == 303
    doc = documents.get_document(repos, int(path.rsplit("/", 1)[1]), "exchange_out")
    assert doc.status == "submitted" and doc.number == "EXC-0001"
    assert lots(repos, "冠亞暫存倉") == {("A1", "L1"): -1}
    assert lots(repos, "冠亞倉") == {("A1", "L1"): 1}
    page = client.get(path)
    assert page.status_code == 200 and "EXC-0001" in page.text and "冠亞倉" in page.text


@pytest.mark.parametrize("bad", ["", "林口長庚", "冠亞倉", "沒有這個倉", "冠亞\x00暫存倉"])
def test_exchange_form_refuses_a_warehouse_that_is_not_a_company_warehouse(logged_in_client, repos, bad):
    r = logged_in_client.post("/exchange", data={"from_wh": bad}, follow_redirects=False)
    assert r.status_code == 400
    assert documents.list_documents(repos, "exchange_out") == []


def test_an_exchange_is_not_reachable_through_another_kinds_url(logged_in_client, repos, user):
    doc = documents.create_exchange(repos, "冠亞暫存倉", user)
    assert logged_in_client.get(f"/inbound/{doc.id}").status_code == 404
    assert logged_in_client.get(f"/exchange/{doc.id}").status_code == 200


def test_a_submitted_exchange_links_only_to_pages_that_exist(logged_in_client, repos, user, bound_item, scan):
    doc = documents.create_exchange(repos, "冠亞暫存倉", user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    page = logged_in_client.get(f"/exchange/{doc.id}").text
    assert 'href="/warehouses/%E5%86%A0%E4%BA%9E%E6%9A%AB%E5%AD%98%E5%80%89"' in page  # the company warehouse it left
    assert 'href="/warehouses/%E5%86%A0%E4%BA%9E%E5%80%89"' not in page  # supplier warehouses have no stock page
