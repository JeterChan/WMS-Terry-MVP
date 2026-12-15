import pytest


from app.services import documents, inventory, loans
from app.services.errors import AlreadySubmitted, EmptyDocument, InvalidInput, NotFound, TrayAtHospital

COMPANY = "冠亞暫存倉"


def tray(repos, warehouse, tray_no):
    return {(b.item_code, b.lot): b.qty for b in inventory.tray_content(repos, warehouse, tray_no)}


def loose(repos, warehouse=COMPANY):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse, None)}


def put_in_tray(repos, user, scan, lots, tray_no="S1", company=COMPANY):
    """A 期初 document that fills a tray; `lots` is a list of lot names, one scan each."""
    doc = documents.create_baseline(repos, company, tray_no, user)
    for lot in lots:
        documents.add_line(repos, doc, scan(lot))
    documents.submit_simple(repos, doc, user)


def stock_loose(repos, user, scan, lots, company="冠亞倉"):
    doc = documents.create_inbound(repos, company, None, user)
    for lot in lots:
        documents.add_line(repos, doc, scan(lot))
    documents.submit_simple(repos, doc, user)


@pytest.fixture
def tray_s1(repos, user, bound_item, scan):
    """Tray S1 in 冠亞暫存倉 holds L1 x2."""
    put_in_tray(repos, user, scan, ["L1", "L1"])


def start(repos, user, tray_no="S1", frm=COMPANY, to="林口長庚"):
    return loans.start_loan(repos, frm, to, tray_no, user)


def test_a_loan_ships_the_whole_prefilled_tray_to_the_hospital(repos, user, tray_s1):
    loan = start(repos, user)
    assert [(l.item_code, l.lot, l.qty, l.source) for l in loan.lines] == [("A1", "L1", 2, "prefill")]
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2}
    assert tray(repos, COMPANY, "S1") == {}
    assert loan.status == "submitted"


def test_loans_are_numbered_from_out_0001_and_carry_one_source_one_destination_one_tray(repos, user, tray_s1):
    first, second = start(repos, user), start(repos, user, to="台北長庚")
    assert [first.number, second.number] == ["OUT-0001", "OUT-0002"]
    assert (first.kind, first.from_wh, first.to_wh, first.tray_no) == ("loan", COMPANY, "林口長庚", "S1")


def test_nothing_moves_before_submit(repos, user, tray_s1):
    start(repos, user)
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 2}
    assert tray(repos, "林口長庚", "S1") == {}


def test_a_tray_that_is_at_a_hospital_cannot_be_loaned_again(repos, user, tray_s1):
    loans.submit_loan(repos, start(repos, user), user)
    with pytest.raises(TrayAtHospital) as e:
        start(repos, user, to="台北長庚")
    assert e.value.hospital == "林口長庚"
    assert str(e.value) == "出貨盤 S1 目前在 林口長庚"
    assert [d.number for d in documents.list_documents(repos, "loan")] == ["OUT-0001"]  # nothing was created


def test_a_refused_loan_burns_no_number(repos, user, tray_s1):
    loans.submit_loan(repos, start(repos, user), user)
    with pytest.raises(TrayAtHospital):
        start(repos, user)
    assert start(repos, user, tray_no="S2").number == "OUT-0002"


def test_a_tray_in_a_hospital_is_still_refused_when_other_lots_are_loose_in_the_company(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L9"])
    loans.submit_loan(repos, start(repos, user), user)
    with pytest.raises(TrayAtHospital):
        start(repos, user)


def test_only_the_tray_that_is_out_is_refused(repos, user, tray_s1, scan):
    put_in_tray(repos, user, scan, ["L5"], tray_no="S2")
    loans.submit_loan(repos, start(repos, user), user)
    assert start(repos, user, tray_no="S2").number == "OUT-0002"


def test_a_draft_loan_for_a_tray_that_went_out_meanwhile_cannot_be_submitted(repos, user, tray_s1):
    first, second = start(repos, user), start(repos, user, to="台北長庚")
    loans.submit_loan(repos, first, user)
    with pytest.raises(TrayAtHospital):
        loans.submit_loan(repos, second, user)
    assert second.status == "draft"
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2}
    assert tray(repos, "台北長庚", "S1") == {}


