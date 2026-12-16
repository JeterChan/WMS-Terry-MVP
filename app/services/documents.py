"""Documents (單據): a draft collects scanned lines; submitting turns them into movements."""

from app.models import Document, DocumentLine, Item, User, utcnow
from app.repositories import Repositories
from app.seed import OPENING
from app.services.reasons import MAX_REASON_LENGTH, clean_reason  # noqa: F401  (re-exported)
from app.textutil import has_control_chars
from app.services import inventory
from app.services import catalog
from app.services.catalog import ScanResult
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    InvalidInput,
    NotFound,
    ReasonRequired,
)
from app.services.inventory import MoveSpec

PREFIX = {"inbound": "IN", "baseline": "BASE", "exchange_out": "EXC", "loan": "OUT", "return": "RET"}

# Which kinds of warehouse each document kind moves between: (from kind, to kind).
# Later document kinds add their own entry here.
ROUTES = {
    "inbound": ("supplier", "company"),
    "baseline": ("opening", "company"),
    "exchange_out": ("company", "supplier"),
    "loan": ("company", "hospital"),
    "return": ("hospital", "company"),
}

# Kinds that move loose stock only: they must never carry a tray number.
NO_TRAY_KINDS = ("inbound", "exchange_out")


def paired_company(repos: Repositories, supplier_code: str) -> str:
    """The company warehouse paired with a supplier warehouse."""
    supplier = None if has_control_chars(supplier_code) else repos.warehouses.get(supplier_code)
    if supplier is None or supplier.kind != "supplier" or not supplier.paired_with:
        raise InvalidInput(f"{supplier_code} 不是有配對公司倉庫的原廠倉")
    return supplier.paired_with


def check_route(repos: Repositories, kind: str, from_wh: str, to_wh: str) -> None:
    """Both warehouses must be of the kinds this document kind moves between."""
    if kind in ROUTES:
        for code, expected in zip((from_wh, to_wh), ROUTES[kind]):
            warehouse = None if has_control_chars(code) else repos.warehouses.get(code)
            if warehouse is None or warehouse.kind != expected:
                raise InvalidInput(f"倉庫 {code} 不適用於此單據")


def create_document(
    repos: Repositories,
    kind: str,
    from_wh: str,
    to_wh: str,
    user: User,
    *,
    tray_no: str | None = None,
    loan_id: int | None = None,
    commit: bool = True,
) -> Document:
    if kind not in PREFIX:
        raise InvalidInput(f"未知的單據類型 {kind}")
    if kind in ("baseline", "loan", "return"):
        tray_no = inventory.clean_tray_no(tray_no)
    elif kind in NO_TRAY_KINDS and tray_no is not None:
        raise InvalidInput("此單據類型不使用出貨盤編號")
    check_route(repos, kind, from_wh, to_wh)
    overridden = kind == "inbound" and to_wh != paired_company(repos, from_wh)
    user_id = user.id
    doc = repos.documents.add_numbered(
        kind,
        lambda seq: Document(
            kind=kind,
            number=f"{PREFIX[kind]}-{seq:04d}",
            from_wh=from_wh,
            to_wh=to_wh,
            tray_no=tray_no,
            loan_id=loan_id,
            pairing_overridden=overridden,
            created_by=user_id,
        ),
    )
    if commit:
        repos.commit()
    return doc


def create_inbound(repos: Repositories, supplier: str, company: str | None, user: User) -> Document:
    """New inbound document; the company warehouse defaults to the supplier's paired one."""
    return create_document(repos, "inbound", supplier, company or paired_company(repos, supplier), user)


def paired_supplier(repos: Repositories, company_code: str) -> str:
    """The supplier warehouse that sends its stock into this company warehouse (an exchange goes back to it)."""
    company = None if has_control_chars(company_code) else repos.warehouses.get(company_code)
    if company is None or company.kind != "company":
        raise InvalidInput(f"{company_code} 不是公司倉庫")
    for supplier in repos.warehouses.list("supplier"):
        if supplier.paired_with == company.code:
            return supplier.code
    raise InvalidInput(f"{company_code} 沒有配對的原廠倉")


def create_exchange(repos: Repositories, company: str, user: User) -> Document:
    """New 換貨 document: loose stock of a company warehouse goes back to its paired supplier warehouse."""
    return create_document(repos, "exchange_out", company, paired_supplier(repos, company), user)


def create_baseline(repos: Repositories, company: str, tray_no: str, user: User) -> Document:
    """New 期初 document: the lots scanned into it start the 出貨盤 `tray_no` in a company warehouse."""
    return create_document(repos, "baseline", OPENING, company, user, tray_no=tray_no)


def get_document(repos: Repositories, document_id: int, kind: str) -> Document:
    doc = repos.documents.get(document_id)
    if doc is None or doc.kind != kind:
        raise NotFound("找不到單據")
    return doc


def get_line(repos: Repositories, doc: Document, line_id: int) -> DocumentLine:
    line = repos.documents.get_line(line_id)
    if line is None or line.document_id != doc.id:
        raise NotFound("找不到單據行")
    return line


