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

FLOW = Flow(kind="exchange_out", prefix="/exchange", list_label="換貨單列表")


def _form_page(request: Request, repos: Repositories, user: User, *, status_code=200, error=None):
    return templates.TemplateResponse(
        request,
        "exchange/index.html",
        {
            "user": user,
            "companies": inventory.warehouses(repos, "company"),
            "suppliers": {c.code: documents.paired_supplier(repos, c.code) for c in inventory.warehouses(repos, "company")},
            "documents": documents.list_documents(repos, FLOW.kind),
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/exchange")
def exchange_index(
    request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)
):
    return _form_page(request, Repositories(session), user)


@router.post("/exchange")
def create_exchange(
    request: Request,
    from_wh: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    try:
        doc = documents.create_exchange(repos, from_wh, user)
    except HANDLED as e:
        return _form_page(request, repos, user, status_code=status_of(e), error=str(e))
    return RedirectResponse(f"/exchange/{doc.id}", status_code=303)


add_document_routes(router, FLOW)
