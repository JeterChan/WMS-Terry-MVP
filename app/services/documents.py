"""Documents (單據): a draft collects scanned lines; submitting turns them into movements."""

from app.models import Document, DocumentLine, User, utcnow
from app.repositories import Repositories
from app.seed import OPENING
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
ROUTES = {"inbound": ("supplier", "company"), "baseline": ("opening", "company")}

# Kinds that move loose stock only: they must never carry a tray number.
NO_TRAY_KINDS = ("inbound", "exchange_out")

MAX_REASON_LENGTH = 500


def paired_company(repos: Repositories, supplier_code: str) -> str:
    """The company warehouse paired with a supplier warehouse."""
    supplier = None if has_control_chars(supplier_code) else repos.warehouses.get(supplier_code)
    if supplier is None or supplier.kind != "supplier" or not supplier.paired_with:
        raise InvalidInput(f"{supplier_code} 不是有配對公司倉庫的原廠倉")
    return supplier.paired_with


def create_document(
    repos: Repositories,
    kind: str,
    from_wh: str,
    to_wh: str,
    user: User,
    *,
    tray_no: str | None = None,
    loan_id: int | None = None,
) -> Document:
    if kind not in PREFIX:
        raise InvalidInput(f"未知的單據類型 {kind}")
    if kind == "baseline":
        tray_no = inventory.clean_tray_no(tray_no)
    elif kind in NO_TRAY_KINDS and tray_no is not None:
        raise InvalidInput("此單據類型不使用出貨盤編號")
    if kind in ROUTES:
        for code, expected in zip((from_wh, to_wh), ROUTES[kind]):
            warehouse = None if has_control_chars(code) else repos.warehouses.get(code)
            if warehouse is None or warehouse.kind != expected:
                raise InvalidInput(f"倉庫 {code} 不適用於此單據")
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
    repos.commit()
    return doc


def create_inbound(repos: Repositories, supplier: str, company: str | None, user: User) -> Document:
    """New inbound document; the company warehouse defaults to the supplier's paired one."""
    return create_document(repos, "inbound", supplier, company or paired_company(repos, supplier), user)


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


def _clean_reason(reason: str | None) -> str | None:
    reason = (reason or "").strip()
    if has_control_chars(reason):
        raise InvalidInput("原因不可包含控制字元")
    if len(reason) > MAX_REASON_LENGTH:
        raise InvalidInput(f"原因不可超過 {MAX_REASON_LENGTH} 字")
    return reason or None


def add_line(
    repos: Repositories,
    doc: Document,
    scan: ScanResult,
    *,
    qty: int = 1,
    reason: str | None = None,
    source: str = "scan",
    source_tray: str | None = None,
) -> DocumentLine:
    """Add a scanned lot to a draft. An item missing from the master needs a reason."""
    _require_draft(doc)
    inventory.check_qty(qty)
    reason = _clean_reason(reason)
    item = scan.item
    if item is None:
        if reason is None:
            raise ReasonRequired("主檔找不到此品項，請填寫原因才能登錄")
        item = repos.items.get_or_create_unregistered(scan.data.gtin)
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
        )
    )
    repos.commit()
    return line


def bind_and_add_line(
    repos: Repositories, doc: Document, raw: str, item_code: str, user: User
) -> DocumentLine:
    """Bind the scan's GTIN to an item, then add the scan as a line; a locked document binds nothing."""
    _require_draft(doc)
    catalog.bind_gtin(repos, catalog.resolve_scan(repos, raw).data.gtin, item_code, user)
    return add_line(repos, doc, catalog.resolve_scan(repos, raw))


def set_qty(repos: Repositories, line: DocumentLine, qty: int) -> None:
    _require_draft(line.document)
    line.qty = inventory.check_qty(qty)
    repos.commit()


def delete_line(repos: Repositories, line: DocumentLine) -> None:
    _require_draft(line.document)
    repos.documents.delete_line(line)
    repos.commit()


def submit_simple(repos: Repositories, doc: Document, user: User) -> None:
    """Submit an inbound or baseline document: lock it and move every line to its destination.

    Inbound goes from the supplier warehouse into the company warehouse (loose stock); baseline
    goes from 期初 into the company warehouse's 出貨盤.
    """
    if doc.kind not in ("inbound", "baseline"):
        raise InvalidInput(f"不支援送出 {doc.kind} 單據")
    _require_draft(doc)
    if not doc.lines:
        raise EmptyDocument("單據沒有任何掃描行，不能送出")
    if not repos.documents.mark_submitted(doc, utcnow()):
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
