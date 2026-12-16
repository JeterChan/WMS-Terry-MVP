import pytest

from app.services import documents, inventory
from app.services.errors import AlreadySubmitted, EmptyDocument, InvalidInput, NotFound


def tray(repos, warehouse, tray_no):
    return {(b.item_code, b.lot): b.qty for b in inventory.tray_content(repos, warehouse, tray_no)}


def loose(repos, warehouse):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse, None)}


def new_baseline(repos, user, company="冠亞暫存倉", tray_no="S1"):
    return documents.create_baseline(repos, company, tray_no, user)


def test_baseline_puts_scanned_lots_into_the_tray(repos, user, bound_item, scan):
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.add_line(repos, doc, scan("L1"))
    documents.add_line(repos, doc, scan("L2"))
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 2, ("A1", "L2"): 1}
    assert doc.status == "submitted"


def test_baseline_numbers_count_up_from_base_0001_independently_of_inbound(repos, user):
    documents.create_inbound(repos, "冠亞倉", None, user)
    numbers = [new_baseline(repos, user, tray_no=f"S{i}").number for i in range(3)]
    assert numbers == ["BASE-0001", "BASE-0002", "BASE-0003"]


def test_baseline_leaves_loose_stock_alone(repos, user, bound_item, scan):
    inbound = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(repos, inbound, scan("L9"))
    documents.add_line(repos, inbound, scan("L9"))
    documents.submit_simple(repos, inbound, user)
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert loose(repos, "冠亞暫存倉") == {("A1", "L9"): 2}
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1}
    # the warehouse as a whole holds both
    assert {(b.lot): b.qty for b in inventory.content(repos, "冠亞暫存倉")} == {"L9": 2, "L1": 1}


def test_nothing_reaches_the_tray_before_submit(repos, user, bound_item, scan):
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    assert tray(repos, "冠亞暫存倉", "S1") == {}


@pytest.mark.parametrize("bad", ["", "   ", None, "a\x00b", "a\tb", "a\nb", "a\x7fb", "S" * 51])
def test_the_tray_number_must_be_non_empty_bounded_and_free_of_control_characters(repos, user, bad):
    with pytest.raises(InvalidInput):
        documents.create_baseline(repos, "冠亞暫存倉", bad, user)
    assert documents.list_documents(repos, "baseline") == []


def test_the_tray_number_is_trimmed_and_may_be_up_to_50_characters(repos, user, bound_item, scan):
    doc = documents.create_baseline(repos, "冠亞暫存倉", "  S1  ", user)
    assert doc.tray_no == "S1"
    assert documents.create_baseline(repos, "冠亞暫存倉", "S" * 50, user).tray_no == "S" * 50


@pytest.mark.parametrize("bad", ["冠亞倉", "林口長庚", "期初", "已使用", "不存在", "冠亞\x00暫存倉"])
def test_a_baseline_only_goes_into_a_company_warehouse(repos, user, bad):
    with pytest.raises(InvalidInput):
        documents.create_baseline(repos, bad, "S1", user)


def test_baseline_cannot_be_made_with_another_source(repos, user):
    with pytest.raises(InvalidInput):
        documents.create_document(repos, "baseline", "冠亞倉", "冠亞暫存倉", user, tray_no="S1")


def test_a_baseline_is_a_baseline_document_not_an_inbound_one(repos, user):
    doc = new_baseline(repos, user)
    assert documents.get_document(repos, doc.id, "baseline") is doc
    with pytest.raises(NotFound):
        documents.get_document(repos, doc.id, "inbound")
    assert [d.id for d in documents.list_documents(repos, "baseline")] == [doc.id]
    assert documents.list_documents(repos, "inbound") == []


def test_unknown_items_need_a_reason_on_a_baseline_too(repos, user, scan):
    from app.services.errors import ReasonRequired

    doc = new_baseline(repos, user)
    with pytest.raises(ReasonRequired):
        documents.add_line(repos, doc, scan("L1"))
    documents.add_line(repos, doc, scan("L1"), reason="新品，EC 尚未建檔")
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("UNREG-04719886972191", "L1"): 1}


def test_quantity_edit_and_line_deletion_work_before_submit(repos, user, bound_item, scan):
    doc = new_baseline(repos, user)
    keep = documents.add_line(repos, doc, scan("L1"))
    drop = documents.add_line(repos, doc, scan("L2"))
    documents.set_qty(repos, keep, 5)
    documents.delete_line(repos, drop)
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 5}


def test_a_submitted_baseline_is_locked_and_cannot_be_submitted_twice(repos, user, bound_item, scan):
    doc = new_baseline(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    with pytest.raises(AlreadySubmitted):
        documents.add_line(repos, doc, scan("L2"))
    with pytest.raises(AlreadySubmitted):
        documents.set_qty(repos, line, 9)
    with pytest.raises(AlreadySubmitted):
        documents.delete_line(repos, line)
    with pytest.raises(AlreadySubmitted):
        documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1}


def test_an_empty_baseline_cannot_be_submitted(repos, user):
    doc = new_baseline(repos, user)
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, doc, user)
    assert doc.status == "draft"


