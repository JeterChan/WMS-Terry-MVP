"""Returns (退回單): a loaned 出貨盤 comes back from the hospital; what was not used goes home, the rest is 消耗."""

from app.models import Document, DocumentLine, User, utcnow
from app.repositories import Repositories
from app.seed import CONSUMED
from app.services import documents, inventory
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    InvalidInput,
    NotFound,
    NotSubmitted,
    ReasonRequired,
    ReturnExists,
    StaleDraft,
)
from app.services.inventory import MoveSpec
from app.services.reasons import clean_reason

__all__ = [
    "ReturnExists",
    "NotSubmitted",
    "start_return",
    "set_used",
    "flag_physical_check",
    "discard_draft",
    "submit_return",
    "replenishment_list",
    "get_return",
    "loan_of",
    "parse_id",
    "parse_used",
    "open_loans",
    "draft_returns",
]


def _require_draft(doc: Document) -> None:
    if doc.status != "draft":
        raise AlreadySubmitted.of(doc)


def _require_return(doc: Document) -> None:
    if doc.kind != "return":
        raise InvalidInput("這不是退回單")


def _lock_company_warehouses(repos: Repositories) -> None:
    """Queue behind every loan or return that is being created or submitted (the same order loans use)."""
    repos.warehouses.lock([w.code for w in inventory.warehouses(repos, "company")])


def _shipped(repos: Repositories, loan: Document) -> dict[tuple, int]:
    """What the loan really delivered to the hospital, summed per item, lot and dates.

    Net of corrections: reversals carry the loan's document too, so what moved out of the hospital
    tray is subtracted from what moved in, and a lot that nets to nothing or less is left out.
    """
    shipped: dict[tuple, int] = {}
    place = (loan.to_wh, loan.tray_no)
    for m in repos.movements.by_document(loan.id):
        key = (m.item_code, m.lot, m.mfg_date, m.exp_date)
        if (m.to_wh, m.to_tray) == place:
            shipped[key] = shipped.get(key, 0) + m.qty
        if (m.from_wh, m.from_tray) == place:
            shipped[key] = shipped.get(key, 0) - m.qty
    return {key: qty for key, qty in shipped.items() if qty > 0}


MAX_ID = 2**31 - 1


def parse_id(text: str) -> int:
    """A document id typed or posted in a form: plain ASCII digits within the database's range."""
    if not (text.isascii() and text.isdigit() and len(text) <= 10 and 1 <= int(text) <= MAX_ID):
        raise InvalidInput("請選擇要退回的借出單")
    return int(text)


def parse_used(text: str) -> int:
    """A used count typed into a form: plain ASCII digits, no sign, spaces or control characters."""
    if not (text.isascii() and text.isdigit() and len(text) <= 9):
        raise InvalidInput("用掉件數必須是 0 以上的整數")
    return int(text)


def get_return(repos: Repositories, return_id: int) -> Document:
    return documents.get_document(repos, return_id, "return")


def loan_of(repos: Repositories, doc: Document) -> Document:
    """The loan a return belongs to."""
    _require_return(doc)
    loan = repos.documents.get(doc.loan_id)
    if loan is None:
        raise NotFound("找不到借出單")
    return loan


