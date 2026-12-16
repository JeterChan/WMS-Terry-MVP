from urllib.parse import quote

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from typing import Annotated

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import inventory
from app.services.errors import AlreadyReversed, InvalidInput
from app.web.templating import templates

router = APIRouter()

MovementId = Annotated[int, Path(ge=1, le=2**31 - 1)]


def _page(request: Request, repos: Repositories, user: User, lot: str | None, *, status_code=200, error=None):
    trace = None
    searched = ""
    if lot is not None:  # no `lot` parameter at all is the landing form; an empty value is an input error
        try:
            searched = inventory.clean_lot(lot)
            trace = inventory.trace_lot(repos, searched)
        except InvalidInput as e:
            error, status_code, searched = str(e), 400, lot
    return templates.TemplateResponse(
        request,
        "lots.html",
        {"user": user, "lot": searched if trace or error else "", "typed": lot or "", "trace": trace, "error": error},
        status_code=status_code,
    )


@router.get("/lots")
def lot_page(
    request: Request,
    lot: str | None = None,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    """Look up one lot: every movement it ever had and where it is now. Reads only."""
    return _page(request, Repositories(session), user, lot)


@router.post("/movements/{movement_id}/reverse")
def reverse_movement(
    request: Request,
    movement_id: MovementId,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    """Correct a wrong movement with a new opposite one; the lot page it was on is shown again."""
    repos = Repositories(session)
    lot = inventory.get_movement(repos, movement_id).lot
    try:
        inventory.reverse(repos, movement_id, user)
    except AlreadyReversed as e:
        return _page(request, repos, user, lot, status_code=409, error=str(e))
    return RedirectResponse("/lots?lot=" + quote(lot, safe="") if lot else "/lots", status_code=303)
