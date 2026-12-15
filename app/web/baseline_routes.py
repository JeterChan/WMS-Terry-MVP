from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import documents, inventory
from app.web.document_flow import HANDLED, Flow, add_document_routes, status_of
from app.web.templating import templates

router = APIRouter()

FLOW = Flow(kind="baseline", prefix="/baseline", list_label="期初單列表")


def _form_page(
    request: Request, repos: Repositories, user: User, *, status_code=200, error=None, to_wh="", tray_no=""
):
    return templates.TemplateResponse(
        request,
        "baseline/index.html",
        {
            "user": user,
            "companies": inventory.warehouses(repos, "company"),
            "documents": documents.list_documents(repos, FLOW.kind),
            "error": error,
            "to_wh": to_wh,
            "tray_no": tray_no,
        },
        status_code=status_code,
    )


@router.get("/baseline")
def baseline_index(
    request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)
):
    return _form_page(request, Repositories(session), user)


@router.post("/baseline")
def create_baseline(
    request: Request,
    to_wh: str = Form(""),
    tray_no: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    try:
        doc = documents.create_baseline(repos, to_wh, tray_no, user)
    except HANDLED as e:
        return _form_page(
            request, repos, user, status_code=status_of(e), error=str(e), to_wh=to_wh, tray_no=tray_no
        )
    return RedirectResponse(f"/baseline/{doc.id}", status_code=303)


add_document_routes(router, FLOW)