@pytest.mark.parametrize("bad", ["", "   ", None, "a\x00b", "a\tb", "a\x7fb", "S" * 51])
def test_the_tray_number_must_be_valid(repos, user, tray_s1, bad):
    with pytest.raises(InvalidInput):
        start(repos, user, tray_no=bad)
    assert documents.list_documents(repos, "loan") == []


@pytest.mark.parametrize(
    "frm,to",
    [
        ("冠亞倉", "林口長庚"),  # supplier warehouse
        ("林口長庚", "台北長庚"),  # hospital as source
        (COMPANY, "天誠寄存倉"),  # company as destination
        (COMPANY, "已使用"),
        ("期初", "林口長庚"),
        (COMPANY, "不存在"),
        ("冠亞\x00暫存倉", "林口長庚"),
        (COMPANY, ""),
    ],
)
def test_a_loan_goes_from_a_company_warehouse_to_a_hospital_warehouse(repos, user, tray_s1, frm, to):
    with pytest.raises(InvalidInput):
        start(repos, user, frm=frm, to=to)
    assert documents.list_documents(repos, "loan") == []


def test_the_tray_number_is_normalised_like_everywhere_else(repos, user, tray_s1):
    loan = start(repos, user, tray_no="  Ｓ１ ")
    assert loan.tray_no == "S1"
    assert [l.qty for l in loan.lines] == [2]


def test_an_empty_or_unknown_tray_gives_a_loan_with_no_prefilled_lines(repos, user, bound_item, scan):
    loan = start(repos, user, tray_no="NEW")
    assert loan.lines == []
    with pytest.raises(EmptyDocument):
        loans.submit_loan(repos, loan, user)
    assert loan.status == "draft"


def test_prefill_comes_from_the_source_warehouse_tray_only(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["L1"], tray_no="S1", company="天誠寄存倉")
    put_in_tray(repos, user, scan, ["L2", "L2"], tray_no="S1", company=COMPANY)
    stock_loose(repos, user, scan, ["L9"])
    loan = start(repos, user)
    assert [(l.lot, l.qty) for l in loan.lines] == [("L2", 2)]


def test_prefill_keeps_each_lot_with_its_dates_and_skips_negative_balances(repos, user, bound_item, scan):
    put_in_tray(repos, user, lambda lot: scan(lot, exp="280630" if lot == "L1" else None), ["L1", "L3"])
    inventory.post(
        repos,
        document=documents.create_baseline(repos, COMPANY, "S1", user),
        specs=[inventory.MoveSpec("A1", "NEG", None, None, 2, (COMPANY, "S1"), (COMPANY, None))],
        user=user,
    )
    loan = start(repos, user)
    assert [(l.lot, l.qty, str(l.exp_date)) for l in loan.lines] == [("L1", 1, "2028-06-30"), ("L3", 1, "None")]
    loans.submit_loan(repos, loan, user)
    assert {b.lot: str(b.exp_date) for b in inventory.tray_content(repos, "林口長庚", "S1")} == {
        "L1": "2028-06-30",
        "L3": "None",
    }


def test_rescanning_a_prefilled_lot_only_confirms_it(repos, user, tray_s1, scan):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, scan("L1"))
    assert (line.source, line.qty, line.confirmed_qty) == ("prefill", 2, 1)
    assert len(loan.lines) == 1
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2}
    assert tray(repos, COMPANY, "S1") == {}


def test_rescans_confirm_up_to_the_prefilled_count_and_then_add_a_piece_from_loose_stock(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L1"])
    loan = start(repos, user)
    for _ in range(2):
        loans.add_loan_scan(repos, loan, scan("L1"))
    assert [(l.source, l.qty, l.confirmed_qty) for l in loan.lines] == [("prefill", 2, 2)]
    third = loans.add_loan_scan(repos, loan, scan("L1"))
    assert (third.source, third.qty) == ("scan", 1)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 3}
    assert loose(repos) == {}


