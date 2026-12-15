from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import inventory
from app.web.templating import templates

router = APIRouter()


@router.get("/trays")
def tray_index(
    request: Request,
    q: str = "",
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    """Every 出貨盤 that currently holds something and where it is; `q` looks up one tray number."""
    q = q.strip()
    trays = inventory.trays(Repositories(session), q or None)
    return templates.TemplateResponse(request, "trays.html", {"user": user, "trays": trays, "q": q})


@router.get("/warehouses/{code}/trays/{tray_no:path}")
def tray_content(
    request: Request,
    code: str,
    tray_no: str,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    rows = inventory.tray_content(Repositories(session), code, tray_no)
    return templates.TemplateResponse(
        request, "tray.html", {"user": user, "code": code, "tray_no": tray_no.strip(), "rows": rows}
    )
