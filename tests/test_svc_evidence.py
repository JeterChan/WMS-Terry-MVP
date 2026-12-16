"""Learning evidence (#10): the activity log, 「這裡不符合實際」 feedback and the xlsx export, at the business-operation seam."""

import io
from datetime import datetime, timezone

import openpyxl
import pytest
from sqlalchemy import text

from app.photos import LocalPhotoStore, PhotoStoreError
from app.services import photos
from app.services.errors import InvalidInput, NotFound, PhotoTooLarge
from app.services.evidence import (
    MAX_FEEDBACK_LENGTH,
    MAX_LOGGED_PATH,
    TAIPEI,
    export_workbook,
    log_request,
    submit_feedback,
)
from app.services.photos import MAX_PHOTO_BYTES
from app.textutil import has_control_chars

SHEETS = [
    "movements", "documents", "document_lines", "items",
    "gtin_bindings", "photos", "activity_log", "feedback",
]


def load(repos):
    return openpyxl.load_workbook(io.BytesIO(export_workbook(repos)))


def sheet_rows(wb, name):
    """The sheet as a list of dicts keyed by its header row."""
    rows = list(wb[name].iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def test_export_has_the_eight_sheets_in_order_even_when_empty(repos):
    wb = load(repos)
    assert wb.sheetnames == SHEETS
    for name in SHEETS:
        assert wb[name].max_row >= 1  # a header row at least


def test_feedback_appears_in_the_export_with_screen_text_and_reporter(repos, user):
    submit_feedback(repos, user, "/loans/1", "這步我會先寫便條")
    row = sheet_rows(load(repos), "feedback")[0]
    assert (row["screen"], row["text"], row["user_id"], row["user_id_username"]) == (
        "/loans/1", "這步我會先寫便條", user.id, "tester",
    )
    assert row["photo_key"] is None


def feedback_rows(repos):
    return repos.activity.list_feedback()


def test_feedback_text_and_screen_are_trimmed_and_blank_text_is_refused(repos, user):
    submit_feedback(repos, user, " /loans/1?x=1 ", "  有空白  ")
    assert [(f.screen, f.text) for f in feedback_rows(repos)] == [("/loans/1?x=1", "有空白")]
    for blank in ("", "   ", "　"):
        with pytest.raises(InvalidInput):
            submit_feedback(repos, user, "/loans/1", blank)
    assert len(feedback_rows(repos)) == 1


def test_feedback_keeps_line_breaks_of_a_multi_line_note_but_refuses_other_control_characters(repos, user):
    submit_feedback(repos, user, "/", "第一行\r\n第二行\n第三行\t縮排")
    assert feedback_rows(repos)[0].text == "第一行\n第二行\n第三行 縮排"
    for bad in ("a\x00b", "a\x1bb", "a\x7fb", "a\x85b"):
        with pytest.raises(InvalidInput):
            submit_feedback(repos, user, "/", bad)
    assert len(feedback_rows(repos)) == 1


def test_feedback_text_has_a_length_limit(repos, user):
    submit_feedback(repos, user, "/", "字" * MAX_FEEDBACK_LENGTH)
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, "/", "字" * (MAX_FEEDBACK_LENGTH + 1))
    assert len(feedback_rows(repos)) == 1


@pytest.mark.parametrize(
    "screen",
    ["", "loans/1", "//evil.example/x", "http://evil.example/", "/a\x00b", "/a\nb", "/" + "a" * 300, "/\\evil"],
)
def test_feedback_screen_must_be_an_internal_path(repos, user, screen):
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, screen, "文字")
    assert feedback_rows(repos) == []


def test_feedback_screen_may_be_any_page_including_chinese_spaces_and_a_query(repos, user):
    submit_feedback(repos, user, "/warehouses/冠亞暫存倉/trays/A 1?no=a%2Fb", "文字")
    assert feedback_rows(repos)[0].screen == "/warehouses/冠亞暫存倉/trays/A 1?no=a%2Fb"


def test_export_shows_times_as_taiwan_time(repos, user):
    entry = submit_feedback(repos, user, "/", "文字")
    entry.at = datetime(2026, 12, 15, 16, 30, 5, tzinfo=timezone.utc)  # 00:30:05 the next day in Taipei
    repos.commit()
    row = sheet_rows(load(repos), "feedback")[0]
    assert row["at"] == datetime(2026, 12, 16, 0, 30, 5)