def test_a_new_lot_is_taken_from_loose_stock_and_joins_the_shipment(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L3", "L3", "L4"])
    loan = start(repos, user)
    added = loans.add_loan_scan(repos, loan, scan("L3"))
    assert (added.source, added.lot, added.qty, added.confirmed_qty) == ("scan", "L3", 1, 0)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2, ("A1", "L3"): 1}
    assert tray(repos, COMPANY, "S1") == {}
    assert loose(repos) == {("A1", "L3"): 1, ("A1", "L4"): 1}


def test_an_added_line_can_have_its_quantity_changed_and_be_deleted(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L3", "L3", "L4"])
    loan = start(repos, user)
    keep = loans.add_loan_scan(repos, loan, scan("L3"))
    drop = loans.add_loan_scan(repos, loan, scan("L4"))
    documents.set_qty(repos, keep, 2)
    documents.delete_line(repos, drop)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2, ("A1", "L3"): 2}
    assert loose(repos) == {("A1", "L4"): 1}


def test_prefilled_lines_cannot_be_edited_or_deleted_here(repos, user, tray_s1):
    loan = start(repos, user)
    line = loan.lines[0]
    with pytest.raises(InvalidInput):
        documents.set_qty(repos, line, 1)
    with pytest.raises(InvalidInput):
        documents.delete_line(repos, line)
    assert [(l.qty, l.source) for l in loan.lines] == [(2, "prefill")]


def test_a_lot_found_nowhere_is_still_shipped_and_loose_stock_goes_negative(repos, user, tray_s1, scan):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, scan("NEWLOT"))
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2, ("A1", "NEWLOT"): 1}
    assert loose(repos) == {("A1", "NEWLOT"): -1}


def test_an_unlisted_item_needs_a_reason_and_matches_its_prefilled_line(repos, user, scan):
    unlisted = "00000000000017"
    doc = documents.create_baseline(repos, COMPANY, "S1", user)
    documents.add_line(repos, doc, scan("U1", gtin=unlisted), reason="主檔沒有")
    documents.submit_simple(repos, doc, user)
    loan = start(repos, user)
    with pytest.raises(documents.ReasonRequired):
        loans.add_loan_scan(repos, loan, scan("U1", gtin=unlisted))
    line = loans.add_loan_scan(repos, loan, scan("U1", gtin=unlisted), reason="主檔沒有")
    assert (line.source, line.confirmed_qty) == ("prefill", 1)
    other = loans.add_loan_scan(repos, loan, scan("U2", gtin=unlisted), reason="主檔沒有")
    assert (other.source, other.item_code, other.reason) == ("scan", f"UNREG-{unlisted}", "主檔沒有")


def test_submitting_twice_is_refused_and_ships_once(repos, user, tray_s1):
    loan = start(repos, user)
    loans.submit_loan(repos, loan, user)
    with pytest.raises(AlreadySubmitted):
        loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2}


def test_a_submitted_loan_is_locked_against_every_edit(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L3"])
    loan = start(repos, user)
    added = loans.add_loan_scan(repos, loan, scan("L3"))
    loans.submit_loan(repos, loan, user)
    with pytest.raises(AlreadySubmitted):
        loans.add_loan_scan(repos, loan, scan("L1"))  # would only confirm
    with pytest.raises(AlreadySubmitted):
        loans.add_loan_scan(repos, loan, scan("L7"))  # would add
    with pytest.raises(AlreadySubmitted):
        documents.set_qty(repos, added, 5)
    with pytest.raises(AlreadySubmitted):
        documents.delete_line(repos, added)
    assert [(l.lot, l.qty, l.confirmed_qty) for l in loan.lines] == [("L1", 2, 0), ("L3", 1, 0)]
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2, ("A1", "L3"): 1}


def test_only_loans_are_submitted_as_loans(repos, user, tray_s1):
    inbound = documents.create_inbound(repos, "冠亞倉", None, user)
    with pytest.raises(InvalidInput):
        loans.submit_loan(repos, inbound, user)
    loan = start(repos, user)
    with pytest.raises(InvalidInput):
        documents.submit_simple(repos, loan, user)


def test_the_loan_list_shows_submitted_loans_that_are_not_returned_and_drafts_apart(repos, user, tray_s1, scan):
    put_in_tray(repos, user, scan, ["L5"], tray_no="S2")
    shipped, draft = start(repos, user), start(repos, user, tray_no="S2")
    assert loans.open_loans(repos) == []
    loans.submit_loan(repos, shipped, user)
    assert [d.number for d in loans.open_loans(repos)] == ["OUT-0001"]
    assert [d.number for d in loans.draft_loans(repos)] == ["OUT-0002"]


