from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import inventory, loans
from app.web.document_flow import HANDLED, Flow, add_document_routes, status_of
from app.web.templating import templates

router = APIRouter()

FLOW = Flow(
    kind="loan",
    prefix="/loans",
    list_label="借出單列表",
    add_scan=loans.add_loan_scan,
    submit=loans.submit_loan,
)


def _list_page(
    request: Request, repos: Repositories, user: User, *, status_code=200, error=None, from_wh="", to_wh="", tray_no=""
):
    return templates.TemplateResponse(
        request,
        "loans/index.html",
        {
            "user": user,
            "companies": inventory.warehouses(repos, "company"),
            "hospitals": inventory.warehouses(repos, "hospital"),
            "open_loans": loans.open_loans(repos),
            "drafts": loans.draft_loans(repos),
            "error": error,
            "from_wh": from_wh,
            "to_wh": to_wh,
            "tray_no": tray_no,
        },
        status_code=status_code,
    )


@router.get("/loans")
def loan_index(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    return _list_page(request, Repositories(session), user)


@router.post("/loans")
def create_loan(
    request: Request,
    from_wh: str = Form(""),
    to_wh: str = Form(""),
    tray_no: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    try:
        doc = loans.start_loan(repos, from_wh, to_wh, tray_no, user)
    except HANDLED as e:
        return _list_page(
            request, repos, user, status_code=status_of(e), error=str(e), from_wh=from_wh, to_wh=to_wh, tray_no=tray_no
        )
    return RedirectResponse(f"/loans/{doc.id}", status_code=303)


add_document_routes(router, FLOW)
