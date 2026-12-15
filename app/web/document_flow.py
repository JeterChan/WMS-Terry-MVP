"""The scan-and-submit page flow shared by every scanned document kind (inbound, baseline, loan).

A document page lists its scanned lines and offers scan, bind, unregistered, quantity edit,
line delete and submit. `add_document_routes` registers those routes under a kind's URL prefix.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.gs1 import GS1Error
from app.models import Document, User
from app.repositories import Repositories
from app.services import catalog, documents, inventory, photos
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    ExpiryReasonRequired,
    GtinConflict,
    InvalidInput,
    NotFound,
    NotSubmitted,
    ReasonRequired,
    ReturnExists,
    TrayAtHospital,
    WrongSourceWarehouse,
)
from app.web.templating import templates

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
    TrayAtHospital: 409,
    ReturnExists: 409,
    NotSubmitted: 409,
    WrongSourceWarehouse: 409,
}
HANDLED = tuple(STATUS)


def status_of(exc: Exception) -> int:
    return next(code for cls, code in STATUS.items() if isinstance(exc, cls))


@dataclass(frozen=True)
class Flow:
    kind: str  # document kind, e.g. "inbound"
    prefix: str  # URL prefix, e.g. "/inbound"
    list_label: str  # e.g. "入庫單列表"
    # How the kind takes a scan in and submits; plain lines and submit_simple when left out.
    add_scan: Callable | None = None  # (repos, doc, scan_result, *, reason=None) -> line
    submit: Callable | None = None  # (repos, doc, user) -> None
    # Kinds with loan rules take `expiry_reason` and `source_tray` options on a scan.
    scan_options: bool = False
    # Extra template variables for the document page: (repos, doc) -> dict.
    page_extras: Callable | None = None
    # The page shows (and, on a draft, takes) photos.
    photos: bool = False


def detail_page(
    request: Request,
    repos: Repositories,
    user: User,
    flow: Flow,
    doc: Document,
    *,
    status_code: int = 200,
    error: str | None = None,
    pending: str = "",
    q: str = "",
    reason: str = "",
    expiry_raw: str = "",
    source_tray: str = "",
):
    """The document page; with `pending` it also shows the bind / unregistered panel for that scan.

    `expiry_raw` is a scan waiting for its expiry reason; `source_tray` is kept in the scan form.
    """
    pending_scan = None
    if pending:
        try:
            resolved = catalog.resolve_scan(repos, pending)
            pending_scan = resolved if resolved.item is None else None
        except GS1Error as e:
            error = error or str(e)
    expiry_scan = None
    if expiry_raw:
        try:
            expiry_scan = catalog.resolve_scan(repos, expiry_raw)
        except GS1Error:
            expiry_raw = ""
    return templates.TemplateResponse(
        request,
        "documents/detail.html",
        {
            **(flow.page_extras(repos, doc) if flow.page_extras else {}),
            "user": user,
            "doc": doc,
            "flow": flow,
            "paired": documents.paired_company(repos, doc.from_wh) if doc.kind == "inbound" else None,
            "error": error,
            "pending": pending if pending_scan else "",
            "pending_scan": pending_scan,
            "q": q,
            "reason": reason,
            "expiry_raw": expiry_raw,
            "expiry_scan": expiry_scan,
            "source_tray": source_tray,
            "photos": photos.photo_views(repos, request.app.state.photo_store, doc) if flow.photos else [],
            "items": catalog.search_items(repos, q, limit=BIND_RESULT_LIMIT) if pending_scan else [],
        },
        status_code=status_code,
    )


def add_document_routes(router: APIRouter, flow: Flow) -> None:
    """Register detail, scan, bind, unregistered, qty, delete and submit under flow.prefix."""
    prefix, kind = flow.prefix, flow.kind
    add_scan = flow.add_scan or documents.add_line
    submit_doc = flow.submit or documents.submit_simple

    def back(doc: Document) -> RedirectResponse:
        return RedirectResponse(f"{prefix}/{doc.id}", status_code=303)

    def options(expiry_reason: str, source_tray: str) -> dict:
        """The loan-rule fields of a scan form, as keyword arguments for the kind's add_scan."""
        given = {"expiry_reason": expiry_reason, "source_tray": source_tray}
        given = {name: value for name, value in given.items() if value != ""}
        if given and not flow.scan_options:
            raise InvalidInput("此單據不支援效期原因或來源出貨盤")
        return given

    def refuse(request, repos, user, doc, e, raw, source_tray, *, reason="", pending=""):
        """The page after a refused scan; one waiting for its expiry reason gets that panel, not the bind panel."""
        waiting = isinstance(e, ExpiryReasonRequired)
        return detail_page(
            request,
            repos,
            user,
            flow,
            doc,
            status_code=status_of(e),
            error=str(e),
            pending="" if waiting else pending,
            reason=reason,
            expiry_raw=raw if waiting else "",
            source_tray=source_tray,
        )

    @router.get(prefix + "/{doc_id}")
    def detail(
        request: Request,
        doc_id: DocId,
        pending: str = "",
        q: str = "",
        source_tray: str = "",
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = documents.get_document(repos, doc_id, kind)
        return detail_page(request, repos, user, flow, doc, pending=pending, q=q.strip(), source_tray=source_tray)

    @router.post(prefix + "/{doc_id}/scan")
    def scan_line(
        request: Request,
        doc_id: DocId,
        raw: str = Form(""),
        expiry_reason: str = Form(""),
        source_tray: str = Form(""),
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = documents.get_document(repos, doc_id, kind)
        try:
            opts = options(expiry_reason, source_tray)
            result = catalog.resolve_scan(repos, raw)
            if result.item is None:  # first time this GTIN is seen: bind it or register it as unlisted
                return detail_page(request, repos, user, flow, doc, pending=raw, source_tray=source_tray)
            add_scan(repos, doc, result, **opts)
        except HANDLED as e:
            return refuse(request, repos, user, doc, e, raw, source_tray)
        return back(doc)

    @router.post(prefix + "/{doc_id}/bind")
    def bind_and_add(
        request: Request,
        doc_id: DocId,
        raw: str = Form(""),
        item_code: str = Form(""),
        expiry_reason: str = Form(""),
        source_tray: str = Form(""),
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = documents.get_document(repos, doc_id, kind)
        try:
            opts = options(expiry_reason, source_tray)
            documents.bind_and_add_line(
                repos, doc, raw, item_code, user, add=lambda r, d, scan: add_scan(r, d, scan, **opts)
            )
        except HANDLED as e:
            return refuse(request, repos, user, doc, e, raw, source_tray, pending=raw)
        return back(doc)

    @router.post(prefix + "/{doc_id}/unregistered")
    def add_unregistered(
        request: Request,
        doc_id: DocId,
        raw: str = Form(""),
        reason: str = Form(""),
        expiry_reason: str = Form(""),
        source_tray: str = Form(""),
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = documents.get_document(repos, doc_id, kind)
        try:
            opts = options(expiry_reason, source_tray)
            add_scan(repos, doc, catalog.resolve_scan(repos, raw), reason=reason, **opts)
        except HANDLED as e:
            return refuse(request, repos, user, doc, e, raw, source_tray, reason=reason, pending=raw)
        return back(doc)

    @router.post(prefix + "/{doc_id}/lines/{line_id}/qty")
    def change_qty(
        request: Request,
        doc_id: DocId,
        line_id: LineId,
        qty: str = Form(""),
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = documents.get_document(repos, doc_id, kind)
        line = documents.get_line(repos, doc, line_id)
        try:
            documents.set_qty(repos, line, inventory.parse_qty(qty))
        except HANDLED as e:
            return detail_page(request, repos, user, flow, doc, status_code=status_of(e), error=str(e))
        return back(doc)

    @router.post(prefix + "/{doc_id}/lines/{line_id}/delete")
    def delete_line(
        request: Request,
        doc_id: DocId,
        line_id: LineId,
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = documents.get_document(repos, doc_id, kind)
        line = documents.get_line(repos, doc, line_id)
        try:
            documents.delete_line(repos, line)
        except HANDLED as e:
            return detail_page(request, repos, user, flow, doc, status_code=status_of(e), error=str(e))
        return back(doc)

    @router.post(prefix + "/{doc_id}/submit")
    def submit(
        request: Request,
        doc_id: DocId,
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = documents.get_document(repos, doc_id, kind)
        try:
            submit_doc(repos, doc, user)
        except HANDLED as e:
            return detail_page(request, repos, user, flow, doc, status_code=status_of(e), error=str(e))
        return back(doc)
