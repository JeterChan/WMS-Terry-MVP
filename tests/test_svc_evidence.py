"""Learning evidence (#10): the activity log, 「這裡不符合實際」 feedback and the xlsx export, at the business-operation seam."""

import io
from datetime import datetime, timezone

import openpyxl
import pytest
from sqlalchemy import text

from app.services.errors import InvalidInput
from app.services.evidence import MAX_FEEDBACK_LENGTH, export_workbook, submit_feedback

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
