from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import Document, User
from app.repositories import Repositories
from app.services import documents, photos, returns
from app.web.document_flow import HANDLED, DocId, LineId, status_of
from app.web.photo_routes import add_photo_upload_route
from app.web.templating import templates

router = APIRouter()


def _list_page(request: Request, repos: Repositories, user: User, *, status_code=200, error=None):
    drafts = returns.draft_returns(repos)
    return templates.TemplateResponse(
        request,
        "returns/index.html",
        {
            "user": user,
            "open_loans": returns.open_loans(repos),
            "draft_for": {d.loan_id: d for d in drafts},
            "drafts": drafts,
            "submitted": documents.list_documents(repos, "return", 20),
            "error": error,
        },
        status_code=status_code,
    )


def _detail_page(request: Request, repos: Repositories, user: User, doc: Document, *, status_code=200, error=None):
    store = request.app.state.photo_store
    loan = returns.loan_of(repos, doc)
    return templates.TemplateResponse(
        request,
        "returns/detail.html",
        {
            "user": user,
            "doc": doc,
            "loan": loan,
            "loan_photos": photos.photo_views(repos, store, loan),
            "return_photos": photos.photo_views(repos, store, doc),
            "hx": "HX-Request" in request.headers,  # the used counts save in place
            "error": error,
        },
        status_code=status_code,
    )


def _refuse_photos(request, repos, user, doc, status_code, message):
    return _detail_page(request, repos, user, doc, status_code=status_code, error=message)


add_photo_upload_route(router, "/returns", "return", _refuse_photos)


@router.get("/returns")
def return_index(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    return _list_page(request, Repositories(session), user)


@router.post("/returns")
def create_return(
    request: Request,
    loan_id: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    try:
        doc = returns.start_return(repos, returns.parse_id(loan_id), user)
    except HANDLED as e:
        return _list_page(request, repos, user, status_code=status_of(e), error=str(e))
    return RedirectResponse(f"/returns/{doc.id}", status_code=303)


@router.get("/returns/{doc_id}")
def return_detail(
    request: Request, doc_id: DocId, user: User = Depends(current_user), session: Session = Depends(get_session)
):
    repos = Repositories(session)
    return _detail_page(request, repos, user, returns.get_return(repos, doc_id))


@router.post("/returns/{doc_id}/lines/{line_id}/used")
def set_used(
    request: Request,
    doc_id: DocId,
    line_id: LineId,
    used: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = returns.get_return(repos, doc_id)
    line = documents.get_line(repos, doc, line_id)
    try:
        returns.set_used(repos, line, returns.parse_used(used))
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=status_of(e), error=str(e))
    return RedirectResponse(f"/returns/{doc.id}", status_code=303)


@router.post("/returns/{doc_id}/physical-check")
def physical_check(
    request: Request,
    doc_id: DocId,
    reason: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = returns.get_return(repos, doc_id)
    try:
        returns.flag_physical_check(repos, doc, reason)
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=status_of(e), error=str(e))
    return RedirectResponse(f"/returns/{doc.id}", status_code=303)


@router.post("/returns/{doc_id}/discard")
def discard(
    request: Request,
    doc_id: DocId,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = returns.get_return(repos, doc_id)
    try:
        returns.discard_draft(repos, doc)
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=status_of(e), error=str(e))
    return RedirectResponse("/returns", status_code=303)


@router.post("/returns/{doc_id}/submit")
def submit(
    request: Request,
    doc_id: DocId,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = returns.get_return(repos, doc_id)
    try:
        returns.submit_return(repos, doc, user)
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=status_of(e), error=str(e))
    return RedirectResponse(f"/returns/{doc.id}", status_code=303)


@router.get("/returns/{doc_id}/replenishment")
def replenishment(
    request: Request, doc_id: DocId, user: User = Depends(current_user), session: Session = Depends(get_session)
):
    repos = Repositories(session)
    doc = returns.get_return(repos, doc_id)
    try:
        rows = returns.replenishment_list(repos, doc)
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=status_of(e), error=str(e))
    return templates.TemplateResponse(
        request, "returns/replenishment.html", {"user": user, "doc": doc, "rows": rows}
    )
