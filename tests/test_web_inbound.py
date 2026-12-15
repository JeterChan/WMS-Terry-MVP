import re

import pytest

from app.services import documents, inventory
from app.services.catalog import EcRow, import_items

GTIN = "04719886972191"
LABEL = f"(01){GTIN}(11)260204(10)25M145"


def label(lot, gtin=GTIN):
    return f"(01){gtin}(10){lot}"


def create(client, from_wh="冠亞倉", to_wh=""):
    r = client.post("/inbound", data={"from_wh": from_wh, "to_wh": to_wh}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"]  # /inbound/<id>


def scan(client, path, raw):
    return client.post(f"{path}/scan", data={"raw": raw}, follow_redirects=False)


def stock(repos, warehouse="冠亞暫存倉"):
    return {(b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse)}


@pytest.fixture
def master(repos):
    import_items(repos, [EcRow("A1", "脊椎螺釘", "6.0x50", {}), EcRow("A2", "骨板", "", {})])


def line_id(repos, doc_id, index=0):
    return documents.get_document(repos, doc_id, "inbound").lines[index].id


# --------------------------------------------------------------------------- login


def test_inbound_pages_require_login(client):
    for r in (
        client.get("/inbound", follow_redirects=False),
        client.post("/inbound", data={"from_wh": "冠亞倉"}, follow_redirects=False),
        client.get("/inbound/1", follow_redirects=False),
        client.post("/inbound/1/scan", data={"raw": LABEL}, follow_redirects=False),
        client.post("/inbound/1/submit", follow_redirects=False),
        client.get("/warehouses", follow_redirects=False),
        client.get("/warehouses/冠亞暫存倉", follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_posts_need_a_same_origin_header(logged_in_client):
    r = logged_in_client.post(
        "/inbound", data={"from_wh": "冠亞倉"}, headers={"Origin": "http://evil.example"}
    )
    assert r.status_code == 403


# --------------------------------------------------------------------------- create


def test_inbound_index_offers_supplier_and_company_warehouses(logged_in_client):
    r = logged_in_client.get("/inbound")
    assert r.status_code == 200
    for name in ("冠亞倉", "天誠倉", "冠亞暫存倉", "天誠寄存倉"):
        assert name in r.text
    assert "林口長庚" not in r.text  # hospital warehouses are not offered


def test_creating_with_the_default_pairing_has_no_notice(logged_in_client, repos):
    path = create(logged_in_client, "天誠倉")
    page = logged_in_client.get(path).text
    assert "IN-0001" in page and "天誠倉" in page and "天誠寄存倉" in page
    assert "配對的倉庫不同" not in page


def test_choosing_another_company_warehouse_shows_and_keeps_a_notice(logged_in_client, repos):
    path = create(logged_in_client, "冠亞倉", "天誠寄存倉")
    assert "配對的倉庫不同" in logged_in_client.get(path).text
    doc = documents.get_document(repos, int(path.rsplit("/", 1)[1]), "inbound")
    assert doc.pairing_overridden and doc.to_wh == "天誠寄存倉"


def test_a_bad_warehouse_choice_is_refused_without_creating_a_document(logged_in_client, repos):
    r = logged_in_client.post("/inbound", data={"from_wh": "林口長庚", "to_wh": ""})
    assert r.status_code == 400
    assert documents.list_documents(repos, "inbound") == []
    r = logged_in_client.post("/inbound", data={"from_wh": "冠亞倉", "to_wh": "林口長庚"})
    assert r.status_code == 400
    assert documents.list_documents(repos, "inbound") == []


def test_numbers_count_up_and_the_index_lists_documents(logged_in_client):
    create(logged_in_client)
    create(logged_in_client)
    page = logged_in_client.get("/inbound").text
    assert "IN-0001" in page and "IN-0002" in page


def test_unknown_document_is_a_404_page(logged_in_client):
    assert logged_in_client.get("/inbound/999").status_code == 404
    assert logged_in_client.post("/inbound/999/submit").status_code == 404


# --------------------------------------------------------------------------- scanning


def test_scanning_a_bound_gtin_adds_one_piece_per_scan(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    assert scan(logged_in_client, path, label("L1")).status_code == 303
    scan(logged_in_client, path, label("L1"))
    page = logged_in_client.get(path).text
    assert page.count("L1") >= 2 and "A1" in page and "脊椎螺釘" in page


def test_scanner_output_with_prefix_and_newline_is_accepted(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    r = scan(logged_in_client, path, "]C1" + "0104719886972191" + "11260204" + "1025M145" + "\r\n")
    assert r.status_code == 303
    doc = documents.get_document(repos, int(path.rsplit("/", 1)[1]), "inbound")
    assert [(l.lot, str(l.mfg_date), l.qty) for l in doc.lines] == [("25M145", "2026-02-04", 1)]


def test_unreadable_scan_shows_an_error_and_adds_nothing(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    for raw in ("hello", "(99)x", "(10)ABC", "", "x" * 5000):
        r = scan(logged_in_client, path, raw)
        assert r.status_code == 400 and 'class="error"' in r.text
    assert documents.get_document(repos, int(path.rsplit("/", 1)[1]), "inbound").lines == []


def test_unbound_gtin_offers_search_binding_and_the_unregistered_option(logged_in_client, repos, master):
    path = create(logged_in_client)
    r = scan(logged_in_client, path, LABEL)
    assert r.status_code == 200
    assert GTIN in r.text and "25M145" in r.text
    assert f'action="{path}/bind"' in r.text and f'action="{path}/unregistered"' in r.text
    assert documents.get_document(repos, int(path.rsplit("/", 1)[1]), "inbound").lines == []


def test_binding_flow_search_bind_then_the_next_scan_is_recognised(logged_in_client, repos, master):
    path = create(logged_in_client)
    scan(logged_in_client, path, LABEL)
    found = logged_in_client.get(path, params={"pending": LABEL, "q": "骨板"}).text
    assert "A2" in found and "A1" not in found.split("品項主檔")[-1]

    r = logged_in_client.post(f"{path}/bind", data={"raw": LABEL, "item_code": "A2"}, follow_redirects=False)
    assert r.status_code == 303
    doc_id = int(path.rsplit("/", 1)[1])
    assert [(l.item_code, l.lot) for l in documents.get_document(repos, doc_id, "inbound").lines] == [("A2", "25M145")]

    assert scan(logged_in_client, path, label("L9")).status_code == 303  # recognised: no prompt this time
    assert len(documents.get_document(repos, doc_id, "inbound").lines) == 2

    logged_in_client.post(f"{path}/submit")
    assert stock(repos) == {("A2", "25M145"): 1, ("A2", "L9"): 1}


def test_binding_conflicts_are_refused_with_a_message(logged_in_client, repos, master, user):
    from app.services.catalog import bind_gtin

    bind_gtin(repos, "00000000000017", "A1", user)  # A1 already has a GTIN
    path = create(logged_in_client)
    r = logged_in_client.post(f"{path}/bind", data={"raw": LABEL, "item_code": "A1"})
    assert r.status_code == 409 and 'class="error"' in r.text
    assert repos.gtins.get(GTIN) is None


def test_binding_an_unknown_item_code_is_refused(logged_in_client, repos, master):
    path = create(logged_in_client)
    r = logged_in_client.post(f"{path}/bind", data={"raw": LABEL, "item_code": "NOPE"})
    assert r.status_code == 400 and 'class="error"' in r.text
    assert repos.gtins.get(GTIN) is None


def test_item_missing_from_the_master_needs_a_reason(logged_in_client, repos, master):
    path = create(logged_in_client)
    doc_id = int(path.rsplit("/", 1)[1])
    r = logged_in_client.post(f"{path}/unregistered", data={"raw": LABEL, "reason": "  "})
    assert r.status_code == 400 and 'class="error"' in r.text and f'action="{path}/unregistered"' in r.text
    assert documents.get_document(repos, doc_id, "inbound").lines == []

    r = logged_in_client.post(
        f"{path}/unregistered", data={"raw": LABEL, "reason": "新品尚未建檔"}, follow_redirects=False
    )
    assert r.status_code == 303
    page = logged_in_client.get(path).text
    assert "未建檔品項" in page and "新品尚未建檔" in page

    logged_in_client.post(f"{path}/submit")
    assert stock(repos) == {(f"UNREG-{GTIN}", "25M145"): 1}


# --------------------------------------------------------------------------- edit and submit


def test_quantity_edit_and_draft_line_deletion(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    doc_id = int(path.rsplit("/", 1)[1])
    scan(logged_in_client, path, label("L1"))
    scan(logged_in_client, path, label("L2"))
    first, second = line_id(repos, doc_id, 0), line_id(repos, doc_id, 1)

    assert logged_in_client.post(f"{path}/lines/{first}/qty", data={"qty": "6"}, follow_redirects=False).status_code == 303
    for bad in ("0", "-2", "abc", "", "1.5"):
        r = logged_in_client.post(f"{path}/lines/{first}/qty", data={"qty": bad})
        assert r.status_code == 400 and 'class="error"' in r.text
    assert logged_in_client.post(f"{path}/lines/{second}/delete", follow_redirects=False).status_code == 303

    logged_in_client.post(f"{path}/submit")
    assert stock(repos) == {("A1", "L1"): 6}


def test_lines_of_another_document_cannot_be_touched(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    other = create(logged_in_client)
    scan(logged_in_client, other, label("L1"))
    foreign = line_id(repos, int(other.rsplit("/", 1)[1]))
    assert logged_in_client.post(f"{path}/lines/{foreign}/qty", data={"qty": "9"}).status_code == 404
    assert logged_in_client.post(f"{path}/lines/{foreign}/delete").status_code == 404


def test_submit_locks_the_document_and_a_second_submit_is_refused(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    doc_id = int(path.rsplit("/", 1)[1])
    scan(logged_in_client, path, label("L1"))
    lid = line_id(repos, doc_id)

    assert logged_in_client.post(f"{path}/submit", follow_redirects=False).status_code == 303
    assert documents.get_document(repos, doc_id, "inbound").status == "submitted"

    again = logged_in_client.post(f"{path}/submit")  # double click / retry
    assert again.status_code == 409 and 'class="error"' in again.text
    assert stock(repos) == {("A1", "L1"): 1}  # not counted twice

    assert scan(logged_in_client, path, label("L2")).status_code == 409
    assert logged_in_client.post(f"{path}/lines/{lid}/qty", data={"qty": "5"}).status_code == 409
    assert logged_in_client.post(f"{path}/lines/{lid}/delete").status_code == 409
    assert stock(repos) == {("A1", "L1"): 1}

    page = logged_in_client.get(path).text  # a locked page offers no editing controls
    assert "已送出" in page and f'action="{path}/scan"' not in page and f'action="{path}/submit"' not in page


def test_an_empty_document_cannot_be_submitted(logged_in_client, repos):
    path = create(logged_in_client)
    r = logged_in_client.post(f"{path}/submit")
    assert r.status_code == 400 and 'class="error"' in r.text
    assert documents.get_document(repos, int(path.rsplit("/", 1)[1]), "inbound").status == "draft"


def test_output_is_escaped(logged_in_client, repos, master):
    path = create(logged_in_client)
    evil = f"(01){GTIN}(10)<script>alert`1`</script>"
    r = scan(logged_in_client, path, evil)
    assert "<script>alert`1`</script>" not in r.text and "&lt;script&gt;" in r.text
    logged_in_client.post(f"{path}/unregistered", data={"raw": evil, "reason": "<img src=x onerror=1>"})
    page = logged_in_client.get(path).text
    assert "<script>alert`1`</script>" not in page and "<img src=x" not in page


# --------------------------------------------------------------------------- warehouse content


def test_company_warehouse_page_lists_item_and_lot_quantities(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    for lot in ("L1", "L1", "L2"):
        scan(logged_in_client, path, label(lot))
    logged_in_client.post(f"{path}/submit")

    page = logged_in_client.get("/warehouses/冠亞暫存倉").text
    rows = re.findall(r"<tr>(.*?)</tr>", page, re.S)
    text = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r)).strip() for r in rows]
    assert any(t.startswith("A1 脊椎螺釘 L1") and t.endswith("2") for t in text)
    assert any(t.startswith("A1 脊椎螺釘 L2") and t.endswith("1") for t in text)
    assert "尚無庫存" in logged_in_client.get("/warehouses/天誠寄存倉").text


def test_warehouse_index_lists_company_warehouses_only(logged_in_client):
    page = logged_in_client.get("/warehouses").text
    assert "冠亞暫存倉" in page and "天誠寄存倉" in page and "林口長庚" not in page


def test_warehouse_page_404_for_unknown_or_non_company_warehouses(logged_in_client):
    assert logged_in_client.get("/warehouses/林口長庚").status_code == 404
    assert logged_in_client.get("/warehouses/不存在").status_code == 404


def test_negative_quantities_are_shown_not_hidden(logged_in_client, repos, bound_item, user):
    # Hand-post a movement out of the company warehouse that was never received.
    doc = documents.create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    inventory.post(
        repos,
        document=doc,
        specs=[inventory.MoveSpec("A1", "L1", None, None, 2, ("冠亞暫存倉", None), ("冠亞倉", None))],
        user=user,
    )
    repos.commit()
    assert "-2" in logged_in_client.get("/warehouses/冠亞暫存倉").text


def test_bind_on_a_submitted_document_is_refused_and_binds_nothing(logged_in_client, repos, bound_item, master):
    path = create(logged_in_client)
    scan(logged_in_client, path, label("L1"))
    logged_in_client.post(f"{path}/submit")
    r = logged_in_client.post(f"{path}/bind", data={"raw": label("L2", "00000000000017"), "item_code": "A2"})
    assert r.status_code == 409
    assert repos.gtins.get("00000000000017") is None


def test_control_characters_in_a_reason_are_a_400(logged_in_client, repos, master):
    path = create(logged_in_client)
    r = logged_in_client.post(f"{path}/unregistered", data={"raw": LABEL, "reason": "a\x00b"})
    assert r.status_code == 400 and "控制字元" in r.text
    assert documents.get_document(repos, int(path.rsplit("/", 1)[1]), "inbound").lines == []
