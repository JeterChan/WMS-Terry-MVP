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

FLOW = Flow(kind="inbound", prefix="/inbound", list_label="入庫單列表", template="inbound/detail.html")


def _form_page(request: Request, repos: Repositories, user: User, *, status_code=200, error=None):
    return templates.TemplateResponse(
        request,
        "inbound/index.html",
        {
            "user": user,
            "suppliers": inventory.warehouses(repos, "supplier"),
            "companies": inventory.warehouses(repos, "company"),
            "documents": documents.list_documents(repos, FLOW.kind),
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/inbound")
def inbound_index(
    request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)
):
    return _form_page(request, Repositories(session), user)


@router.post("/inbound")
def create_inbound(
    request: Request,
    from_wh: str = Form(""),
    to_wh: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    try:
        doc = documents.create_inbound(repos, from_wh, to_wh, user)
    except HANDLED as e:
        return _form_page(request, repos, user, status_code=status_of(e), error=str(e))
    return RedirectResponse(f"/inbound/{doc.id}", status_code=303)


add_document_routes(router, FLOW)
