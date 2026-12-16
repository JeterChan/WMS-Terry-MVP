from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory=Path(__file__).parent.parent / "templates")


def tray_url(warehouse: str, tray_no: str) -> str:
    """Link to one tray's content page that survives browser URL resolution.

    Every character of the tray number is percent-encoded (including "/"), so it stays one path
    segment. A number that is only dots ("." or "..") would still be resolved away as a relative
    segment, so it travels in the query string instead.
    """
    base = f"/warehouses/{quote(warehouse, safe='')}/trays/"
    if tray_no.strip(".") == "":
        return f"{base}?no={quote(tray_no, safe='')}"
    return base + quote(tray_no, safe="")


templates.env.filters["tray_url"] = lambda tray_no, warehouse: tray_url(warehouse, tray_no)


TAIPEI = timezone(timedelta(hours=8))  # Taiwan has no daylight saving time


def taipei(moment: datetime) -> str:
    """A stored UTC moment as Taiwan time for the screen (naive values, as SQLite returns them, are UTC)."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")


templates.env.filters["taipei"] = taipei


# Every reserved character is percent-encoded (including "/"), for a value carried inside a query string.
templates.env.filters["quote_all"] = lambda value: quote(str(value), safe="")


# The page of each kind of document, by its id.
DOCUMENT_PREFIX = {
    "inbound": "/inbound",
    "baseline": "/baseline",
    "exchange_out": "/exchange",
    "loan": "/loans",
    "return": "/returns",
}
templates.env.filters["document_url"] = lambda doc: f"{DOCUMENT_PREFIX[doc.kind]}/{doc.id}"
