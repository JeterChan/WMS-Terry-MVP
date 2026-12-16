"""Learning evidence (學習證據): the activity log, feedback and the researcher's xlsx export."""

import io
import re
from datetime import date, datetime, timedelta, timezone

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from app.models import Feedback, User, utcnow
from app.photos import PhotoStore, PhotoStoreError
from app.repositories import Repositories
from app.services import photos
from app.services.errors import InvalidInput
from app.textutil import has_control_chars


# Everything XML 1.0 cannot hold: C0 controls except tab, line feed and carriage return, lone
# surrogates, and the non-characters U+FFFE and U+FFFF. (openpyxl's own filter misses the last two,
# which would make the whole file unreadable.)
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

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
        text = _XML_ILLEGAL.sub("", value)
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
        or _XML_ILLEGAL.search(screen)
        or len(screen) > MAX_SCREEN_LENGTH
    ):
        raise InvalidInput("無法辨識回報的畫面")
    return screen


def screen_or_home(screen: str | None) -> str:
    """The screen to show on the report form: the given one when it is an internal path, else the home page."""
    try:
        return _clean_screen(screen or "")
    except InvalidInput:
        return "/"


def export_filename(now: datetime | None = None) -> str:
    """poc-export-YYYYMMDD.xlsx, dated in Taiwan time."""
    now = now or datetime.now(timezone.utc)
    return f"poc-export-{now.astimezone(TAIPEI):%Y%m%d}.xlsx"


def _clean_feedback_text(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").strip()
    if has_control_chars(text.replace("\n", "")) or _XML_ILLEGAL.search(text):
        raise InvalidInput("回報內容不可包含控制字元")
    if not text:
        raise InvalidInput("請填寫哪裡不符合實際")
    if len(text) > MAX_FEEDBACK_LENGTH:
        raise InvalidInput(f"回報內容不可超過 {MAX_FEEDBACK_LENGTH} 字")
    return text


MAX_LOGGED_PATH = 500
_CONTROL_CHAR = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")


def _percent_encoded(match: re.Match) -> str:
    char = match.group()
    if ord(char) < 0x100:
        return f"%{ord(char):02X}"
    return "".join(f"%{b:02X}" for b in char.encode("utf-8", "surrogatepass"))


def log_request(repos: Repositories, user_id: int, method: str, path: str, status_code: int) -> None:
    """Record that a logged-in user made this request: when, how, which path, and the status it got.

    Nothing else about the request is kept (no query string, body, headers or cookies). Control
    characters in the path are written as %XX so the log and the export stay clean.
    """
    path = _CONTROL_CHAR.sub(_percent_encoded, path)[:MAX_LOGGED_PATH]
    repos.activity.log(user_id, _CONTROL_CHAR.sub("", method)[:16], path, status_code)
    repos.commit()


DUPLICATE_WINDOW = timedelta(seconds=10)


def _find_under_lock(repos: Repositories, user_id: int, screen: str, text: str) -> Feedback | None:
    """Take the user's lock (held until the caller commits or rolls back), then look for the same report."""
    repos.users.lock(user_id)
    return repos.activity.recent_feedback(user_id, screen, text, utcnow() - DUPLICATE_WINDOW)


def _discard(store: PhotoStore | None, key: str | None) -> None:
    if key is not None:
        try:
            store.delete(key)
        except PhotoStoreError:
            pass  # an orphan file is harmless; the original outcome is the one to report


def submit_feedback(
    repos: Repositories,
    user: User,
    screen: str,
    text: str,
    *,
    store: PhotoStore | None = None,
    photo: bytes | None = None,
) -> Feedback:
    """Keep one 「這裡不符合實際」 report: which screen, what the clerk said, who, and an optional photo.

    The photo takes the same checks as a document photo (what the bytes really are, the size cap,
    stored through the photo store under a server-made key). The same user sending the same report
    again within a few seconds (a double click) gets the first report back; nothing is added.
    """
    screen, text = _clean_screen(screen), _clean_feedback_text(text)
    extension = None
    if photo is not None:
        if store is None:
            raise InvalidInput("目前無法上傳照片")
        extension = photos.detect_extension(photo)
    user_id = user.id
    earlier = repos.activity.recent_feedback(user_id, screen, text, utcnow() - DUPLICATE_WINDOW)
    if earlier is not None:
        return earlier
    key = store.save(photo, extension) if extension is not None else None
    try:
        # Two clicks in the same instant both got past the check above: this one is made under the
        # user's lock, so the second to arrive sees the first and keeps nothing of its own.
        earlier = _find_under_lock(repos, user_id, screen, text)
        if earlier is not None:
            repos.rollback()
            _discard(store, key)
            return earlier
        entry = repos.activity.add_feedback(user_id, screen, text, key)
        repos.commit()
    except BaseException:
        repos.rollback()
        _discard(store, key)
        raise
    return entry