def test_baseline_draws_stock_from_the_opening_location_which_may_go_negative(repos, user, bound_item, scan):
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert {(b.lot): b.qty for b in inventory.content(repos, "期初")} == {"L1": -1}


def test_the_same_lot_in_two_trays_is_kept_apart(repos, user, bound_item, scan):
    for tray_no, count in (("S1", 2), ("S2", 3)):
        doc = new_baseline(repos, user, tray_no=tray_no)
        for _ in range(count):
            documents.add_line(repos, doc, scan("L1"))
        documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 2}
    assert tray(repos, "冠亞暫存倉", "S2") == {("A1", "L1"): 3}
    assert loose(repos, "冠亞暫存倉") == {}


def test_a_second_baseline_for_the_same_tray_adds_to_it(repos, user, bound_item, scan):
    for _ in range(2):
        doc = new_baseline(repos, user)
        documents.add_line(repos, doc, scan("L1"))
        documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 2}


def test_tray_content_is_only_for_company_warehouses_and_sane_tray_numbers(repos, user):
    # (hospital warehouses are served since #6: a loaned tray is there)
    for bad_wh in ("冠亞倉", "已使用", "不存在"):
        with pytest.raises(NotFound):
            inventory.tray_content(repos, bad_wh, "S1")
    for bad_tray in ("", "  ", "a\x00b", "S" * 51):
        with pytest.raises(NotFound):
            inventory.tray_content(repos, "冠亞暫存倉", bad_tray)
    assert inventory.tray_content(repos, "冠亞暫存倉", "從沒用過") == []



def baseline_tray(repos, user, scan, company, tray_no, lots):
    doc = new_baseline(repos, user, company=company, tray_no=tray_no)
    for lot in lots:
        documents.add_line(repos, doc, scan(lot))
    documents.submit_simple(repos, doc, user)
    return doc


def test_trays_lists_where_each_tray_is_with_its_piece_count(repos, user, bound_item, scan):
    baseline_tray(repos, user, scan, "冠亞暫存倉", "S2", ["L1", "L1", "L2"])
    baseline_tray(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    baseline_tray(repos, user, scan, "天誠寄存倉", "T9", ["L3"])
    found = [(t.warehouse, t.tray_no, t.qty, t.lots) for t in inventory.trays(repos)]
    assert found == [("冠亞暫存倉", "S1", 1, 1), ("冠亞暫存倉", "S2", 3, 2), ("天誠寄存倉", "T9", 1, 1)]


def test_trays_has_nothing_before_any_baseline_is_submitted(repos, user, bound_item, scan):
    doc = new_baseline(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    assert inventory.trays(repos) == []


def test_loose_stock_is_not_a_tray(repos, user, bound_item, scan):
    doc = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert inventory.trays(repos) == []


def test_find_tray_says_where_the_tray_is(repos, user, bound_item, scan):
    baseline_tray(repos, user, scan, "冠亞暫存倉", "S1", ["L1"])
    baseline_tray(repos, user, scan, "天誠寄存倉", "S1", ["L1", "L1"])  # same number in another warehouse
    baseline_tray(repos, user, scan, "冠亞暫存倉", "S2", ["L1"])
    assert [(t.warehouse, t.qty) for t in inventory.trays(repos, "S1")] == [("冠亞暫存倉", 1), ("天誠寄存倉", 2)]
    assert inventory.trays(repos, " S1 ") == inventory.trays(repos, "S1")
    assert inventory.trays(repos, "S3") == []
    assert inventory.trays(repos, "a\x00b") == []


def test_tray_numbers_are_normalised_so_look_alikes_are_the_same_tray(repos, user, bound_item, scan):
    for typed in ("S1", "Ｓ１", "S1​", "﻿S‌1‍", " S１ "):
        assert documents.create_baseline(repos, "冠亞暫存倉", typed, user).tray_no == "S1"
    doc = documents.create_baseline(repos, "冠亞暫存倉", "Ｓ１", user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert tray(repos, "冠亞暫存倉", "S1") == {("A1", "L1"): 1}
    assert tray(repos, "冠亞暫存倉", "S1​") == {("A1", "L1"): 1}
    assert [t.tray_no for t in inventory.trays(repos, "Ｓ１")] == ["S1"]


@pytest.mark.parametrize("bad", ["​", "﻿‌‍", "a b", "a b", " ", "a\x85b"])
def test_invisible_only_and_line_separator_tray_numbers_are_refused(repos, user, bad):
    with pytest.raises(InvalidInput):
        documents.create_baseline(repos, "冠亞暫存倉", bad, user)
    assert documents.list_documents(repos, "baseline") == []


@pytest.mark.parametrize("kind, frm, to", [("inbound", "冠亞倉", "冠亞暫存倉"), ("exchange_out", "冠亞暫存倉", "冠亞倉")])
def test_documents_that_do_not_use_trays_refuse_a_tray_number(repos, user, kind, frm, to):
    with pytest.raises(InvalidInput):
        documents.create_document(repos, kind, frm, to, user, tray_no="S1")
    assert documents.list_documents(repos, kind) == []
    assert documents.create_document(repos, kind, frm, to, user).tray_no is None
