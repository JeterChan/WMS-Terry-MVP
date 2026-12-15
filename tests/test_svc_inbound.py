import pytest

from app.services import documents, inventory
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    InvalidInput,
    NotFound,
    ReasonRequired,
)


def lots(repos, warehouse):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse)}


def new_inbound(repos, user, supplier="冠亞倉", company=None):
    return documents.create_document(
        repos, "inbound", supplier, company or documents.paired_company(repos, supplier), user
    )


def test_inbound_puts_scanned_lots_into_the_company_warehouse(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))  # one scan = one piece
    documents.add_line(repos, doc, scan("L1"))
    documents.add_line(repos, doc, scan("L2"))
    documents.submit_simple(repos, doc, user)
    assert lots(repos, "冠亞暫存倉") == {("A1", "L1"): 2, ("A1", "L2"): 1}
    assert doc.status == "submitted"


def test_nothing_reaches_the_warehouse_before_submit(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    assert lots(repos, "冠亞暫存倉") == {}


def test_inbound_numbers_count_up_from_in_0001(repos, user):
    numbers = [new_inbound(repos, user).number for _ in range(3)]
    assert numbers == ["IN-0001", "IN-0002", "IN-0003"]


def test_default_pairing_has_no_notice(repos, user):
    assert not new_inbound(repos, user, "冠亞倉").pairing_overridden
    assert not new_inbound(repos, user, "天誠倉").pairing_overridden
    assert documents.paired_company(repos, "天誠倉") == "天誠寄存倉"


def test_choosing_a_non_paired_company_warehouse_is_flagged_on_the_document(repos, user, bound_item, scan):
    doc = new_inbound(repos, user, "冠亞倉", company="天誠寄存倉")
    assert doc.pairing_overridden
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert lots(repos, "天誠寄存倉") == {("A1", "L1"): 1}
    assert lots(repos, "冠亞暫存倉") == {}
    assert doc.pairing_overridden  # still on the submitted document


def test_inbound_only_moves_from_a_supplier_to_a_company_warehouse(repos, user):
    for frm, to in [("林口長庚", "冠亞暫存倉"), ("冠亞倉", "林口長庚"), ("冠亞暫存倉", "天誠寄存倉"), ("nope", "冠亞暫存倉")]:
        with pytest.raises(InvalidInput):
            documents.create_document(repos, "inbound", frm, to, user)


def test_unknown_item_needs_a_reason_and_is_recorded_as_unregistered(repos, user, scan):
    doc = new_inbound(repos, user)
    unbound = scan("L1")
    assert unbound.item is None
    for blank in (None, "", "   "):
        with pytest.raises(ReasonRequired):
            documents.add_line(repos, doc, unbound, reason=blank)
    assert doc.lines == []
    line = documents.add_line(repos, doc, unbound, reason="新品，EC 尚未建檔")
    assert line.item_code == "UNREG-04719886972191" and line.reason == "新品，EC 尚未建檔"
    assert line.item.registered is False and line.item.name == "未建檔品項"
    documents.submit_simple(repos, doc, user)
    assert lots(repos, "冠亞暫存倉") == {("UNREG-04719886972191", "L1"): 1}


def test_an_overlong_reason_is_refused(repos, user, scan):
    doc = new_inbound(repos, user)
    with pytest.raises(InvalidInput):
        documents.add_line(repos, doc, scan("L1"), reason="字" * 501)


def test_quantity_can_be_changed_for_a_multi_piece_pack(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.set_qty(repos, line, 5)
    documents.submit_simple(repos, doc, user)
    assert lots(repos, "冠亞暫存倉") == {("A1", "L1"): 5}


@pytest.mark.parametrize("bad", [0, -1, 1_000_001, 1.5, "3", None, True])
def test_quantity_must_be_a_positive_whole_number(repos, user, bound_item, scan, bad):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    with pytest.raises(InvalidInput):
        documents.set_qty(repos, line, bad)
    with pytest.raises(InvalidInput):
        documents.add_line(repos, doc, scan("L2"), qty=bad)
    assert line.qty == 1 and len(doc.lines) == 1


def test_a_draft_line_can_be_deleted_and_never_reaches_the_warehouse(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    keep = documents.add_line(repos, doc, scan("L1"))
    drop = documents.add_line(repos, doc, scan("L2"))
    documents.delete_line(repos, drop)
    assert [line.id for line in doc.lines] == [keep.id]
    documents.submit_simple(repos, doc, user)
    assert lots(repos, "冠亞暫存倉") == {("A1", "L1"): 1}


def test_a_submitted_document_is_locked(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    with pytest.raises(AlreadySubmitted):
        documents.add_line(repos, doc, scan("L2"))
    with pytest.raises(AlreadySubmitted):
        documents.set_qty(repos, line, 9)
    with pytest.raises(AlreadySubmitted):
        documents.delete_line(repos, line)
    assert lots(repos, "冠亞暫存倉") == {("A1", "L1"): 1}


def test_submitting_twice_is_refused_and_does_not_double_the_stock(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    with pytest.raises(AlreadySubmitted):
        documents.submit_simple(repos, doc, user)
    assert lots(repos, "冠亞暫存倉") == {("A1", "L1"): 1}


def test_submit_loses_the_race_when_another_request_already_submitted(repos, user, bound_item, scan, session):
    # A second request holding a stale draft copy of the document: the guarded update refuses it.
    from sqlalchemy.orm import Session

    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    other = Session(session.get_bind())
    try:
        from app.repositories import Repositories

        stale = Repositories(other).documents.get(doc.id)
        assert stale.status == "draft"
        documents.submit_simple(repos, doc, user)
        with pytest.raises(AlreadySubmitted):
            documents.submit_simple(Repositories(other), stale, user)
    finally:
        other.close()
    assert lots(repos, "冠亞暫存倉") == {("A1", "L1"): 1}


def test_an_empty_document_cannot_be_submitted(repos, user):
    doc = new_inbound(repos, user)
    with pytest.raises(EmptyDocument):
        documents.submit_simple(repos, doc, user)
    assert doc.status == "draft"


def test_negative_balances_are_allowed_and_reported(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    # The supplier warehouse is the other side of the movement and goes negative.
    assert lots(repos, "冠亞倉") == {("A1", "L1"): -1}


def test_lots_of_one_item_are_listed_separately_with_their_dates(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1", exp="271231"))
    documents.add_line(repos, doc, scan("L2", exp="280630"))
    documents.add_line(repos, doc, scan("L2", exp="280630"))
    documents.submit_simple(repos, doc, user)
    rows = inventory.content(repos, "冠亞暫存倉")
    assert [(r.item_code, r.lot, str(r.exp_date), r.qty, r.item_name) for r in rows] == [
        ("A1", "L1", "2027-12-31", 1, "脊椎螺釘"),
        ("A1", "L2", "2028-06-30", 2, "脊椎螺釘"),
    ]


def test_company_warehouse_content_only_for_company_warehouses(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    assert [b.lot for b in inventory.company_warehouse_content(repos, "冠亞暫存倉")] == ["L1"]
    for bad in ("冠亞倉", "林口長庚", "不存在"):
        with pytest.raises(NotFound):
            inventory.company_warehouse_content(repos, bad)


def test_documents_are_found_by_id_and_kind_and_lines_by_their_document(repos, user, bound_item, scan):
    doc = new_inbound(repos, user)
    other = new_inbound(repos, user)
    line = documents.add_line(repos, doc, scan("L1"))
    assert documents.get_document(repos, doc.id, "inbound") is doc
    with pytest.raises(NotFound):
        documents.get_document(repos, doc.id, "loan")
    with pytest.raises(NotFound):
        documents.get_document(repos, 9999, "inbound")
    with pytest.raises(NotFound):
        documents.get_line(repos, other, line.id)
    assert documents.get_line(repos, doc, line.id) is line


@pytest.mark.parametrize("text, expected", [("3", 3), (" 12 ", 12), ("1000000", 1_000_000)])
def test_quantity_text_from_a_form_is_parsed(text, expected):
    assert inventory.parse_qty(text) == expected


@pytest.mark.parametrize("bad", ["", "abc", "0", "-1", "1.5", "1_0", "+5", "１２", "1e3", "1000001", "9" * 40])
def test_quantity_text_that_is_not_a_positive_whole_number_is_refused(bad):
    with pytest.raises(InvalidInput):
        inventory.parse_qty(bad)


def test_create_inbound_defaults_to_the_paired_company_warehouse(repos, user):
    paired = documents.create_inbound(repos, "天誠倉", None, user)
    assert paired.to_wh == "天誠寄存倉" and not paired.pairing_overridden
    assert documents.create_inbound(repos, "天誠倉", "", user).to_wh == "天誠寄存倉"
    changed = documents.create_inbound(repos, "天誠倉", "冠亞暫存倉", user)
    assert changed.to_wh == "冠亞暫存倉" and changed.pairing_overridden


@pytest.mark.parametrize("bad", ["a\x00b", "a\tb", "a\nb", "a\x7fb"])
def test_control_characters_in_a_reason_are_refused(repos, user, bad):
    doc = new_inbound(repos, user)
    unbound = resolve_unbound(repos)
    with pytest.raises(InvalidInput, match="控制字元"):
        documents.add_line(repos, doc, unbound, reason=bad)
    assert doc.lines == []


def resolve_unbound(repos):
    from app.services.catalog import resolve_scan

    return resolve_scan(repos, "(01)04719886972191(10)L1")


def test_bind_and_add_refuses_a_submitted_document_before_binding(repos, user, bound_item, scan):
    from app.services.catalog import EcRow, import_items

    import_items(repos, [EcRow("A2", "骨板", "", {})])
    doc = new_inbound(repos, user)
    documents.add_line(repos, doc, scan("L1"))
    documents.submit_simple(repos, doc, user)
    with pytest.raises(AlreadySubmitted):
        documents.bind_and_add_line(repos, doc, "(01)00000000000017(10)L1", "A2", user)
    assert repos.gtins.get("00000000000017") is None


def test_search_ignores_control_characters(repos, bound_item):
    from app.services.catalog import search_items

    assert [i.code for i in search_items(repos, "A\x001")] == ["A1"]


def test_bind_with_a_control_character_in_the_item_code_is_not_found(repos, user, bound_item):
    from app.services.catalog import bind_gtin

    with pytest.raises(NotFound):
        bind_gtin(repos, "00000000000017", "A1\x00", user)
