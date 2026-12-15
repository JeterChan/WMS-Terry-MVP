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
