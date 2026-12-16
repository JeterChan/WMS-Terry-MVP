import pytest

from app.services import documents, inventory
from app.services.errors import AlreadySubmitted, EmptyDocument, InvalidInput, NotFound

COMPANY = "冠亞暫存倉"
SUPPLIER = "冠亞倉"


def stock(repos, user, scan, lots, supplier=SUPPLIER):
    doc = documents.create_inbound(repos, supplier, None, user)
    for lot in lots:
        documents.add_line(repos, doc, scan(lot))
    documents.submit_simple(repos, doc, user)


def lots(repos, warehouse, tray=None):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse, tray)}


def test_exchange_sends_loose_company_stock_back_to_the_paired_supplier_warehouse(repos, user, bound_item, scan):
    stock(repos, user, scan, ["L1", "L1", "L2"])
    doc = documents.create_exchange(repos, COMPANY, user)
    assert (doc.kind, doc.number, doc.status) == ("exchange_out", "EXC-0001", "draft")
    assert (doc.from_wh, doc.to_wh, doc.tray_no) == (COMPANY, SUPPLIER, None)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert doc.status == "submitted"
    assert lots(repos, COMPANY) == {("A1", "L1"): 1, ("A1", "L2"): 1}
    # the supplier warehouse had -3 from the inbound and gets the exchanged piece back
    assert lots(repos, SUPPLIER) == {("A1", "L1"): -1, ("A1", "L2"): -1}


def test_exchange_numbers_count_up_from_exc_0001_and_the_other_company_warehouse_goes_to_its_own_supplier(repos, user):
    first = documents.create_exchange(repos, COMPANY, user)
    second = documents.create_exchange(repos, "天誠寄存倉", user)
    assert [first.number, second.number] == ["EXC-0001", "EXC-0002"]
    assert second.to_wh == "天誠倉"


@pytest.mark.parametrize("bad", ["林口長庚", SUPPLIER, "已使用", "期初", "沒有這個倉", "", "冠亞\x00暫存倉"])
def test_exchange_only_starts_from_a_company_warehouse(repos, user, bad):
    with pytest.raises(InvalidInput):
        documents.create_exchange(repos, bad, user)
    assert documents.list_documents(repos, "exchange_out") == []


def test_exchange_documents_only_run_company_to_supplier(repos, user):
    for frm, to in ((SUPPLIER, COMPANY), (COMPANY, "林口長庚"), (COMPANY, COMPANY)):
        with pytest.raises(InvalidInput):
            documents.create_document(repos, "exchange_out", frm, to, user)


def test_an_exchange_cannot_be_submitted_twice_or_empty_and_a_submitted_one_is_locked(repos, user, bound_item, scan):
    doc = documents.create_exchange(repos, COMPANY, user)
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, doc, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    with pytest.raises(AlreadySubmitted):
        documents.submit_simple(repos, doc, user)
    with pytest.raises(AlreadySubmitted):
        documents.add_line(repos, doc, scan("L2"))
    assert lots(repos, SUPPLIER) == {("A1", "L1"): 1}


def test_exchange_documents_are_not_reachable_as_other_kinds(repos, user):
    doc = documents.create_exchange(repos, COMPANY, user)
    for kind in ("inbound", "baseline", "loan", "return"):
        with pytest.raises(NotFound):
            documents.get_document(repos, doc.id, kind)
    assert documents.get_document(repos, doc.id, "exchange_out") is doc
