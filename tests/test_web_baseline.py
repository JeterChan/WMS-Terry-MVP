import re

import pytest

from app.services import documents, inventory
from app.services.catalog import EcRow, import_items

GTIN = "04719886972191"


def label(lot, gtin=GTIN):
    return f"(01){gtin}(10){lot}"


def create(client, to_wh="冠亞暫存倉", tray_no="S1"):
    r = client.post("/baseline", data={"to_wh": to_wh, "tray_no": tray_no}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"]  # /baseline/<id>


def doc_id(path):
    return int(path.rsplit("/", 1)[1])


def scan(client, path, raw):
    return client.post(f"{path}/scan", data={"raw": raw}, follow_redirects=False)


def tray(repos, tray_no="S1", warehouse="冠亞暫存倉"):
    return {(b.item_code, b.lot): b.qty for b in inventory.tray_content(repos, warehouse, tray_no)}


@pytest.fixture
def master(repos):
    import_items(repos, [EcRow("A1", "脊椎螺釘", "6.0x50", {}), EcRow("A2", "骨板", "", {})])


def text_rows(page):
    rows = re.findall(r"<tr>(.*?)</tr>", page, re.S)
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r)).strip() for r in rows]


def test_baseline_and_tray_pages_require_login(client):
    for r in (
        client.get("/baseline", follow_redirects=False),
        client.post("/baseline", data={"to_wh": "冠亞暫存倉", "tray_no": "S1"}, follow_redirects=False),
        client.get("/baseline/1", follow_redirects=False),
        client.post("/baseline/1/scan", data={"raw": label("L1")}, follow_redirects=False),
        client.post("/baseline/1/submit", follow_redirects=False),
        client.get("/trays", follow_redirects=False),
        client.get("/warehouses/冠亞暫存倉/trays/S1", follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_baseline_posts_need_a_same_origin_header(logged_in_client):
    r = logged_in_client.post(
        "/baseline", data={"to_wh": "冠亞暫存倉", "tray_no": "S1"}, headers={"Origin": "http://evil.example"}
    )
    assert r.status_code == 403


def test_baseline_index_offers_company_warehouses_and_a_tray_number_field(logged_in_client):
    page = logged_in_client.get("/baseline").text
    assert "冠亞暫存倉" in page and "天誠寄存倉" in page and 'name="tray_no"' in page
    assert "林口長庚" not in page and "冠亞倉" not in page.replace("冠亞暫存倉", "")


def test_baseline_flow_scan_edit_submit_and_the_tray_page(logged_in_client, repos, bound_item):
    path = create(logged_in_client, "冠亞暫存倉", "S1")
    page = logged_in_client.get(path).text
    assert "BASE-0001" in page and "S1" in page and "期初" in page
    assert scan(logged_in_client, path, label("L1")).status_code == 303
    scan(logged_in_client, path, label("L1"))
    scan(logged_in_client, path, label("L2"))
    lid = documents.get_document(repos, doc_id(path), "baseline").lines[2].id
    assert logged_in_client.post(f"{path}/lines/{lid}/delete", follow_redirects=False).status_code == 303
    first = documents.get_document(repos, doc_id(path), "baseline").lines[0].id
    logged_in_client.post(f"{path}/lines/{first}/qty", data={"qty": "4"})
    assert tray(repos) == {}  # nothing before submit

    assert logged_in_client.post(f"{path}/submit", follow_redirects=False).status_code == 303
    assert documents.get_document(repos, doc_id(path), "baseline").status == "submitted"
    assert tray(repos) == {("A1", "L1"): 5}

    page = logged_in_client.get("/warehouses/冠亞暫存倉/trays/S1").text
    assert any(t.startswith("A1 脊椎螺釘 L1") and t.endswith("5") for t in text_rows(page))


def test_baseline_submit_locks_the_document(logged_in_client, repos, bound_item):
    path = create(logged_in_client)
    scan(logged_in_client, path, label("L1"))
    lid = documents.get_document(repos, doc_id(path), "baseline").lines[0].id
    logged_in_client.post(f"{path}/submit")
    assert logged_in_client.post(f"{path}/submit").status_code == 409
    assert scan(logged_in_client, path, label("L2")).status_code == 409
    assert logged_in_client.post(f"{path}/lines/{lid}/qty", data={"qty": "5"}).status_code == 409
    assert logged_in_client.post(f"{path}/lines/{lid}/delete").status_code == 409
    assert tray(repos) == {("A1", "L1"): 1}
    page = logged_in_client.get(path).text
    assert "已送出" in page and f'action="{path}/scan"' not in page and f'action="{path}/submit"' not in page


def test_an_empty_baseline_cannot_be_submitted(logged_in_client, repos):
    path = create(logged_in_client)
    r = logged_in_client.post(f"{path}/submit")
    assert r.status_code == 400 and 'class="error"' in r.text
    assert documents.get_document(repos, doc_id(path), "baseline").status == "draft"


def test_binding_and_unregistered_items_work_on_a_baseline(logged_in_client, repos, master):
    path = create(logged_in_client)
    r = scan(logged_in_client, path, label("L1"))
    assert r.status_code == 200 and f'action="{path}/bind"' in r.text and f'action="{path}/unregistered"' in r.text
    assert logged_in_client.post(f"{path}/bind", data={"raw": label("L1"), "item_code": "A1"}, follow_redirects=False).status_code == 303
    r = logged_in_client.post(f"{path}/unregistered", data={"raw": label("L2", "00000000000017"), "reason": ""})
    assert r.status_code == 400
    r = logged_in_client.post(
        f"{path}/unregistered", data={"raw": label("L2", "00000000000017"), "reason": "新品"}, follow_redirects=False
    )
    assert r.status_code == 303
    logged_in_client.post(f"{path}/submit")
    assert tray(repos) == {("A1", "L1"): 1, ("UNREG-00000000000017", "L2"): 1}


def test_bad_baseline_forms_are_refused_without_creating_a_document(logged_in_client, repos):
    for data in (
        {"to_wh": "冠亞暫存倉", "tray_no": ""},
        {"to_wh": "冠亞暫存倉", "tray_no": "   "},
        {"to_wh": "冠亞暫存倉", "tray_no": "a\x00b"},
        {"to_wh": "冠亞暫存倉", "tray_no": "S" * 51},
        {"to_wh": "林口長庚", "tray_no": "S1"},
        {"to_wh": "冠亞倉", "tray_no": "S1"},
        {"to_wh": "", "tray_no": "S1"},
    ):
        r = logged_in_client.post("/baseline", data=data)
        assert r.status_code == 400 and 'class="error"' in r.text, data
    assert documents.list_documents(repos, "baseline") == []


def test_baseline_numbers_count_up_and_the_index_lists_them(logged_in_client):
    create(logged_in_client, tray_no="S1")
    create(logged_in_client, tray_no="S2")
    page = logged_in_client.get("/baseline").text
    assert "BASE-0001" in page and "BASE-0002" in page and "S1" in page and "S2" in page


def test_an_inbound_document_is_not_reachable_as_a_baseline_and_back(logged_in_client, repos):
    r = logged_in_client.post("/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False)
    inbound = r.headers["location"]
    assert logged_in_client.get(inbound.replace("/inbound/", "/baseline/")).status_code == 404
    baseline = create(logged_in_client)
    assert logged_in_client.get(baseline.replace("/baseline/", "/inbound/")).status_code == 404
    assert logged_in_client.post(baseline.replace("/baseline/", "/inbound/") + "/submit").status_code == 404


def test_baseline_output_is_escaped(logged_in_client, repos, master):
    path = create(logged_in_client, tray_no="<b>X</b>")
    page = logged_in_client.get(path).text
    assert "<b>X</b>" not in page and "&lt;b&gt;X&lt;/b&gt;" in page
    evil = f"(01){GTIN}(10)<script>alert`1`</script>"
    assert "<script>alert`1`</script>" not in scan(logged_in_client, path, evil).text
    assert "<b>X</b>" not in logged_in_client.get("/trays").text


def test_the_tray_page_does_not_mix_in_loose_stock(logged_in_client, repos, bound_item):
    r = logged_in_client.post("/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False)
    inbound = r.headers["location"]
    scan(logged_in_client, inbound, label("LOOSE"))
    logged_in_client.post(f"{inbound}/submit")
    path = create(logged_in_client)
    scan(logged_in_client, path, label("L1"))
    logged_in_client.post(f"{path}/submit")
    tray_page = logged_in_client.get("/warehouses/冠亞暫存倉/trays/S1").text
    assert "L1" in tray_page and "LOOSE" not in tray_page
    assert "LOOSE" in logged_in_client.get("/warehouses/冠亞暫存倉").text


def test_the_trays_page_says_where_each_tray_is_and_can_search_one(logged_in_client, repos, bound_item):
    for wh, tray_no, lots in (("冠亞暫存倉", "S1", ["L1"]), ("天誠寄存倉", "T9", ["L1", "L2"])):
        path = create(logged_in_client, wh, tray_no)
        for lot in lots:
            scan(logged_in_client, path, label(lot))
        logged_in_client.post(f"{path}/submit")
    rows = text_rows(logged_in_client.get("/trays").text)
    assert any(t.startswith("S1 冠亞暫存倉") for t in rows) and any(t.startswith("T9 天誠寄存倉") for t in rows)
    found = logged_in_client.get("/trays", params={"q": "T9"}).text
    assert "T9" in found and "S1" not in found.replace("天誠寄存倉", "")
    assert "找不到" in logged_in_client.get("/trays", params={"q": "NOPE"}).text
    assert "/warehouses/%E5%86%A0%E4%BA%9E%E6%9A%AB%E5%AD%98%E5%80%89/trays/S1" in logged_in_client.get("/trays").text


def test_the_tray_page_is_a_404_for_non_company_warehouses_and_a_never_used_tray_is_empty(logged_in_client):
    assert logged_in_client.get("/warehouses/冠亞倉/trays/S1").status_code == 404  # hospitals are served since #6
    assert logged_in_client.get("/warehouses/不存在/trays/S1").status_code == 404
    page = logged_in_client.get("/warehouses/冠亞暫存倉/trays/從沒用過")
    assert page.status_code == 200 and "尚無內容" in page.text


def test_a_tray_number_with_a_slash_round_trips(logged_in_client, repos, bound_item):
    path = create(logged_in_client, tray_no="A/B")
    scan(logged_in_client, path, label("L1"))
    logged_in_client.post(f"{path}/submit")
    page = logged_in_client.get("/trays").text
    link = re.search(r'href="(/warehouses/[^"]*/trays/[^"]*)"', page).group(1)
    assert "L1" in logged_in_client.get(link).text


def test_tray_links_survive_url_resolution_for_dot_like_numbers(logged_in_client, repos, bound_item):
    from urllib.parse import unquote, urlsplit

    for tray_no in ("..", ".", "S1/../S2", "./S1", "a/./b", "a/.."):
        path = create(logged_in_client, tray_no=tray_no)
        scan(logged_in_client, path, label("L-" + str(abs(hash(tray_no)) % 1000)))
        logged_in_client.post(f"{path}/submit")
    page = logged_in_client.get("/trays").text
    links = re.findall(r'href="(/warehouses/[^"]*/trays/[^"]*)"', page)
    assert len(links) == 6
    for link in links:
        assert not {".", ".."} & set(urlsplit(link).path.split("/")), link
        r = logged_in_client.get(link)
        assert r.status_code == 200 and "尚無內容" not in r.text, link
    shown = {re.search(r"<h1>出貨盤 (.*?)</h1>", logged_in_client.get(l).text).group(1) for l in links}
    assert shown == {"..", ".", "S1/../S2", "./S1", "a/./b", "a/.."}


def test_a_fullwidth_or_zero_width_tray_number_opens_the_same_tray(logged_in_client, repos, bound_item):
    path = create(logged_in_client, tray_no="Ｓ１")
    scan(logged_in_client, path, label("L1"))
    logged_in_client.post(f"{path}/submit")
    assert "L1" in logged_in_client.get("/warehouses/冠亞暫存倉/trays/S1").text
    assert "L1" in logged_in_client.get("/warehouses/冠亞暫存倉/trays/S1​").text
    assert "<h1>出貨盤 S1</h1>" in logged_in_client.get("/warehouses/冠亞暫存倉/trays/Ｓ１").text
    assert logged_in_client.post("/baseline", data={"to_wh": "冠亞暫存倉", "tray_no": "a b"}).status_code == 400
