import re
from html import unescape
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from app.models import Movement
from app.services import documents, inventory, loans, returns
from app.web.templating import tray_url

from test_svc_loans import COMPANY, put_in_tray, tray_s1  # noqa: F401  (tray_s1 is a fixture)

HOSPITAL = "林口長庚"


def text_rows(page):
    rows = re.findall(r"<tr>(.*?)</tr>", page, re.S)
    return [re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", r))).strip() for r in rows]


def hrefs(page):
    return [unescape(h) for h in re.findall(r'href="([^"]*)"', page)]


@pytest.fixture
def shipped(repos, user, tray_s1):
    loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
    loans.submit_loan(repos, loan, user)
    return loan


def test_lot_pages_require_login(client):
    for r in (
        client.get("/lots", follow_redirects=False),
        client.get("/lots?lot=L1", follow_redirects=False),
        client.post("/movements/1/reverse", follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_the_lot_page_without_a_lot_is_a_search_form(logged_in_client):
    r = logged_in_client.get("/lots")
    assert r.status_code == 200 and 'name="lot"' in r.text


def test_the_lot_page_lists_every_movement_and_where_the_lot_is_now(logged_in_client, shipped):
    page = logged_in_client.get("/lots", params={"lot": "L1"})
    assert page.status_code == 200
    rows = text_rows(page.text)
    movement_rows = [r for r in rows if "BASE-0001" in r or "OUT-0001" in r]
    assert len(movement_rows) == 3  # two baseline scans and the loan, oldest first
    assert [("BASE-0001" in r) for r in movement_rows] == [True, True, False]
    loan_row = movement_rows[2]
    flat = loan_row.replace("・ ", "・")
    assert "冠亞暫存倉・S1 林口長庚・S1 2 Tester" in flat  # from, to, quantity, operator
    here = [r for r in rows if r.startswith("A1 脊椎螺釘")]
    assert "A1 脊椎螺釘 林口長庚 S1 2" in here and "A1 脊椎螺釘 期初（期初的對沖） -2" in here
    assert "目前位置" in page.text


def test_a_lot_nobody_scanned_says_so(logged_in_client, shipped):
    page = logged_in_client.get("/lots", params={"lot": "NOPE"})
    assert page.status_code == 200 and "找不到" in page.text and "NOPE" in page.text


@pytest.mark.parametrize("bad", ["", "L1\x00", "L\x1b1", "x" * 51, "   "])
def test_a_malformed_lot_is_refused_with_a_message_and_no_error_page(logged_in_client, bad):
    r = logged_in_client.get("/lots", params={"lot": bad})
    assert r.status_code == 400 and "批號" in r.text


def test_viewing_a_lot_writes_no_movement(logged_in_client, shipped, session):
    before = session.query(Movement).count()
    for _ in range(2):
        logged_in_client.get("/lots", params={"lot": "L1"})
    assert session.query(Movement).count() == before


def test_the_lot_text_is_escaped(logged_in_client, repos, user, bound_item, scan):
    evil = "<script>x</script>&\"'"
    doc = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(repos, doc, scan(evil))
    documents.submit_simple(repos, doc, user)
    page = logged_in_client.get("/lots", params={"lot": evil}).text
    assert "<script>x" not in page and "&lt;script&gt;" in page


HOSTILE_TRAYS = ["A/b", "A%2Fb", "..", ".", "50% off", "a b?c#d&e", "托盤１", "x" * 50]


def test_every_tray_link_on_the_lot_page_is_the_encoded_tray_url_for_any_tray_number(
    logged_in_client, repos, user, bound_item, scan
):
    for tray_no in HOSTILE_TRAYS:
        put_in_tray(repos, user, scan, ["LX"], tray_no=tray_no)
    page = logged_in_client.get("/lots", params={"lot": "LX"}).text
    links = hrefs(page)
    for tray_no in HOSTILE_TRAYS:
        expected = tray_url(COMPANY, inventory.clean_tray_no(tray_no))
        assert expected in links, tray_no
    # nothing on the page is a raw, unencoded tray number in a path
    for link in links:
        assert " " not in link and "#" not in link.split("?")[0]


@pytest.mark.parametrize("tray_no", ["A/b", "..", "50% off", "a b?c#d&e", "托盤１"])
def test_the_tray_links_of_the_lot_page_open_the_tray(logged_in_client, repos, user, bound_item, scan, tray_no):
    put_in_tray(repos, user, scan, ["LX"], tray_no=tray_no)
    page = logged_in_client.get("/lots", params={"lot": "LX"}).text
    link = tray_url(COMPANY, inventory.clean_tray_no(tray_no))
    assert link in hrefs(page)
    opened = logged_in_client.get(link)
    assert opened.status_code == 200 and "LX" in opened.text


@pytest.mark.parametrize("lot", ["a b/c?d#e&f%2F", "批號 一", "L%20X", "50% off", "A%2Fb"])
def test_a_hostile_lot_text_is_found_again_and_every_link_on_its_page_keeps_it_whole(
    logged_in_client, repos, user, bound_item, scan, lot
):
    doc = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(repos, doc, scan(lot))
    documents.submit_simple(repos, doc, user)
    r = logged_in_client.get("/lots?lot=" + quote(lot, safe=""))
    assert r.status_code == 200 and "目前位置" in r.text and "找不到" not in r.text
    # the report-this-screen button and the reverse forms keep the lot out of the way of the URL syntax
    for link in hrefs(r.text):
        parts = urlsplit(link)
        if parts.path == "/feedback":
            screen = parse_qs(parts.query)["screen"][0]
            assert parse_qs(urlsplit(screen).query)["lot"] == [lot]


def test_reversing_a_movement_appends_the_opposite_and_returns_to_the_lot_page(logged_in_client, repos, shipped, session):
    original = next(m for m in inventory.lot_history(repos, "L1") if m.document.kind == "loan")
    r = logged_in_client.post(f"/movements/{original.id}/reverse", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/lots?lot=L1"
    reversal = session.query(Movement).filter(Movement.reverses_id == original.id).one()
    assert (reversal.from_wh, reversal.to_wh, reversal.qty) == (HOSPITAL, COMPANY, 2)
    page = logged_in_client.get(r.headers["location"]).text
    assert "已沖銷" in page and "沖銷" in page


def test_the_redirect_after_a_reversal_keeps_a_hostile_lot_whole(logged_in_client, repos, user, bound_item, scan, session):
    lot = "a b/c?d#e&f%2F"
    doc = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(repos, doc, scan(lot))
    documents.submit_simple(repos, doc, user)
    original = inventory.lot_history(repos, lot)[0]
    r = logged_in_client.post(f"/movements/{original.id}/reverse", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/lots?lot=" + quote(lot, safe="")
    assert logged_in_client.get(r.headers["location"]).status_code == 200


def test_a_second_reversal_of_the_same_movement_is_refused_and_writes_nothing(logged_in_client, repos, shipped, session):
    original = inventory.lot_history(repos, "L1")[0]
    assert logged_in_client.post(f"/movements/{original.id}/reverse", follow_redirects=False).status_code == 303
    count = session.query(Movement).count()
    r = logged_in_client.post(f"/movements/{original.id}/reverse", follow_redirects=False)
    assert r.status_code == 409 and "已經沖銷" in r.text
    assert session.query(Movement).count() == count


def test_reversing_something_that_does_not_exist_is_a_404_and_a_bad_id_a_422(logged_in_client, shipped):
    assert logged_in_client.post("/movements/999999/reverse", follow_redirects=False).status_code == 404
    for bad in ("0", "-1", "abc", str(2**40)):
        assert logged_in_client.post(f"/movements/{bad}/reverse", follow_redirects=False).status_code == 422


def test_reversing_needs_a_same_origin_header(logged_in_client, repos, shipped, session):
    original = inventory.lot_history(repos, "L1")[0]
    r = logged_in_client.post(
        f"/movements/{original.id}/reverse", headers={"Origin": "http://evil.example"}, follow_redirects=False
    )
    assert r.status_code == 403
    assert session.query(Movement).filter(Movement.reverses_id.is_not(None)).count() == 0