def test_a_loan_with_a_submitted_return_is_no_longer_listed(repos, user, tray_s1):
    loan = start(repos, user)
    loans.submit_loan(repos, loan, user)
    ret = documents.create_document(repos, "return", "林口長庚", COMPANY, user, tray_no="S1", loan_id=loan.id)
    assert [d.number for d in loans.open_loans(repos)] == ["OUT-0001"]  # a draft return does not count
    ret.status = "submitted"
    repos.commit()
    assert loans.open_loans(repos) == []


def test_loans_are_found_as_loans_only(repos, user, tray_s1):
    loan = start(repos, user)
    assert documents.get_document(repos, loan.id, "loan") is loan
    with pytest.raises(NotFound):
        documents.get_document(repos, loan.id, "inbound")


# --- #7 loan rules -------------------------------------------------------------------------------

from datetime import date

from app.services.errors import ExpiryReasonRequired, WrongSourceWarehouse

TODAY = date(2026, 12, 15)


def test_one_year_ahead_takes_feb_28_for_a_leap_day():
    assert loans.add_one_year(date(2026, 12, 15)) == date(2027, 12, 15)
    assert loans.add_one_year(date(2028, 2, 29)) == date(2029, 2, 28)
    assert loans.add_one_year(date(2027, 2, 28)) == date(2028, 2, 28)


def test_an_expiry_before_today_plus_one_year_warns_and_exactly_one_year_does_not():
    assert loans.expiry_warning(date(2027, 12, 14), TODAY)
    assert not loans.expiry_warning(date(2027, 12, 15), TODAY)
    assert not loans.expiry_warning(date(2027, 12, 16), TODAY)
    assert loans.expiry_warning(date(2020, 1, 1), TODAY)  # already expired warns too
    assert not loans.expiry_warning(None, TODAY)  # manufacture-date-only items are not checked


def test_on_a_leap_day_exactly_one_year_ahead_is_feb_28_and_does_not_warn():
    leap = date(2028, 2, 29)
    assert not loans.expiry_warning(date(2029, 2, 28), leap)
    assert loans.expiry_warning(date(2029, 2, 27), leap)


def test_a_piece_expiring_within_a_year_needs_a_reason_and_keeps_it_on_the_line(repos, user, tray_s1, scan):
    loan = start(repos, user)
    with pytest.raises(ExpiryReasonRequired) as e:
        loans.add_loan_scan(repos, loan, scan("L3", exp="270601"), today=TODAY)
    assert str(e.value) == "效期剩不到一年，請填原因"
    assert [l.lot for l in loan.lines] == ["L1"]  # nothing was added
    added = loans.add_loan_scan(repos, loan, scan("L3", exp="270601"), expiry_reason="  醫師指定  ", today=TODAY)
    assert (added.lot, added.expiry_reason) == ("L3", "醫師指定")
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2, ("A1", "L3"): 1}


def test_exactly_one_year_of_shelf_life_is_added_without_a_reason(repos, user, tray_s1, scan):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, scan("L3", exp="271215"), today=TODAY)
    assert line.expiry_reason is None


def test_a_piece_with_only_a_manufacture_date_is_not_checked(repos, user, tray_s1):
    from app.services.catalog import resolve_scan

    loan = start(repos, user)
    only_mfg = resolve_scan(repos, "(01)04719886972191(10)M1(11)200101")
    line = loans.add_loan_scan(repos, loan, only_mfg, today=TODAY)
    assert (line.mfg_date, line.exp_date, line.expiry_reason) == (date(2020, 1, 1), None, None)


def test_a_reason_given_for_a_piece_that_needs_none_is_not_stored(repos, user, tray_s1, scan):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, scan("L3", exp="300101"), expiry_reason="沒必要", today=TODAY)
    assert line.expiry_reason is None


