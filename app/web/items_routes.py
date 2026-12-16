from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import catalog
from app.services.errors import ReportFormatError
from app.web.report_upload import read_report_upload
from app.web.templating import templates

router = APIRouter()

LIST_LIMIT = 200


def _render(request: Request, repos: Repositories, user: User, q: str, status_code: int = 200, **extra):
    items = catalog.search_items(repos, q, limit=LIST_LIMIT)
    return templates.TemplateResponse(
        request,
        "items.html",
        {"user": user, "items": items, "q": q, **extra},
        status_code=status_code,
    )


@router.get("/items")
def items_page(
    request: Request,
    q: str = "",
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    return _render(request, Repositories(session), user, q.strip())


@router.post("/items/import")
async def import_report(
    request: Request,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    try:
        upload = await read_report_upload(request)
        if upload is None:
            return _render(request, repos, user, "", status_code=422, error="請選擇要上傳的檔案")
        rows = catalog.parse_ec_report(*upload)
    except ReportFormatError as e:
        return _render(request, repos, user, "", status_code=400, error=str(e))
    created, updated = catalog.import_items(repos, rows)
    return _render(request, repos, user, "", result=(created, updated))