def list_documents(repos: Repositories, kind: str, limit: int = 50) -> list[Document]:
    return repos.documents.list(kind, limit)


def _require_draft(doc: Document) -> None:
    if doc.status != "draft":
        raise AlreadySubmitted("單據已送出，不能再修改")


def lock_draft(repos: Repositories, doc: Document) -> None:
    """Serialise on the document before writing to it: refuse when it is no longer a draft.

    Every write to a draft (add or confirm a line, edit, delete) and the submit take this lock, so a
    write is either part of what the submit moves or is refused; the lock lasts until the caller
    commits. On refusal the transaction is rolled back and the lock released.
    """
    if not repos.documents.lock_draft(doc):
        repos.rollback()
        raise AlreadySubmitted("單據已送出，不能再修改")


def scan_item(repos: Repositories, scan: ScanResult, reason: str | None) -> Item:
    """The master item a scan belongs to; an item missing from the master needs a reason."""
    if scan.item is not None:
        return scan.item
    if clean_reason(reason) is None:
        raise ReasonRequired("主檔找不到此品項，請填寫原因才能登錄")
    return repos.items.get_or_create_unregistered(scan.data.gtin)


def add_line(
    repos: Repositories,
    doc: Document,
    scan: ScanResult,
    *,
    qty: int = 1,
    reason: str | None = None,
    source: str = "scan",
    source_tray: str | None = None,
    expiry_reason: str | None = None,
) -> DocumentLine:
    """Add a scanned lot to a draft. An item missing from the master needs a reason."""
    _require_draft(doc)
    inventory.check_qty(qty)
    reason = clean_reason(reason)
    item = scan_item(repos, scan, reason)
    lock_draft(repos, doc)
    line = repos.documents.add_line(
        DocumentLine(
            document=doc,
            item_code=item.code,
            lot=scan.data.lot,
            mfg_date=scan.data.mfg_date,
            exp_date=scan.data.exp_date,
            qty=qty,
            source=source,
            source_tray=source_tray,
            reason=reason,
            expiry_reason=expiry_reason,
        )
    )
    repos.commit()
    return line


def bind_and_add_line(
    repos: Repositories, doc: Document, raw: str, item_code: str, user: User, add=None
) -> DocumentLine:
    """Bind the scan's GTIN to an item, then add the scan as a line; a locked document binds nothing.

    `add(repos, doc, scan)` is how the document kind takes a scan in; plain `add_line` by default.
    """
    _require_draft(doc)
    catalog.bind_gtin(repos, catalog.resolve_scan(repos, raw).data.gtin, item_code, user)
    return (add or add_line)(repos, doc, catalog.resolve_scan(repos, raw))


def _require_editable(line: DocumentLine) -> None:
    """A draft's own scan lines can be edited; lines prefilled from a tray follow the tray."""
    _require_draft(line.document)
    if line.source == "prefill":
        raise InvalidInput("帶入行不能修改或刪除")


def lock_line(repos: Repositories, line: DocumentLine) -> DocumentLine:
    """Lock the line's draft document and reload the line; NotFound if another request deleted it."""
    line_id = line.id
    lock_draft(repos, line.document)
    fresh = repos.documents.get_line(line_id)
    if fresh is None:
        repos.rollback()
        raise NotFound("找不到單據行")
    return fresh


def set_qty(repos: Repositories, line: DocumentLine, qty: int) -> None:
    _require_editable(line)
    qty = inventory.check_qty(qty)
    lock_line(repos, line).qty = qty
    repos.commit()


def delete_line(repos: Repositories, line: DocumentLine) -> None:
    _require_editable(line)
    repos.documents.delete_line(lock_line(repos, line))
    repos.commit()


def submit_simple(repos: Repositories, doc: Document, user: User) -> None:
    """Submit an inbound, exchange or baseline document: lock it and move every line to its destination.

    Inbound goes from the supplier warehouse into the company warehouse (loose stock); an exchange
    goes the other way, from the company warehouse's loose stock back to the supplier warehouse;
    baseline goes from 期初 into the company warehouse's 出貨盤.
    """
    if doc.kind not in ("inbound", "exchange_out", "baseline"):
        raise InvalidInput(f"不支援送出 {doc.kind} 單據")
    _require_draft(doc)
    lock_draft(repos, doc)  # from here on the lines cannot change under us
    if not doc.lines:
        repos.rollback()
        raise EmptyDocument("單據沒有任何掃描行，不能送出")
    if not repos.documents.mark_submitted(doc, utcnow()):
        repos.rollback()
        raise AlreadySubmitted("單據已送出")
    inventory.post(
        repos,
        document=doc,
        specs=[
            MoveSpec(
                line.item_code,
                line.lot,
                line.mfg_date,
                line.exp_date,
                line.qty,
                (doc.from_wh, None),
                (doc.to_wh, doc.tray_no),
            )
            for line in doc.lines
        ],
        user=user,
    )
    repos.commit()