def test_rescanning_a_near_expiry_prefilled_lot_also_needs_a_reason_and_confirms_with_it(repos, user, bound_item, scan):
    put_in_tray(repos, user, lambda lot: scan(lot, exp="270601"), ["L1", "L1"])
    loan = start(repos, user)
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, scan("L1", exp="270601"), today=TODAY)
    assert loan.lines[0].confirmed_qty == 0
    line = loans.add_loan_scan(repos, loan, scan("L1", exp="270601"), expiry_reason="急件", today=TODAY)
    assert (line.source, line.confirmed_qty, line.expiry_reason) == ("prefill", 1, "急件")


@pytest.mark.parametrize("bad", ["a\x00b", "a\tb", "a\x7fb", "x" * 501])
def test_an_expiry_reason_is_checked_like_every_reason(repos, user, tray_s1, scan, bad):
    loan = start(repos, user)
    with pytest.raises(InvalidInput):
        loans.add_loan_scan(repos, loan, scan("L3", exp="270601"), expiry_reason=bad, today=TODAY)
    assert [l.lot for l in loan.lines] == ["L1"]


def test_a_blank_expiry_reason_does_not_count(repos, user, tray_s1, scan):
    loan = start(repos, user)
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, scan("L3", exp="270601"), expiry_reason="   ", today=TODAY)


OTHER = "天誠寄存倉"