def start_return(repos: Repositories, loan_id: int, user: User) -> Document:
    """New return for a submitted loan; its lines are what the loan shipped, nothing used yet.

    A loan takes one return only, draft or submitted. Creation queues on the company warehouses, so
    two requests for the same loan cannot both pass the check.
    """
    try:
        _lock_company_warehouses(repos)
        loan = repos.documents.get(loan_id)
        if loan is None or loan.kind != "loan":
            raise NotFound("找不到借出單")
        if loan.status != "submitted":
            raise InvalidInput("借出單尚未送出，不能退回")
        if repos.documents.return_for(loan.id) is not None:
            raise ReturnExists("此借出單已建立退回單")
    except (NotFound, InvalidInput, ReturnExists):
        repos.rollback()
        raise
    doc = documents.create_document(
        repos, "return", loan.to_wh, loan.from_wh, user, tray_no=loan.tray_no, loan_id=loan.id, commit=False
    )
    shipped = _shipped(repos, loan)
    for (item_code, lot, mfg, exp), qty in sorted(shipped.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        repos.documents.add_line(
            DocumentLine(
                document=doc,
                item_code=item_code,
                lot=lot,
                mfg_date=mfg,
                exp_date=exp,
                qty=qty,
                source="prefill",
                used_qty=0,
            )
        )
    repos.commit()
    return doc


def set_used(repos: Repositories, line: DocumentLine, used_qty: int) -> None:
    """How many pieces of this line the hospital used: 0 up to the loaned count."""
    doc = line.document
    _require_return(doc)
    _require_draft(doc)
    if not isinstance(used_qty, int) or isinstance(used_qty, bool) or not 0 <= used_qty <= line.qty:
        raise InvalidInput(f"用掉件數必須是 0 到 {line.qty} 的整數")
    documents.lock_line(repos, line).used_qty = used_qty
    repos.commit()


def flag_physical_check(repos: Repositories, doc: Document, reason: str | None) -> None:
    """「需要實物核對」: the photos were not enough; the reason (required) stays on the document."""
    _require_return(doc)
    _require_draft(doc)
    reason = clean_reason(reason)
    if reason is None:
        raise ReasonRequired("請填寫需要實物核對的原因")
    documents.lock_draft(repos, doc)
    doc.needs_physical_check = True
    doc.physical_check_reason = reason
    repos.commit()


def discard_draft(repos: Repositories, doc: Document) -> None:
    """「丟棄草稿」: the document stays (numbers are never reused) but takes no more writes."""
    _require_return(doc)
    _require_draft(doc)
    documents.lock_draft(repos, doc)
    doc.status = "discarded"
    repos.commit()


def _refuse_if_stale(repos: Repositories, doc: Document) -> None:
    """The draft's lines must still be what the loan delivered (a correction may have changed it)."""
    drafted: dict[tuple, int] = {}
    for line in doc.lines:
        key = (line.item_code, line.lot, line.mfg_date, line.exp_date)
        drafted[key] = drafted.get(key, 0) + line.qty
    if drafted != _shipped(repos, loan_of(repos, doc)):
        raise StaleDraft("借出單的內容在開單後有更正，請丟棄草稿後重新建立退回單")


def submit_return(repos: Repositories, doc: Document, user: User) -> None:
    """Lock the return; per line the unused pieces go back to the company warehouse's tray, the used ones to 已使用."""
    _require_return(doc)
    _require_draft(doc)
    try:
        _lock_company_warehouses(repos)
        documents.lock_draft(repos, doc)
        if not doc.lines:
            raise EmptyDocument("單據沒有任何行，不能送出")
        _refuse_if_stale(repos, doc)
        if not repos.documents.mark_submitted(doc, utcnow()):
            raise AlreadySubmitted("單據已送出")
    except (AlreadySubmitted, EmptyDocument, StaleDraft):
        repos.rollback()
        raise
    specs = []
    for line in doc.lines:
        used = line.used_qty or 0
        for qty, to in ((line.qty - used, (doc.to_wh, doc.tray_no)), (used, (CONSUMED, None))):
            if qty > 0:
                specs.append(
                    MoveSpec(line.item_code, line.lot, line.mfg_date, line.exp_date, qty, (doc.from_wh, doc.tray_no), to)
                )
    inventory.post(repos, document=doc, specs=specs, user=user)
    repos.commit()


def replenishment_list(repos: Repositories, doc: Document) -> list[tuple[str, str, str | None, int]]:
    """What this return consumed, per item and lot: (item code, item name, lot, pieces), for restocking."""
    _require_return(doc)
    if doc.status != "submitted":
        raise NotSubmitted("退回單尚未送出，還沒有補貨清單")
    totals: dict[tuple[str, str | None], int] = {}
    for m in repos.movements.by_document(doc.id):
        key = (m.item_code, m.lot)
        if m.to_wh == CONSUMED:
            totals[key] = totals.get(key, 0) + m.qty
        if m.from_wh == CONSUMED:  # a reversed consumption is no longer consumed
            totals[key] = totals.get(key, 0) - m.qty
    return [
        (code, repos.items.get(code).name, lot, qty)
        for (code, lot), qty in sorted(totals.items(), key=lambda kv: (kv[0][0], kv[0][1] or ""))
        if qty > 0
    ]


def open_loans(repos: Repositories) -> list[Document]:
    """Submitted loans without a submitted return: the ones a return can still be made for."""
    return repos.documents.open_loans()


def draft_returns(repos: Repositories) -> list[Document]:
    return repos.documents.list("return", status="draft")
