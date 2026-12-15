from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.gs1 import GS1Error
from app.models import Document, User
from app.repositories import Repositories
from app.services import catalog, documents, inventory
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    GtinConflict,
    InvalidInput,
    NotFound,
    ReasonRequired,
)
from app.web.templating import templates

router = APIRouter()

KIND = "inbound"
BIND_RESULT_LIMIT = 20
DocId = Annotated[int, Path(ge=1, le=2**31 - 1)]
LineId = Annotated[int, Path(ge=1, le=2**31 - 1)]

# Business errors and the HTTP status they are shown with.
STATUS = {
    GS1Error: 400,
    InvalidInput: 400,
    ReasonRequired: 400,
    EmptyDocument: 400,
    NotFound: 400,  # e.g. a bind request for an item that is not in the master
    AlreadySubmitted: 409,
    GtinConflict: 409,
}
HANDLED = tuple(STATUS)


def _status_of(exc: Exception) -> int:
    return next(code for cls, code in STATUS.items() if isinstance(exc, cls))


def _form_page(request: Request, repos: Repositories, user: User, *, status_code=200, error=None):
    return templates.TemplateResponse(
        request,
        "inbound/index.html",
        {
            "user": user,
            "suppliers": inventory.warehouses(repos, "supplier"),
            "companies": inventory.warehouses(repos, "company"),
            "documents": documents.list_documents(repos, KIND),
            "error": error,
        },
        status_code=status_code,
    )


def _detail_page(
    request: Request,
    repos: Repositories,
    user: User,
    doc: Document,
    *,
    status_code: int = 200,
    error: str | None = None,
    pending: str = "",
    q: str = "",
    reason: str = "",
):
    """The document page; with `pending` it also shows the bind / unregistered panel for that scan."""
    pending_scan = None
    if pending:
        try:
            resolved = catalog.resolve_scan(repos, pending)
            pending_scan = resolved if resolved.item is None else None
        except GS1Error as e:
            error = error or str(e)
    return templates.TemplateResponse(
        request,
        "inbound/detail.html",
        {
            "user": user,
            "doc": doc,
            "paired": documents.paired_company(repos, doc.from_wh),
            "error": error,
            "pending": pending if pending_scan else "",
            "pending_scan": pending_scan,
            "q": q,
            "reason": reason,
            "items": catalog.search_items(repos, q, limit=BIND_RESULT_LIMIT) if pending_scan else [],
        },
        status_code=status_code,
    )


def _back(doc: Document) -> RedirectResponse:
    return RedirectResponse(f"/inbound/{doc.id}", status_code=303)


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
        return _form_page(request, repos, user, status_code=_status_of(e), error=str(e))
    return _back(doc)


@router.get("/inbound/{doc_id}")
def inbound_detail(
    request: Request,
    doc_id: DocId,
    pending: str = "",
    q: str = "",
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, KIND)
    return _detail_page(request, repos, user, doc, pending=pending, q=q.strip())


@router.post("/inbound/{doc_id}/scan")
def scan_line(
    request: Request,
    doc_id: DocId,
    raw: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, KIND)
    try:
        result = catalog.resolve_scan(repos, raw)
        if result.item is None:  # first time this GTIN is seen: bind it or register it as unlisted
            return _detail_page(request, repos, user, doc, pending=raw)
        documents.add_line(repos, doc, result)
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=_status_of(e), error=str(e))
    return _back(doc)


@router.post("/inbound/{doc_id}/bind")
def bind_and_add(
    request: Request,
    doc_id: DocId,
    raw: str = Form(""),
    item_code: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, KIND)
    try:
        catalog.bind_gtin(repos, catalog.resolve_scan(repos, raw).data.gtin, item_code, user)
        documents.add_line(repos, doc, catalog.resolve_scan(repos, raw))
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=_status_of(e), error=str(e), pending=raw)
    return _back(doc)


@router.post("/inbound/{doc_id}/unregistered")
def add_unregistered(
    request: Request,
    doc_id: DocId,
    raw: str = Form(""),
    reason: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, KIND)
    try:
        documents.add_line(repos, doc, catalog.resolve_scan(repos, raw), reason=reason)
    except HANDLED as e:
        return _detail_page(
            request, repos, user, doc, status_code=_status_of(e), error=str(e), pending=raw, reason=reason
        )
    return _back(doc)


@router.post("/inbound/{doc_id}/lines/{line_id}/qty")
def change_qty(
    request: Request,
    doc_id: DocId,
    line_id: LineId,
    qty: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, KIND)
    line = documents.get_line(repos, doc, line_id)
    try:
        documents.set_qty(repos, line, inventory.parse_qty(qty))
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=_status_of(e), error=str(e))
    return _back(doc)


@router.post("/inbound/{doc_id}/lines/{line_id}/delete")
def delete_line(
    request: Request,
    doc_id: DocId,
    line_id: LineId,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, KIND)
    line = documents.get_line(repos, doc, line_id)
    try:
        documents.delete_line(repos, line)
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=_status_of(e), error=str(e))
    return _back(doc)


@router.post("/inbound/{doc_id}/submit")
def submit(
    request: Request,
    doc_id: DocId,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, KIND)
    try:
        documents.submit_simple(repos, doc, user)
    except HANDLED as e:
        return _detail_page(request, repos, user, doc, status_code=_status_of(e), error=str(e))
    return _back(doc)