def test_a_lot_held_only_by_the_other_company_warehouse_is_refused(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L9"], company="天誠倉")
    loan = start(repos, user)
    with pytest.raises(WrongSourceWarehouse) as e:
        loans.add_loan_scan(repos, loan, scan("L9"))
    assert str(e.value).startswith("此材料不在 冠亞暫存倉")
    assert e.value.elsewhere == OTHER
    assert [l.lot for l in loan.lines] == ["L1"]
    loans.submit_loan(repos, loan, user)
    assert loose(repos, OTHER) == {("A1", "L9"): 1}  # nothing of it moved


def test_a_lot_in_the_other_warehouse_trays_counts_as_held_there(repos, user, tray_s1, scan):
    put_in_tray(repos, user, scan, ["L9"], tray_no="T1", company=OTHER)
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(repos, start(repos, user), scan("L9"))


def test_a_lot_the_source_still_holds_is_allowed_even_if_the_other_one_has_it_too(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L9"], company="天誠倉")
    stock_loose(repos, user, scan, ["L9"])
    line = loans.add_loan_scan(repos, start(repos, user), scan("L9"))
    assert line.source == "scan"


def test_a_lot_the_source_ran_out_of_is_refused_when_the_other_holds_it(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L9"], company="天誠倉")
    first = start(repos, user)
    loans.add_loan_scan(repos, first, scan("NEG"))  # leaves the source at -1 for NEG; unknown anywhere: allowed
    loans.submit_loan(repos, first, user)
    stock_loose(repos, user, scan, ["NEG"], company="天誠倉")
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(repos, start(repos, user, tray_no="S2"), scan("NEG"))  # source -1, other +1


def test_a_lot_found_in_neither_warehouse_is_allowed(repos, user, tray_s1, scan):
    line = loans.add_loan_scan(repos, start(repos, user), scan("NOWHERE"))
    assert line.source == "scan"


def test_a_lot_that_the_other_warehouse_has_used_up_is_allowed(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L9"], company="天誠倉")
    out = documents.create_document(repos, "loan", OTHER, "林口長庚", user, tray_no="X")
    documents.add_line(repos, out, scan("L9"))
    loans.submit_loan(repos, out, user)  # the other warehouse now holds 0 of L9
    assert loans.add_loan_scan(repos, start(repos, user), scan("L9")).source == "scan"


def test_the_wrong_source_check_follows_the_loans_own_source_warehouse(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["L1"], tray_no="T9", company=OTHER)
    stock_loose(repos, user, scan, ["L8"])  # held by 冠亞暫存倉
    loan = start(repos, user, tray_no="T9", frm=OTHER)
    with pytest.raises(WrongSourceWarehouse) as e:
        loans.add_loan_scan(repos, loan, scan("L8"))
    assert str(e.value).startswith("此材料不在 天誠寄存倉")



def test_the_remove_reasons_are_the_four_from_the_spec():
    assert loans.REMOVE_REASONS == ("效期換貨", "破損", "挪到其他出貨盤", "其他")


@pytest.mark.parametrize("why", ["效期換貨", "破損", "挪到其他出貨盤", "其他"])
def test_a_removed_prefilled_line_stays_in_the_company_warehouse_as_loose_stock(repos, user, bound_item, scan, why):
    put_in_tray(repos, user, scan, ["L1", "L1", "L2"])
    loan = start(repos, user)
    l1 = next(l for l in loan.lines if l.lot == "L1")
    loans.remove_line(repos, l1, why)
    assert (l1.removed, l1.reason) == (True, why)
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 2, ("A1", "L2"): 1}  # nothing moves before submit
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L2"): 1}
    assert tray(repos, COMPANY, "S1") == {}
    assert loose(repos) == {("A1", "L1"): 2}


@pytest.mark.parametrize("bad", ["", "  ", "壞掉", "破損 ", "其他。", None, "a\x00b", "效期換貨\n"])
def test_a_remove_reason_must_be_one_of_the_four(repos, user, bound_item, scan, bad):
    put_in_tray(repos, user, scan, ["L1", "L2"])
    loan = start(repos, user)
    with pytest.raises(InvalidInput):
        loans.remove_line(repos, loan.lines[0], bad)
    assert [(l.removed, l.reason) for l in loan.lines] == [(False, None), (False, None)]


def test_only_prefilled_lines_can_be_removed(repos, user, tray_s1, scan):
    loan = start(repos, user)
    added = loans.add_loan_scan(repos, loan, scan("L3"))
    with pytest.raises(InvalidInput):
        loans.remove_line(repos, added, "破損")
    assert added.removed is False


def test_a_line_cannot_be_removed_twice(repos, user, tray_s1):
    loan = start(repos, user)
    loans.remove_line(repos, loan.lines[0], "破損")
    with pytest.raises(InvalidInput):
        loans.remove_line(repos, loan.lines[0], "其他")
    assert loan.lines[0].reason == "破損"


def test_a_removed_line_is_not_confirmed_by_a_rescan_the_piece_is_added_instead(repos, user, tray_s1, scan):
    stock_loose(repos, user, scan, ["L1"])
    loan = start(repos, user)
    loans.remove_line(repos, loan.lines[0], "破損")
    added = loans.add_loan_scan(repos, loan, scan("L1"))
    assert (added.source, loan.lines[0].confirmed_qty) == ("scan", 0)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 1}
    assert loose(repos) == {("A1", "L1"): 2}


def test_a_line_removed_after_it_was_confirmed_is_not_shipped(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["L1", "L2"])
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, scan("L1"))
    loans.remove_line(repos, loan.lines[0], "效期換貨")
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L2"): 1}
    assert loose(repos) == {("A1", "L1"): 1}


def test_a_loan_with_every_line_removed_ships_nothing_and_cannot_be_submitted(repos, user, tray_s1):
    loan = start(repos, user)
    loans.remove_line(repos, loan.lines[0], "其他")
    with pytest.raises(EmptyDocument):
        loans.submit_loan(repos, loan, user)
    assert loan.status == "draft"
    assert tray(repos, COMPANY, "S1") == {("A1", "L1"): 2}


def test_a_submitted_loan_cannot_have_lines_removed(repos, user, tray_s1):
    loan = start(repos, user)
    loans.submit_loan(repos, loan, user)
    with pytest.raises(AlreadySubmitted):
        loans.remove_line(repos, loan.lines[0], "破損")
    assert loan.lines[0].removed is False


def test_only_loan_lines_can_be_removed(repos, user, bound_item, scan):
    base = documents.create_baseline(repos, COMPANY, "S1", user)
    line = documents.add_line(repos, base, scan("L1"))
    with pytest.raises(InvalidInput):
        loans.remove_line(repos, line, "破損")


@pytest.fixture
def two_trays(repos, user, bound_item, scan):
    """S1 holds L1 x2, S2 holds L1 x1 and L5 x1, both in 冠亞暫存倉."""
    put_in_tray(repos, user, scan, ["L1", "L1"], tray_no="S1")
    put_in_tray(repos, user, scan, ["L1", "L5"], tray_no="S2")


def test_a_piece_borrowed_from_another_tray_leaves_that_tray_on_submit(repos, user, two_trays, scan):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, scan("L5"), source_tray="S2")
    assert (line.source, line.source_tray, line.lot) == ("scan", "S2", "L5")
    assert tray(repos, COMPANY, "S2") == {("A1", "L1"): 1, ("A1", "L5"): 1}  # nothing moves before submit
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 2, ("A1", "L5"): 1}
    assert tray(repos, COMPANY, "S2") == {("A1", "L1"): 1}
    assert loose(repos) == {}


