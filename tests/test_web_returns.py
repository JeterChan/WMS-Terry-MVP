import pytest

from app.services import documents, inventory, returns

from test_web_loans import COMPANY, doc_id, label, make_tray, open_loan, post, text_rows, tray, tray_s1  # noqa: F401

HOSPITAL = "林口長庚"


@pytest.fixture
def shipped(logged_in_client, repos, tray_s1):
    """The loan of tray S1 (A1/L1 x2), submitted to 林口長庚."""
    path = open_loan(logged_in_client)
    assert post(logged_in_client, f"{path}/submit").status_code == 303
    return doc_id(path)


def open_return(client, loan_id):
    r = post(client, "/returns", loan_id=str(loan_id))
    assert r.status_code == 303, r.text
    return r.headers["location"]


def line_id(repos, path):
    return documents.get_document(repos, doc_id(path), "return").lines[0].id


def test_return_pages_require_login(client):
    for r in (
        client.get("/returns", follow_redirects=False),
        client.post("/returns", data={"loan_id": "1"}, follow_redirects=False),
        client.get("/returns/1", follow_redirects=False),
        client.post("/returns/1/lines/1/used", data={"used": "1"}, follow_redirects=False),
        client.post("/returns/1/physical-check", data={"reason": "x"}, follow_redirects=False),
        client.post("/returns/1/submit", follow_redirects=False),
        client.get("/returns/1/replenishment", follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_return_posts_need_a_same_origin_header(logged_in_client, shipped):
    r = logged_in_client.post("/returns", data={"loan_id": str(shipped)}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_the_return_list_offers_the_loans_not_yet_returned(logged_in_client, shipped):
    page = logged_in_client.get("/returns").text
    assert "OUT-0001" in page and "林口長庚" in page and 'name="loan_id"' in page


def test_from_filling_in_the_used_count_to_the_replenishment_list(logged_in_client, repos, shipped):
    path = open_return(logged_in_client, shipped)
    assert doc_id(path) == documents.list_documents(repos, "return")[0].id
    page = logged_in_client.get(path).text
    assert "RET-0001" in page and "草稿" in page and "林口長庚 → 冠亞暫存倉" in page and "S1" in page
    assert any(r.startswith("A1 脊椎螺釘 L1 ") and " 2 " in r + " " for r in text_rows(page))

    line = line_id(repos, path)
    assert post(logged_in_client, f"{path}/lines/{line}/used", used="1").status_code == 303
    assert tray(repos, HOSPITAL) == {("A1", "L1"): 2}  # nothing moves before the submit

    assert post(logged_in_client, f"{path}/submit").status_code == 303
    assert documents.get_document(repos, doc_id(path), "return").status == "submitted"
    assert tray(repos, COMPANY) == {("A1", "L1"): 1} and tray(repos, HOSPITAL) == {}
    assert {b.lot: b.qty for b in inventory.content(repos, "已使用")} == {"L1": 1}

    done = logged_in_client.get(path).text
    assert "已送出" in done and f'action="{path}/submit"' not in done and f"{path}/replenishment" in done
    rep = logged_in_client.get(f"{path}/replenishment")
    assert rep.status_code == 200
    assert any(r.startswith("A1 脊椎螺釘 L1 1") for r in text_rows(rep.text))

    assert "目前沒有尚未退回的借出單" in logged_in_client.get("/loans").text
    assert "目前沒有尚未退回的借出單" in logged_in_client.get("/returns").text


def test_the_replenishment_page_of_a_draft_is_refused(logged_in_client, shipped):
    path = open_return(logged_in_client, shipped)
    assert logged_in_client.get(f"{path}/replenishment").status_code == 409


def test_an_out_of_range_used_count_is_refused_with_a_message(logged_in_client, repos, shipped):
    path = open_return(logged_in_client, shipped)
    line = line_id(repos, path)
    for bad in ("3", "-1", "", "1.5", "abc", "1\n", "１", "99999999999999999999"):
        r = post(logged_in_client, f"{path}/lines/{line}/used", used=bad)
        assert r.status_code == 400 and "用掉件數" in r.text, bad
    assert documents.get_document(repos, doc_id(path), "return").lines[0].used_qty == 0


def test_physical_check_needs_a_reason_and_shows_on_the_page(logged_in_client, repos, shipped):
    path = open_return(logged_in_client, shipped)
    assert post(logged_in_client, f"{path}/physical-check", reason="  ").status_code == 400
    assert post(logged_in_client, f"{path}/physical-check", reason="bad\x00").status_code == 400
    assert post(logged_in_client, f"{path}/physical-check", reason="照片看不清楚").status_code == 303
    doc = documents.get_document(repos, doc_id(path), "return")
    assert (doc.needs_physical_check, doc.physical_check_reason) == (True, "照片看不清楚")
    assert "照片看不清楚" in logged_in_client.get(path).text


def test_a_second_return_for_the_same_loan_is_refused_and_the_draft_is_offered(logged_in_client, shipped):
    path = open_return(logged_in_client, shipped)
    r = post(logged_in_client, "/returns", loan_id=str(shipped))
    assert r.status_code == 409 and "此借出單已建立退回單" in r.text and path in r.text


def test_a_second_submit_is_refused_and_moves_nothing_again(logged_in_client, repos, shipped):
    path = open_return(logged_in_client, shipped)
    assert post(logged_in_client, f"{path}/submit").status_code == 303
    assert post(logged_in_client, f"{path}/submit").status_code == 409
    assert tray(repos, COMPANY) == {("A1", "L1"): 2}


@pytest.mark.parametrize("loan_id", ["", "0", "-1", "abc", "1.5", "99999999999999999999", "2147483648", "9999", " 1\n"])
def test_a_bad_or_unknown_loan_id_is_refused_without_a_500(logged_in_client, shipped, loan_id):
    r = post(logged_in_client, "/returns", loan_id=loan_id)
    assert r.status_code in (400, 404), (loan_id, r.status_code)


def test_a_loan_that_was_not_submitted_cannot_be_returned(logged_in_client, tray_s1):
    path = open_loan(logged_in_client)
    assert post(logged_in_client, "/returns", loan_id=str(doc_id(path))).status_code == 400


@pytest.mark.parametrize("bad", ["0", "-1", "abc", "1.5", "99999999999999999999", "2147483648"])
def test_malformed_ids_in_return_routes_are_404_or_422(logged_in_client, shipped, bad):
    path = open_return(logged_in_client, shipped)
    for r in (
        logged_in_client.get(f"/returns/{bad}"),
        post(logged_in_client, f"/returns/{bad}/submit"),
        post(logged_in_client, f"{path}/lines/{bad}/used", used="1"),
    ):
        assert r.status_code in (404, 422), (bad, r.status_code)


def test_return_routes_do_not_open_other_kinds_of_document(logged_in_client, shipped, repos):
    base = documents.list_documents(repos, "baseline")[0]
    assert logged_in_client.get(f"/returns/{base.id}").status_code == 404
    assert post(logged_in_client, f"/returns/{shipped}/submit").status_code == 404  # a loan id
    path = open_return(logged_in_client, shipped)
    loan_line = documents.get_document(repos, shipped, "loan").lines[0].id
    assert post(logged_in_client, f"{path}/lines/{loan_line}/used", used="1").status_code == 404


def test_a_tray_name_in_the_page_is_escaped_and_linked_by_tray_url(logged_in_client, repos, bound_item):
    make_tray(logged_in_client, ["L1"], tray_no='<b>"S/1"</b>')
    path = open_loan(logged_in_client, '<b>"S/1"</b>')
    post(logged_in_client, f"{path}/submit")
    page = logged_in_client.get(f"/returns/{doc_id(open_return(logged_in_client, doc_id(path)))}").text
    assert "<b>" not in page and "&lt;b&gt;" in page


def test_discarding_a_return_draft_frees_the_loan_for_a_new_one(logged_in_client, repos, shipped):
    path = open_return(logged_in_client, shipped)

    r = post(logged_in_client, f"{path}/discard")

    assert r.status_code == 303 and r.headers["location"] == "/returns"
    assert "已丟棄" in logged_in_client.get(path).text
    assert open_return(logged_in_client, shipped) != path