def test_export_shows_times_stored_without_a_zone_as_utc_too(repos, user):
    """SQLite hands back naive datetimes; they are UTC all the same."""
    repos.activity.log(user.id, "GET", "/", 200)
    repos.commit()
    repos.session.execute(text("update activity_log set at = '2026-12-15 16:00:00'"))
    repos.commit()
    repos.session.expire_all()
    assert sheet_rows(load(repos), "activity_log")[0]["at"] == datetime(2026, 12, 16, 0, 0, 0)


def item_names(repos, *names):
    for i, name in enumerate(names):
        repos.items.upsert(f"X{i}", name, "")
    repos.commit()
    wb = load(repos)
    return wb, [r["name"] for r in sheet_rows(wb, "items")]


@pytest.mark.parametrize(
    "stored",
    ['=HYPERLINK("http://evil.example","x")', "+1", "-1", "@SUM(1,2)", "\t=1", "\r=1", "=1+1"],
)
def test_export_turns_values_that_look_like_formulas_into_inert_text(repos, stored):
    wb, names = item_names(repos, stored)
    # shown with a leading quote, the original text right after it (xml reads a bare CR back as a line feed)
    assert names == ["'" + stored.replace("\r", "\n")]
    cell = next(c for row in wb["items"].iter_rows(min_row=2) for c in row if c.value == names[0])
    assert cell.data_type == "s"  # a string cell, never a formula


def test_export_workbook_has_no_formula_cell_at_all(repos):
    submit_feedback(repos, repos.users.add("u2", "U", ""), "/", "=cmd|' /C calc'!A0")
    item_names(repos, "=1+1", "+5", "@x")
    wb = load(repos)
    assert [c.coordinate for ws in wb for row in ws.iter_rows() for c in row if c.data_type == "f"] == []


def test_export_leaves_ordinary_text_numbers_and_negative_numbers_as_they_are(repos, user):
    repos.items.upsert("A1", "脊椎螺釘", "6.0x50")
    repos.commit()
    row = sheet_rows(load(repos), "items")[0]
    assert (row["code"], row["name"], row["spec"], row["registered"]) == ("A1", "脊椎螺釘", "6.0x50", True)
    wb = load(repos)
    ws = wb["activity_log"]
    repos.activity.log(user.id, "GET", "/x", 200)
    repos.commit()
    assert sheet_rows(load(repos), "activity_log")[0]["status_code"] == 200  # an int stays a number


def test_export_survives_stored_control_characters(repos):
    """A value the export library would refuse must not make every later export fail."""
    wb, names = item_names(repos, "a\x00b\x01c\x08d\x0be\x0cf\x1fg", "tab\there\nnew\rline")
    assert names == ["abcdefg", "tab\there\nnew\nline"]  # illegal ones dropped; tab and line breaks kept
    assert wb.sheetnames == SHEETS


def test_export_survives_text_over_the_cell_limit(repos):
    wb, names = item_names(repos, "字" * 40000)
    assert len(names[0]) == 32767


def test_logged_requests_appear_in_the_export_activity_log_with_taiwan_time(repos, user):
    log_request(repos, user.id, "POST", "/loans/3/scan", 303)
    row = sheet_rows(load(repos), "activity_log")[0]
    assert (row["method"], row["path"], row["status_code"], row["user_id"], row["user_id_username"]) == (
        "POST", "/loans/3/scan", 303, user.id, "tester",
    )
    assert isinstance(row["at"], datetime)
    assert abs((row["at"] - datetime.now(timezone.utc).astimezone(TAIPEI).replace(tzinfo=None)).total_seconds()) < 60


def test_logged_path_never_holds_control_characters_and_has_a_length_limit(repos, user):
    log_request(repos, user.id, "GET", "/a\x00b\nc\x7f", 404)
    log_request(repos, user.id, "GET", "/" + "x" * 5000, 404)
    paths = [r.path for r in repos.activity.list_activity()]
    assert paths[0] == "/a%00b%0Ac%7F"
    assert len(paths[1]) == MAX_LOGGED_PATH
    assert all(not has_control_chars(p) for p in paths)


# ---- feedback with a photo: the hardened photo path of #9 --------------------------------------

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 40