def test_a_borrowed_piece_never_confirms_a_prefilled_line_of_the_same_lot(repos, user, two_trays, scan):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, scan("L1"), source_tray="S2")
    assert (line.source, line.source_tray) == ("scan", "S2")
    assert [(l.source, l.confirmed_qty) for l in loan.lines] == [("prefill", 0), ("scan", 0)]
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "林口長庚", "S1") == {("A1", "L1"): 3}
    assert tray(repos, COMPANY, "S2") == {("A1", "L5"): 1}


def test_the_source_tray_is_written_in_its_canonical_form_and_blank_means_loose_stock(repos, user, two_trays, scan):
    stock_loose(repos, user, scan, ["L7", "L8"])
    loan = start(repos, user)
    assert loans.add_loan_scan(repos, loan, scan("L5"), source_tray=" Ｓ２ ").source_tray == "S2"
    assert loans.add_loan_scan(repos, loan, scan("L7"), source_tray="   ").source_tray is None
    assert loans.add_loan_scan(repos, loan, scan("L8"), source_tray=None).source_tray is None


@pytest.mark.parametrize("bad", ["S1", " Ｓ１", "a\x00b", "a\tb", "S" * 51, "​", "a b"])
def test_a_source_tray_must_be_another_valid_tray_number(repos, user, two_trays, scan, bad):
    loan = start(repos, user)
    with pytest.raises(InvalidInput):
        loans.add_loan_scan(repos, loan, scan("L5"), source_tray=bad)
    assert [l.source for l in loan.lines] == ["prefill"]


def test_borrowing_from_a_tray_that_does_not_hold_the_lot_is_allowed_and_shows_as_a_negative(repos, user, two_trays, scan):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, scan("L6"), source_tray="S2")
    loans.submit_loan(repos, loan, user)
    assert tray(repos, COMPANY, "S2")[("A1", "L6")] == -1


def test_the_borrowing_rules_still_apply_to_a_borrowed_piece(repos, user, two_trays, scan):
    stock_loose(repos, user, scan, ["L9"], company="天誠倉")
    loan = start(repos, user)
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(repos, loan, scan("L9"), source_tray="S2")
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, scan("L5", exp="270601"), source_tray="S2", today=TODAY)
    assert [l.source for l in loan.lines] == ["prefill"]


def test_the_borrowed_quantity_can_be_changed_and_the_line_deleted_like_any_added_line(repos, user, two_trays, scan):
    loan = start(repos, user)
    keep = loans.add_loan_scan(repos, loan, scan("L5"), source_tray="S2")
    drop = loans.add_loan_scan(repos, loan, scan("L1"), source_tray="S2")
    documents.set_qty(repos, keep, 1)
    documents.delete_line(repos, drop)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, COMPANY, "S2") == {("A1", "L1"): 1}


def give_back(repos, user, loan, keep):
    """Stand-in for a return: of the loan's tray at the hospital, `keep` ({lot: qty}) goes back, the rest is consumed."""
    ret = documents.create_document(repos, "return", loan.to_wh, loan.from_wh, user, tray_no=loan.tray_no, loan_id=loan.id)
    specs = []
    for b in inventory.tray_content(repos, loan.to_wh, loan.tray_no):
        back = min(keep.get(b.lot, 0), b.qty)
        for qty, dest in ((back, (loan.from_wh, loan.tray_no)), (b.qty - back, ("已使用", None))):
            if qty:
                specs.append(inventory.MoveSpec(b.item_code, b.lot, b.mfg_date, b.exp_date, qty, (loan.to_wh, loan.tray_no), dest))
    inventory.post(repos, document=ret, specs=specs, user=user)


