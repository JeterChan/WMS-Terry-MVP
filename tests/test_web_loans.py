import re
from urllib.parse import quote

import pytest

from app.services import documents, inventory, loans
from app.services.catalog import EcRow, import_items

GTIN = "04719886972191"
COMPANY = "冠亞暫存倉"


def label(lot, gtin=GTIN):
    return f"(01){gtin}(10){lot}"


def text_rows(page):
    rows = re.findall(r"<tr>(.*?)</tr>", page, re.S)
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r)).strip() for r in rows]


def doc_id(path):
    return int(path.rsplit("/", 1)[1])


def post(client, path, **data):
    return client.post(path, data=data, follow_redirects=False)


def fill(client, path, lots, gtin=GTIN):
    for lot in lots:
        assert post(client, f"{path}/scan", raw=label(lot, gtin)).status_code == 303


def make_tray(client, lots, tray_no="S1", company=COMPANY):
    path = post(client, "/baseline", to_wh=company, tray_no=tray_no).headers["location"]
    fill(client, path, lots)
    assert post(client, f"{path}/submit").status_code == 303


def stock_loose(client, lots):
    path = post(client, "/inbound", from_wh="冠亞倉", to_wh="").headers["location"]
    fill(client, path, lots)
    assert post(client, f"{path}/submit").status_code == 303


def open_loan(client, tray_no="S1", frm=COMPANY, to="林口長庚"):
    r = post(client, "/loans", from_wh=frm, to_wh=to, tray_no=tray_no)
    assert r.status_code == 303, r.text
    return r.headers["location"]


def tray(repos, warehouse, tray_no="S1"):
    return {(b.item_code, b.lot): b.qty for b in inventory.tray_content(repos, warehouse, tray_no)}


@pytest.fixture
def tray_s1(logged_in_client, repos, bound_item):
    make_tray(logged_in_client, ["L1", "L1"])


