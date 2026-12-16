from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import Document, User
from app.repositories import Repositories
from app.services import documents, inventory, loans
from app.web.document_flow import HANDLED, DocId, Flow, LineId, add_document_routes, detail_page, done, status_of
from app.web.photo_routes import add_photo_upload_route
from app.web.templating import templates

router = APIRouter()

GROUP_HEADS = {"act": "要處理", "pending": "還沒掃到", "added": "本次補入", "done": "已確認", "removed": "已移出"}


def _group_of(line, today) -> tuple[str, str]:
    """Which part of the list a draft line belongs to, and its short status."""
    if line.removed:
        return "removed", ""
    if loans.expiry_warning(line.exp_date, today):
        return "act", "效期不足"
    if line.source != "prefill":
        return "added", ""
    if line.confirmed_qty < line.qty:
        return "pending", f"差 {line.qty - line.confirmed_qty} 件"
    return "done", ""


def _page_extras(repos: Repositories, doc: Document) -> dict:
    """Loan page variables: the 移出此件 reasons and, on a draft, the line groups, the progress of the
    rescan and what the tray lacks since its last shipment."""
    extras: dict = {"remove_reasons": loans.REMOVE_REASONS, "shortfall": [], "last_loan": None, "groups": {}}
    if doc.status != "draft":
        return extras
    extras["last_loan"] = loans.last_shipped_loan(repos, doc.from_wh, doc.tray_no)
    extras["shortfall"] = loans.shortfall(repos, doc.from_wh, doc.tray_no)
    today = loans.taipei_today()
    placed = {line.id: _group_of(line, today) for line in doc.lines}
    seen: set[str] = set()
    for line_id, (key, status) in placed.items():
        head = ""
        if key not in seen:
            seen.add(key)
            head = f"{GROUP_HEADS[key]}（{sum(k == key for k, _ in placed.values())}）"
        extras["groups"][line_id] = {"key": key, "status": status, "head": head}
    counted = [l for l in doc.lines if l.source == "prefill" and placed[l.id][0] in ("pending", "done")]
    extras["progress"] = {
        "done": sum(l.confirmed_qty for l in counted),
        "total": sum(l.qty for l in counted),
        "expiring": sum(key == "act" for key, _ in placed.values()),
    }
    return extras


FLOW = Flow(
    kind="loan",
    prefix="/loans",
    list_label="借出單列表",
    add_scan=loans.add_loan_scan,
    submit=loans.submit_loan,
    scan_options=True,
    page_extras=_page_extras,
    photos=True,
    template="loans/detail.html",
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


@router.post("/loans/{doc_id}/lines/{line_id}/remove")
def remove_line(
    request: Request,
    doc_id: DocId,
    line_id: LineId,
    reason: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, "loan")
    try:
        loans.remove_line(repos, documents.get_line(repos, doc, line_id), reason)
    except HANDLED as e:
        return detail_page(request, repos, user, FLOW, doc, status_code=status_of(e), error=str(e))
    return done(request, FLOW, doc)


@router.post("/loans/{doc_id}/lines/{line_id}/undo")
def undo_scan(
    request: Request,
    doc_id: DocId,
    line_id: LineId,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, "loan")
    try:
        loans.undo_scan(repos, documents.get_line(repos, doc, line_id))
    except HANDLED as e:
        return detail_page(request, repos, user, FLOW, doc, status_code=status_of(e), error=str(e))
    return done(request, FLOW, doc)


@router.post("/loans/{doc_id}/discard")
def discard_draft(
    request: Request,
    doc_id: DocId,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    doc = documents.get_document(repos, doc_id, "loan")
    try:
        loans.discard_draft(repos, doc)
    except HANDLED as e:
        return detail_page(request, repos, user, FLOW, doc, status_code=status_of(e), error=str(e))
    return RedirectResponse("/loans", status_code=303)


def _refuse_photos(request, repos, user, doc, status_code, message):
    return detail_page(request, repos, user, FLOW, doc, status_code=status_code, error=message)


add_photo_upload_route(router, "/loans", "loan", _refuse_photos)
add_document_routes(router, FLOW)