def short(repos, tray_no="S2", warehouse=COMPANY):
    return [(b.item_code, b.lot, b.qty) for b in loans.shortfall(repos, warehouse, tray_no)]


def test_a_tray_that_never_went_out_has_no_shortfall(repos, user, two_trays):
    assert short(repos, "S2") == []
    assert short(repos, "NEVER") == []


def test_a_tray_given_back_in_full_has_no_shortfall(repos, user, two_trays):
    out = start(repos, user, tray_no="S2")
    loans.submit_loan(repos, out, user)
    give_back(repos, user, out, {"L1": 1, "L5": 1})
    assert short(repos, "S2") == []


def test_a_piece_borrowed_for_another_loan_shows_up_as_missing_from_its_tray(repos, user, two_trays, scan):
    first = start(repos, user, tray_no="S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L1": 1, "L5": 1})
    second = start(repos, user)
    loans.add_loan_scan(repos, second, scan("L5"), source_tray="S2")
    loans.submit_loan(repos, second, user)
    assert short(repos, "S2") == [("A1", "L5", 1)]
    with pytest.raises(TrayAtHospital):
        start(repos, user, tray_no="S1")
    assert [(l.lot, l.qty) for l in start(repos, user, tray_no="S2").lines] == [("L1", 1)]  # what the tray holds now


def test_the_shortfall_counts_pieces_per_lot_against_what_the_last_loan_shipped(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["L1", "L1", "L1", "L2"], tray_no="S2")
    out = start(repos, user, tray_no="S2")
    loans.submit_loan(repos, out, user)
    give_back(repos, user, out, {"L1": 1, "L2": 1})
    assert short(repos, "S2") == [("A1", "L1", 2)]


def test_a_lot_with_more_pieces_than_the_last_loan_is_not_a_shortfall(repos, user, two_trays, scan):
    out = start(repos, user, tray_no="S2")
    loans.submit_loan(repos, out, user)
    give_back(repos, user, out, {"L1": 1, "L5": 1})
    stock = documents.create_baseline(repos, COMPANY, "S2", user)
    documents.add_line(repos, stock, scan("L1"))
    documents.submit_simple(repos, stock, user)
    assert short(repos, "S2") == []


def test_only_the_last_submitted_loan_counts_and_drafts_do_not(repos, user, two_trays):
    first = start(repos, user, tray_no="S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L1": 1})  # L5 was used
    assert short(repos, "S2") == [("A1", "L5", 1)]
    second = start(repos, user, tray_no="S2")  # a draft changes nothing
    assert short(repos, "S2") == [("A1", "L5", 1)]
    loans.submit_loan(repos, second, user)  # now the last loan shipped only L1
    give_back(repos, user, second, {"L1": 1})
    assert short(repos, "S2") == []


def test_lots_removed_from_the_last_loan_were_not_shipped_so_they_are_not_missing(repos, user, two_trays):
    out = start(repos, user, tray_no="S2")
    l5 = next(l for l in out.lines if l.lot == "L5")
    loans.remove_line(repos, l5, "破損")
    loans.submit_loan(repos, out, user)
    give_back(repos, user, out, {"L1": 1})
    assert short(repos, "S2") == []  # L5 sits in loose stock, it is not part of the tray's last shipment


def test_the_shortfall_looks_at_the_warehouse_it_is_asked_about(repos, user, two_trays):
    out = start(repos, user, tray_no="S2")
    loans.submit_loan(repos, out, user)
    assert short(repos, "S2", warehouse=OTHER) == []


def test_the_shortfall_is_shown_with_item_name_and_dates_of_what_was_shipped(repos, user, bound_item, scan):
    put_in_tray(repos, user, lambda lot: scan(lot, exp="280630"), ["L1"], tray_no="S2")
    out = start(repos, user, tray_no="S2")
    loans.submit_loan(repos, out, user)
    (row,) = loans.shortfall(repos, COMPANY, "S2")
    assert (row.item_name, row.lot, str(row.exp_date), row.qty) == ("脊椎螺釘", "L1", "2028-06-30", 1)
    assert loans.last_shipped_loan(repos, COMPANY, "S2") is out
    assert loans.last_shipped_loan(repos, COMPANY, "NEVER") is None