@pytest.fixture
def store(tmp_path):
    return LocalPhotoStore(tmp_path / "photos")


def stored(store):
    return sorted(p.name for p in store.directory.iterdir()) if store.directory.exists() else []


def test_feedback_can_carry_a_photo_that_is_kept_served_and_listed_in_the_export(repos, user, store):
    entry = submit_feedback(repos, user, "/loans/1", "現場是另一種盤", store=store, photo=JPEG)
    assert entry.photo_key is not None and stored(store) == [entry.photo_key]
    served = photos.open_photo(repos, store, entry.photo_key)  # logged-in users can open it at /photos/<key>
    assert (served.data, served.content_type) == (JPEG, "image/jpeg")
    assert sheet_rows(load(repos), "feedback")[0]["photo_key"] == entry.photo_key


@pytest.mark.parametrize("data", [b"", b"GIF89a" + b"g" * 40, b"<html>x</html>", b"MZ" + b"\x00" * 40])
def test_a_feedback_photo_that_is_not_an_image_is_refused_and_nothing_is_kept(repos, user, store, data):
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, "/", "文字", store=store, photo=data)
    assert repos.activity.list_feedback() == [] and stored(store) == []


def test_an_oversized_feedback_photo_is_refused(repos, user, store):
    with pytest.raises(PhotoTooLarge):
        submit_feedback(repos, user, "/", "文字", store=store, photo=JPEG + b"x" * MAX_PHOTO_BYTES)
    assert repos.activity.list_feedback() == [] and stored(store) == []


def test_a_bad_text_with_a_photo_stores_nothing(repos, user, store):
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, "/", "", store=store, photo=JPEG)
    assert stored(store) == []


def test_feedback_photo_without_a_store_is_refused(repos, user):
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, "/", "文字", photo=JPEG)


def test_a_failing_store_gives_a_store_error_and_no_feedback(repos, user):
    class Broken(LocalPhotoStore):
        def save(self, data, ext):
            raise PhotoStoreError("照片儲存失敗")

    with pytest.raises(PhotoStoreError):
        submit_feedback(repos, user, "/", "文字", store=Broken("unused"), photo=JPEG)
    assert repos.activity.list_feedback() == []


def test_the_stored_photo_is_removed_when_the_report_cannot_be_saved(repos, user, store, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(repos.activity, "add_feedback", boom)
    with pytest.raises(RuntimeError):
        submit_feedback(repos, user, "/", "文字", store=store, photo=JPEG)
    assert stored(store) == []


def test_other_photo_keys_stay_unreadable_while_a_feedback_photo_is_served(repos, user, store):
    submit_feedback(repos, user, "/", "文字", store=store, photo=JPEG)
    with pytest.raises(NotFound):
        photos.open_photo(repos, store, "a" * 32 + ".jpg")


def test_the_same_report_sent_twice_in_a_moment_is_kept_once(repos, user, store):
    first = submit_feedback(repos, user, "/loans/1", "雙擊", store=store, photo=JPEG)
    again = submit_feedback(repos, user, "/loans/1", "雙擊", store=store, photo=JPEG)
    assert again.id == first.id
    assert len(repos.activity.list_feedback()) == 1 and stored(store) == [first.photo_key]
    other = submit_feedback(repos, user, "/loans/2", "雙擊")  # another screen is another report
    assert other.id != first.id


# ---- characters XML 1.0 cannot hold (U+FFFE, U+FFFF) --------------------------------------------


@pytest.mark.parametrize("bad", ["￾", "￿"])
def test_feedback_text_and_screen_with_an_xml_noncharacter_are_refused(repos, user, bad):
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, "/", f"a{bad}b")
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, f"/a{bad}", "文字")
    assert repos.activity.list_feedback() == []


def test_a_logged_path_with_an_xml_noncharacter_is_written_percent_encoded(repos, user):
    log_request(repos, user.id, "GET", "/x￾y￿z", 404)
    assert repos.activity.list_activity()[0].path == "/x%EF%BF%BEy%EF%BF%BFz"


def test_a_stored_xml_noncharacter_is_dropped_from_the_export_and_the_file_stays_readable(repos):
    wb, names = item_names(repos, "a￾b￿c", "中￿文")
    assert names == ["abc", "中文"]
    assert wb.sheetnames == SHEETS
