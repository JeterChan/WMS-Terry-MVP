"""Learning evidence (學習證據): the activity log, feedback and the researcher's xlsx export."""

import io
from datetime import date, datetime, timedelta, timezone

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from app.models import Feedback, User
from app.repositories import Repositories
from app.services.errors import InvalidInput
from app.textutil import has_control_chars


TAIPEI = timezone(timedelta(hours=8))  # Taiwan has no daylight saving time
MAX_CELL_CHARS = 32767  # the most text a spreadsheet cell can hold
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")
TIME_FORMAT = "yyyy-mm-dd hh:mm:ss"
DATE_FORMAT = "yyyy-mm-dd"


def _cell(ws, value) -> WriteOnlyCell:
    """One export cell.

    Text is made safe to open in a spreadsheet: characters the xlsx format cannot hold are dropped,
    and a value that a spreadsheet might take for a formula gets a leading quote and is stored as a
    string cell, so it is never evaluated. Times (stored in UTC) are shown as Taiwan time.
    """
    cell = WriteOnlyCell(ws)
    cell.value = value if not isinstance(value, str) else None
    if isinstance(value, datetime):
        if value.tzinfo is None:  # SQLite hands back naive values; they are UTC
            value = value.replace(tzinfo=timezone.utc)
        cell.value = value.astimezone(TAIPEI).replace(tzinfo=None)
        cell.number_format = TIME_FORMAT
    elif isinstance(value, date):
        cell.number_format = DATE_FORMAT
    elif isinstance(value, str):
        text = ILLEGAL_CHARACTERS_RE.sub("", value)
        if text.startswith(_FORMULA_STARTS):
            text = "'" + text
        cell.value = text[:MAX_CELL_CHARS]
        cell.data_type = "s"
    return cell


def export_workbook(repos: Repositories) -> bytes:
    """Every evidence table as one worksheet of an xlsx file."""
    wb = Workbook(write_only=True)
    for name in repos.export.sheets():
        names, rows = repos.export.rows(name)
        ws = wb.create_sheet(name)
        ws.append([_cell(ws, n) for n in names])
        for row in rows:
            ws.append([_cell(ws, v) for v in row])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


MAX_FEEDBACK_LENGTH = 1000
MAX_SCREEN_LENGTH = 300


def _clean_screen(screen: str) -> str:
    """The page the report is about: an internal path (with its query), never an address elsewhere."""
    screen = (screen or "").strip()
    if (
        not screen.startswith("/")
        or screen.startswith("//")
        or "\\" in screen
        or has_control_chars(screen)
        or len(screen) > MAX_SCREEN_LENGTH
    ):
        raise InvalidInput("無法辨識回報的畫面")
    return screen


def _clean_feedback_text(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").strip()
    if has_control_chars(text.replace("\n", "")):
        raise InvalidInput("回報內容不可包含控制字元")
    if not text:
        raise InvalidInput("請填寫哪裡不符合實際")
    if len(text) > MAX_FEEDBACK_LENGTH:
        raise InvalidInput(f"回報內容不可超過 {MAX_FEEDBACK_LENGTH} 字")
    return text


def submit_feedback(repos: Repositories, user: User, screen: str, text: str) -> Feedback:
    """Keep one 「這裡不符合實際」 report: which screen, what the clerk said, and who."""
    screen, text = _clean_screen(screen), _clean_feedback_text(text)
    entry = repos.activity.add_feedback(user.id, screen, text, None)
    repos.commit()
    return entry
