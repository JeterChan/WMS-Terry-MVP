from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import reconcile
from app.services.catalog import TRACKED_WAREHOUSES
from app.services.errors import ReportFormatError
from app.web.report_upload import read_report_upload
from app.web.templating import templates

router = APIRouter()


def _render(request: Request, user: User, status_code: int = 200, **extra):
    return templates.TemplateResponse(
        request,
        "reconcile.html",
        {"user": user, "warehouses": TRACKED_WAREHOUSES, **extra},
        status_code=status_code,
    )


@router.get("/reconcile")
def reconcile_page(request: Request, user: User = Depends(current_user)):
    return _render(request, user)


@router.post("/reconcile")
async def reconcile_upload(
    request: Request,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    try:
        upload = await read_report_upload(request)
        if upload is None:
            return _render(request, user, status_code=422, error="請選擇要上傳的檔案")
        result = reconcile.reconcile_report(Repositories(session), *upload)
    except ReportFormatError as e:
        return _render(request, user, status_code=400, error=str(e))
    return _render(request, user, result=result)