def test_loan_pages_require_login(client):
    for r in (
        client.get("/loans", follow_redirects=False),
        client.post("/loans", data={"from_wh": COMPANY, "to_wh": "林口長庚", "tray_no": "S1"}, follow_redirects=False),
        client.get("/loans/1", follow_redirects=False),
        client.post("/loans/1/scan", data={"raw": label("L1")}, follow_redirects=False),
        client.post("/loans/1/bind", data={"raw": label("L1"), "item_code": "A1"}, follow_redirects=False),
        client.post("/loans/1/unregistered", data={"raw": label("L1"), "reason": "x"}, follow_redirects=False),
        client.post("/loans/1/lines/1/qty", data={"qty": "1"}, follow_redirects=False),
        client.post("/loans/1/lines/1/delete", follow_redirects=False),
        client.post("/loans/1/submit", follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_loan_posts_need_a_same_origin_header(logged_in_client):
    r = logged_in_client.post(
        "/loans", data={"from_wh": COMPANY, "to_wh": "林口長庚", "tray_no": "S1"}, headers={"Origin": "http://evil.example"}
    )
    assert r.status_code == 403


def test_the_loan_form_offers_company_sources_and_hospital_destinations(logged_in_client):
    page = logged_in_client.get("/loans").text
    assert 'name="from_wh"' in page and 'name="to_wh"' in page and 'name="tray_no"' in page
    from_part, to_part = page.split('name="to_wh"')
    assert "冠亞暫存倉" in from_part and "天誠寄存倉" in from_part and "林口長庚" not in from_part
    assert all(h in to_part for h in ("林口長庚", "台北長庚", "基隆長庚"))
    assert "目前沒有尚未退回的借出單" in page and "沒有進行中的借出單" in page


def test_the_loan_flow_prefill_rescan_addition_submit(logged_in_client, repos, tray_s1):
    stock_loose(logged_in_client, ["L3", "L4"])
    path = open_loan(logged_in_client)
    assert doc_id(path) == documents.list_documents(repos, "loan")[0].id
    page = logged_in_client.get(path).text
    assert "OUT-0001" in page and "草稿" in page and "冠亞暫存倉 → 林口長庚" in page and "S1" in page
    assert any(r.startswith("A1 脊椎螺釘 L1") and "帶入" in r and "0 / 2" in r for r in text_rows(page))

    assert post(logged_in_client, f"{path}/scan", raw=label("L1")).status_code == 303
    page = logged_in_client.get(path).text
    assert any("L1" in r and "帶入" in r and "1 / 2" in r for r in text_rows(page))
    assert len(documents.get_document(repos, doc_id(path), "loan").lines) == 1  # no extra piece

    assert post(logged_in_client, f"{path}/scan", raw=label("L3")).status_code == 303
    rows = text_rows(logged_in_client.get(path).text)
    assert any("L3" in r and "補入" in r for r in rows)

    assert tray(repos, "林口長庚") == {}  # nothing before submit
    assert post(logged_in_client, f"{path}/submit").status_code == 303
    assert documents.get_document(repos, doc_id(path), "loan").status == "submitted"
    assert tray(repos, "林口長庚") == {("A1", "L1"): 2, ("A1", "L3"): 1}
    assert tray(repos, COMPANY) == {}
    assert {(b.lot): b.qty for b in inventory.content(repos, COMPANY, None)} == {"L4": 1}

    done = logged_in_client.get(path).text
    assert "已送出" in done and f'action="{path}/scan"' not in done and f'action="{path}/submit"' not in done
    link = re.search(r'href="(/warehouses/[^"]*/trays/[^"]*)"', done).group(1)
    assert quote("林口長庚", safe="") in link
    hospital_page = logged_in_client.get(link)
    assert hospital_page.status_code == 200
    assert any(r.startswith("A1 脊椎螺釘 L1") and r.endswith("2") for r in text_rows(hospital_page.text))
    assert f'href="/warehouses/{quote("林口長庚")}"' not in hospital_page.text  # hospitals have no warehouse page


def test_the_loan_list_shows_loans_not_yet_returned_and_drafts_apart(logged_in_client, repos, tray_s1):
    make_tray(logged_in_client, ["L5"], tray_no="S2")
    shipped = open_loan(logged_in_client, "S1")
    open_loan(logged_in_client, "S2", to="台北長庚")
    post(logged_in_client, f"{shipped}/submit")
    page = logged_in_client.get("/loans").text
    open_part, draft_part = page.split("草稿")[0], page.split("草稿", 1)[1]
    assert "OUT-0001" in open_part and "林口長庚" in open_part and "OUT-0002" not in open_part
    assert "OUT-0002" in draft_part and "OUT-0001" not in draft_part


def test_a_tray_at_a_hospital_cannot_be_loaned_and_the_message_names_it(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    post(logged_in_client, f"{path}/submit")
    r = post(logged_in_client, "/loans", from_wh=COMPANY, to_wh="台北長庚", tray_no="S1")
    assert r.status_code == 409
    assert "出貨盤 S1 目前在 林口長庚" in r.text and 'class="error"' in r.text
    assert len(documents.list_documents(repos, "loan")) == 1


def test_a_second_submit_is_refused_and_nothing_moves_twice(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    assert post(logged_in_client, f"{path}/submit").status_code == 303
    r = post(logged_in_client, f"{path}/submit")
    assert r.status_code == 409 and "已送出" in r.text
    assert tray(repos, "林口長庚") == {("A1", "L1"): 2}


def test_a_submitted_loan_is_locked_for_scans_and_edits(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    line = documents.get_document(repos, doc_id(path), "loan").lines[0].id
    post(logged_in_client, f"{path}/submit")
    assert post(logged_in_client, f"{path}/scan", raw=label("L1")).status_code == 409
    assert post(logged_in_client, f"{path}/scan", raw=label("L9")).status_code == 409
    assert post(logged_in_client, f"{path}/lines/{line}/qty", qty="1").status_code == 409
    assert post(logged_in_client, f"{path}/lines/{line}/delete").status_code == 409
    assert [(l.qty, l.confirmed_qty) for l in documents.get_document(repos, doc_id(path), "loan").lines] == [(2, 0)]


def test_prefilled_lines_have_no_edit_or_delete_controls_and_the_server_refuses_them_too(logged_in_client, repos, tray_s1):
    stock_loose(logged_in_client, ["L3"])
    path = open_loan(logged_in_client)
    post(logged_in_client, f"{path}/scan", raw=label("L3"))
    lines = documents.get_document(repos, doc_id(path), "loan").lines
    prefill, added = lines
    page = logged_in_client.get(path).text
    assert f"{path}/lines/{prefill.id}/qty" not in page and f"{path}/lines/{prefill.id}/delete" not in page
    assert f"{path}/lines/{added.id}/qty" in page and f"{path}/lines/{added.id}/delete" in page
    assert post(logged_in_client, f"{path}/lines/{prefill.id}/qty", qty="1").status_code == 400
    assert post(logged_in_client, f"{path}/lines/{prefill.id}/delete").status_code == 400
    assert post(logged_in_client, f"{path}/lines/{added.id}/qty", qty="3").status_code == 303
    assert post(logged_in_client, f"{path}/lines/{added.id}/delete").status_code == 303


def test_an_empty_loan_cannot_be_submitted(logged_in_client, repos, bound_item):
    path = open_loan(logged_in_client, "NEWTRAY")
    r = post(logged_in_client, f"{path}/submit")
    assert r.status_code == 400 and 'class="error"' in r.text
    assert documents.get_document(repos, doc_id(path), "loan").status == "draft"


def test_binding_an_unknown_gtin_and_unlisted_items_work_on_a_loan(logged_in_client, repos, tray_s1):
    import_items(repos, [EcRow("B2", "骨板", "", {})])
    path = open_loan(logged_in_client)
    other = "09876543210982"
    r = post(logged_in_client, f"{path}/scan", raw=label("M1", other))
    assert r.status_code == 200 and f'action="{path}/bind"' in r.text
    assert post(logged_in_client, f"{path}/bind", raw=label("M1", other), item_code="B2").status_code == 303
    unlisted = "00000000000017"
    assert post(logged_in_client, f"{path}/unregistered", raw=label("U1", unlisted), reason="").status_code == 400
    assert post(logged_in_client, f"{path}/unregistered", raw=label("U1", unlisted), reason="新品").status_code == 303
    post(logged_in_client, f"{path}/submit")
    assert tray(repos, "林口長庚") == {("A1", "L1"): 2, ("B2", "M1"): 1, (f"UNREG-{unlisted}", "U1"): 1}


def test_bad_loan_forms_are_refused_without_creating_a_document(logged_in_client, repos, tray_s1):
    for data in (
        {"from_wh": COMPANY, "to_wh": "林口長庚", "tray_no": ""},
        {"from_wh": COMPANY, "to_wh": "林口長庚", "tray_no": "a\x00b"},
        {"from_wh": COMPANY, "to_wh": "林口長庚", "tray_no": "S" * 51},
        {"from_wh": "冠亞倉", "to_wh": "林口長庚", "tray_no": "S1"},
        {"from_wh": COMPANY, "to_wh": "天誠寄存倉", "tray_no": "S1"},
        {"from_wh": COMPANY, "to_wh": "", "tray_no": "S1"},
        {},
    ):
        r = logged_in_client.post("/loans", data=data)
        assert r.status_code == 400 and 'class="error"' in r.text, data
    assert documents.list_documents(repos, "loan") == []


def test_a_bad_scan_is_refused_with_a_message(logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    r = post(logged_in_client, f"{path}/scan", raw="hello")
    assert r.status_code == 400 and 'class="error"' in r.text


def test_loans_are_not_reachable_as_other_kinds_and_back(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    assert logged_in_client.get(path.replace("/loans/", "/inbound/")).status_code == 404
    assert logged_in_client.get(path.replace("/loans/", "/baseline/")).status_code == 404
    inbound = post(logged_in_client, "/inbound", from_wh="冠亞倉", to_wh="").headers["location"]
    assert logged_in_client.get(inbound.replace("/inbound/", "/loans/")).status_code == 404
    assert post(logged_in_client, inbound.replace("/inbound/", "/loans/") + "/submit").status_code == 404


def test_loan_pages_escape_what_they_show(logged_in_client, repos, bound_item):
    make_tray(logged_in_client, ["<i>L</i>"], tray_no="<b>X</b>")
    path = open_loan(logged_in_client, "<b>X</b>")
    page = logged_in_client.get(path).text
    assert "<b>X</b>" not in page and "&lt;b&gt;X&lt;/b&gt;" in page and "<i>L</i>" not in page
    post(logged_in_client, f"{path}/submit")
    r = post(logged_in_client, "/loans", from_wh=COMPANY, to_wh="台北長庚", tray_no="<b>X</b>")
    assert "<b>X</b>" not in r.text and "&lt;b&gt;X&lt;/b&gt;" in r.text
    assert "<b>X</b>" not in logged_in_client.get("/loans").text


def test_the_tray_number_is_normalised_on_the_loan_form(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client, "Ｓ１")
    assert documents.get_document(repos, doc_id(path), "loan").tray_no == "S1"
    assert "出貨盤 S1" in logged_in_client.get(path).text


# --- #7 loan rules -------------------------------------------------------------------------------

EXPIRED = "200101"  # always before today plus one year
FAR = "490101"  # always more than a year away


def lot_label(lot, exp=None, gtin=GTIN):
    return f"(01){gtin}(10){lot}" + (f"(17){exp}" if exp else "")


def loan_lines(repos, path):
    return documents.get_document(repos, doc_id(path), "loan").lines


def test_a_piece_expiring_within_a_year_asks_for_a_reason_before_it_is_added(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    r = post(logged_in_client, f"{path}/scan", raw=lot_label("L3", EXPIRED))
    assert r.status_code == 400 and "效期剩不到一年，請填原因" in r.text
    assert f'action="{path}/scan"' in r.text and 'name="expiry_reason"' in r.text
    assert [l.lot for l in loan_lines(repos, path)] == ["L1"]
    r = post(logged_in_client, f"{path}/scan", raw=lot_label("L3", EXPIRED), expiry_reason="  醫師指定 ")
    assert r.status_code == 303
    added = loan_lines(repos, path)[1]
    assert (added.lot, added.expiry_reason) == ("L3", "醫師指定")
    assert "醫師指定" in logged_in_client.get(path).text


def test_a_piece_with_a_long_shelf_life_is_added_without_asking(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    assert post(logged_in_client, f"{path}/scan", raw=lot_label("L3", FAR)).status_code == 303
    assert post(logged_in_client, f"{path}/scan", raw=lot_label("L4")).status_code == 303
    assert [l.expiry_reason for l in loan_lines(repos, path)] == [None, None, None]


def test_the_expiry_prompt_keeps_the_borrowing_tray_and_escapes_everything_it_echoes(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    r = post(logged_in_client, f"{path}/scan", raw=lot_label("L3", EXPIRED), source_tray='S"><b>2')
    assert r.status_code == 400 and "<b>2" not in r.text and "&lt;b&gt;2" in r.text
    r = post(logged_in_client, f"{path}/scan", raw=lot_label("L3", EXPIRED), source_tray="S2")
    assert 'name="source_tray" value="S2"' in r.text


@pytest.mark.parametrize("bad", ["a\x00b", "x" * 501])
def test_a_bad_expiry_reason_is_refused(logged_in_client, repos, tray_s1, bad):
    path = open_loan(logged_in_client)
    r = post(logged_in_client, f"{path}/scan", raw=lot_label("L3", EXPIRED), expiry_reason=bad)
    assert r.status_code == 400
    assert [l.lot for l in loan_lines(repos, path)] == ["L1"]


def test_an_unlisted_near_expiry_piece_goes_through_both_reasons(logged_in_client, repos, tray_s1):
    unlisted = "00000000000017"
    path = open_loan(logged_in_client)
    r = post(logged_in_client, f"{path}/unregistered", raw=lot_label("U1", EXPIRED, unlisted), reason="新品")
    assert r.status_code == 400 and "效期剩不到一年，請填原因" in r.text
    assert f'action="{path}/unregistered"' in r.text and 'name="reason" value="新品"' in r.text
    r = post(
        logged_in_client, f"{path}/unregistered", raw=lot_label("U1", EXPIRED, unlisted), reason="新品", expiry_reason="急件"
    )
    assert r.status_code == 303
    added = loan_lines(repos, path)[1]
    assert (added.reason, added.expiry_reason) == ("新品", "急件")


def test_binding_a_near_expiry_piece_then_asks_for_the_reason(logged_in_client, repos, tray_s1):
    import_items(repos, [EcRow("B2", "骨板", "", {})])
    other = "09876543210982"
    path = open_loan(logged_in_client)
    raw = lot_label("M1", EXPIRED, other)
    r = post(logged_in_client, f"{path}/bind", raw=raw, item_code="B2")
    assert r.status_code == 400 and "效期剩不到一年，請填原因" in r.text and f'action="{path}/scan"' in r.text
    assert post(logged_in_client, f"{path}/scan", raw=raw, expiry_reason="急件").status_code == 303
    assert loan_lines(repos, path)[1].expiry_reason == "急件"


def test_a_piece_held_only_by_the_other_company_warehouse_is_refused_with_its_location(logged_in_client, repos, tray_s1):
    stock = post(logged_in_client, "/inbound", from_wh="天誠倉", to_wh="").headers["location"]
    fill(logged_in_client, stock, ["L9"])
    post(logged_in_client, f"{stock}/submit")
    path = open_loan(logged_in_client)
    r = post(logged_in_client, f"{path}/scan", raw=label("L9"))
    assert r.status_code == 409 and "此材料不在 冠亞暫存倉" in r.text and 'class="error"' in r.text
    assert [l.lot for l in loan_lines(repos, path)] == ["L1"]


def test_remove_a_prefilled_line_with_a_reason_and_it_stays_loose(logged_in_client, repos, bound_item):
    make_tray(logged_in_client, ["L1", "L2"])
    path = open_loan(logged_in_client)
    l1, l2 = loan_lines(repos, path)
    page = logged_in_client.get(path).text
    assert f'action="{path}/lines/{l1.id}/remove"' in page and f'action="{path}/lines/{l2.id}/remove"' in page
    assert all(f'<option value="{r}"' in page for r in ("效期換貨", "破損", "挪到其他出貨盤", "其他"))
    assert post(logged_in_client, f"{path}/lines/{l1.id}/remove", reason="破損").status_code == 303
    page = logged_in_client.get(path).text
    assert f'action="{path}/lines/{l1.id}/remove"' not in page and "已移出" in page and "破損" in page
    assert post(logged_in_client, f"{path}/submit").status_code == 303
    assert tray(repos, "林口長庚") == {("A1", "L2"): 1}
    assert {b.lot: b.qty for b in inventory.content(repos, COMPANY, None)} == {"L1": 1}


@pytest.mark.parametrize("bad", ["", "壞掉", "破損 ", "a\x00b"])
def test_an_unknown_remove_reason_is_refused(logged_in_client, repos, tray_s1, bad):
    path = open_loan(logged_in_client)
    line = loan_lines(repos, path)[0]
    r = post(logged_in_client, f"{path}/lines/{line.id}/remove", reason=bad)
    assert r.status_code == 400 and 'class="error"' in r.text
    assert loan_lines(repos, path)[0].removed is False


def test_remove_is_refused_on_added_lines_submitted_loans_and_foreign_lines(logged_in_client, repos, tray_s1):
    stock_loose(logged_in_client, ["L3"])
    path = open_loan(logged_in_client)
    post(logged_in_client, f"{path}/scan", raw=label("L3"))
    prefill, added = loan_lines(repos, path)
    assert post(logged_in_client, f"{path}/lines/{added.id}/remove", reason="破損").status_code == 400
    assert f"/lines/{added.id}/remove" not in logged_in_client.get(path).text
    assert post(logged_in_client, f"{path}/lines/999999/remove", reason="破損").status_code == 400
    assert post(logged_in_client, f"{path}/lines/0/remove", reason="破損").status_code == 422
    post(logged_in_client, f"{path}/submit")
    assert post(logged_in_client, f"{path}/lines/{prefill.id}/remove", reason="破損").status_code == 409
    assert f"/remove" not in logged_in_client.get(path).text


def test_removing_every_line_leaves_a_loan_that_cannot_be_submitted(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    post(logged_in_client, f"{path}/lines/{loan_lines(repos, path)[0].id}/remove", reason="其他")
    r = post(logged_in_client, f"{path}/submit")
    assert r.status_code == 400 and 'class="error"' in r.text


def test_borrow_from_another_tray_by_naming_the_source_tray_on_the_scan(logged_in_client, repos, tray_s1):
    make_tray(logged_in_client, ["L5"], tray_no="S2")
    path = open_loan(logged_in_client)
    page = logged_in_client.get(path).text
    assert 'name="source_tray"' in page
    assert post(logged_in_client, f"{path}/scan", raw=label("L5"), source_tray="S2").status_code == 303
    assert any("L5" in r and "S2" in r for r in text_rows(logged_in_client.get(path).text))
    assert post(logged_in_client, f"{path}/submit").status_code == 303
    assert tray(repos, "林口長庚") == {("A1", "L1"): 2, ("A1", "L5"): 1}
    assert tray(repos, COMPANY, "S2") == {}


@pytest.mark.parametrize("bad", ["S1", "a\x00b", "S" * 51])
def test_a_bad_source_tray_is_refused_and_keeps_the_scan_page(logged_in_client, repos, tray_s1, bad):
    path = open_loan(logged_in_client)
    r = post(logged_in_client, f"{path}/scan", raw=label("L5"), source_tray=bad)
    assert r.status_code == 400 and 'class="error"' in r.text
    assert [l.lot for l in loan_lines(repos, path)] == ["L1"]


def test_inbound_and_baseline_pages_have_no_loan_only_fields_and_refuse_them(logged_in_client, repos, bound_item):
    inbound = post(logged_in_client, "/inbound", from_wh="冠亞倉", to_wh="").headers["location"]
    base = post(logged_in_client, "/baseline", to_wh=COMPANY, tray_no="S1").headers["location"]
    for path in (inbound, base):
        page = logged_in_client.get(path).text
        assert 'name="source_tray"' not in page and "移出此件" not in page
        assert post(logged_in_client, f"{path}/scan", raw=label("L1"), source_tray="S2").status_code == 400
        assert post(logged_in_client, f"{path}/scan", raw=lot_label("L1", EXPIRED), expiry_reason="x").status_code == 400
        assert post(logged_in_client, f"{path}/scan", raw=label("L1")).status_code == 303


def test_the_loan_page_lists_what_the_tray_lacks_compared_with_its_last_shipment(logged_in_client, repos, tray_s1):
    make_tray(logged_in_client, ["L5", "L6"], tray_no="S2")
    first = open_loan(logged_in_client, "S2")
    post(logged_in_client, f"{first}/submit")
    stand_in_return(repos, doc_id(first), keep={"L5": 1})
    page = logged_in_client.get(open_loan(logged_in_client, "S2")).text
    assert "比上次出貨" in page and "OUT-0001" in page
    assert any(r.startswith("A1 脊椎螺釘 L6") and r.endswith("1") for r in text_rows(page))
    assert not any(r.startswith("A1 脊椎螺釘 L5") and "比上次" in r for r in text_rows(page))
    assert "比上次出貨" not in logged_in_client.get(open_loan(logged_in_client, "S1")).text  # S1 never shipped


def test_a_tray_missing_nothing_shows_no_shortfall_block(logged_in_client, repos, tray_s1):
    assert "比上次出貨" not in logged_in_client.get(open_loan(logged_in_client)).text


def test_a_submitted_loan_page_does_not_show_the_shortfall(logged_in_client, repos, tray_s1):
    make_tray(logged_in_client, ["L5", "L6"], tray_no="S2")
    first = open_loan(logged_in_client, "S2")
    post(logged_in_client, f"{first}/submit")
    stand_in_return(repos, doc_id(first), keep={"L5": 1})
    second = open_loan(logged_in_client, "S2")
    post(logged_in_client, f"{second}/submit")
    assert "比上次出貨" not in logged_in_client.get(second).text


def test_the_remove_route_needs_login(client):
    r = client.post("/loans/1/lines/1/remove", data={"reason": "破損"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_the_remove_route_needs_a_same_origin_header(logged_in_client, repos, tray_s1):
    path = open_loan(logged_in_client)
    line = loan_lines(repos, path)[0]
    r = logged_in_client.post(f"{path}/lines/{line.id}/remove", data={"reason": "破損"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403 and loan_lines(repos, path)[0].removed is False


def stand_in_return(repos, loan_id, keep):
    """Hospital tray back to the company warehouse: `keep` ({lot: qty}) returns, the rest is consumed."""
    loan = documents.get_document(repos, loan_id, "loan")
    ret = documents.create_document(repos, "return", loan.to_wh, loan.from_wh, loan_user(repos), tray_no=loan.tray_no, loan_id=loan.id)
    specs = []
    for b in inventory.tray_content(repos, loan.to_wh, loan.tray_no):
        back = min(keep.get(b.lot, 0), b.qty)
        for qty, dest in ((back, (loan.from_wh, loan.tray_no)), (b.qty - back, ("已使用", None))):
            if qty:
                specs.append(inventory.MoveSpec(b.item_code, b.lot, b.mfg_date, b.exp_date, qty, (loan.to_wh, loan.tray_no), dest))
    inventory.post(repos, document=ret, specs=specs, user=loan_user(repos))


def loan_user(repos):
    return repos.users.get_by_username("alice")


def test_the_source_tray_survives_the_bind_panel_its_search_and_the_expiry_prompt_after_binding(logged_in_client, repos, tray_s1):
    make_tray(logged_in_client, ["L5"], tray_no="S2")
    import_items(repos, [EcRow("B2", "骨板", "", {})])
    other = "09876543210982"
    path = open_loan(logged_in_client)
    raw = lot_label("M1", EXPIRED, other)
    r = post(logged_in_client, f"{path}/scan", raw=raw, source_tray="S2")
    assert r.status_code == 200 and r.text.count('name="source_tray" value="S2"') >= 3  # search, unregistered, scan form
    searched = logged_in_client.get(path, params={"pending": raw, "q": "骨板", "source_tray": "S2"})
    assert 'name="item_code" value="B2"' in searched.text
    assert searched.text.count('name="source_tray" value="S2"') >= 3  # search, bind button, unregistered, scan form
    r = post(logged_in_client, f"{path}/bind", raw=raw, item_code="B2", source_tray="S2")
    assert r.status_code == 400 and "效期剩不到一年，請填原因" in r.text
    assert 'type="hidden" name="source_tray" value="S2"' in r.text
    assert post(logged_in_client, f"{path}/scan", raw=raw, source_tray="S2", expiry_reason="急件").status_code == 303
    assert loan_lines(repos, path)[1].source_tray == "S2"
