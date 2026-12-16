"""Loans (借出單): one 出貨盤 shipped once from a company warehouse to a hospital warehouse."""

from datetime import date, datetime, timedelta, timezone

from app.models import Document, DocumentLine, User, utcnow
from app.repositories import LotBalance, Repositories
from app.services import documents, inventory
from app.services.catalog import ScanResult
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    ExpiringSoon,
    InvalidInput,
    StaleDraft,
    TrayAtHospital,
    WrongSourceWarehouse,
)
from app.services.inventory import MoveSpec


REMOVE_REASONS = ("效期換貨", "破損", "挪到其他出貨盤", "其他")


def add_one_year(day: date) -> date:
    """The same calendar day one year later; 2/29 becomes 2/28."""
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day.replace(year=day.year + 1, day=28)


def expiry_warning(exp_date: date | None, today: date) -> bool:
    """True when the expiry is earlier than today plus one year. No expiry date: nothing to check."""
    return exp_date is not None and exp_date < add_one_year(today)


def _require_draft(loan: Document) -> None:
    if loan.status != "draft":
        raise AlreadySubmitted.of(loan)


def _refuse_if_at_hospital(repos: Repositories, tray_no: str) -> None:
    """A tray still holding stock in a hospital warehouse is out on loan and cannot go out again."""
    at = [
        h.code
        for h in inventory.warehouses(repos, "hospital")
        if any(b.qty > 0 for b in inventory.content(repos, h.code, tray_no))
    ]
    if at:
        raise TrayAtHospital(tray_no, "、".join(at))


def start_loan(repos: Repositories, from_wh: str, to_wh: str, tray_no: str, user: User) -> Document:
    """New loan for one tray; its lines start as what the tray holds in the company warehouse now."""
    tray_no = inventory.clean_tray_no(tray_no)
    documents.check_route(repos, "loan", from_wh, to_wh)
    _refuse_if_at_hospital(repos, tray_no)
    doc = documents.create_document(repos, "loan", from_wh, to_wh, user, tray_no=tray_no, commit=False)
    for b in inventory.tray_content(repos, from_wh, doc.tray_no):
        if b.qty > 0:
            repos.documents.add_line(
                DocumentLine(
                    document=doc,
                    item_code=b.item_code,
                    lot=b.lot,
                    mfg_date=b.mfg_date,
                    exp_date=b.exp_date,
                    qty=b.qty,
                    source="prefill",
                )
            )
    repos.commit()
    return doc


def _refuse_if_held_elsewhere(repos: Repositories, loan: Document, item_code: str, lot: str | None) -> None:
    """A lot the source warehouse has none of, while another company warehouse holds it, is refused.

    Found in neither (or still held by the source): allowed, the ledger may be incomplete (negative
    sums are tolerated). A refusal rolls back, releasing the draft lock and dropping anything the
    scan had started (such as a placeholder item).
    """
    if lot is None or inventory.lot_qty(repos, loan.from_wh, item_code, lot) > 0:
        return
    for other in inventory.warehouses(repos, "company"):
        if other.code != loan.from_wh and inventory.lot_qty(repos, other.code, item_code, lot) > 0:
            repos.rollback()
            raise WrongSourceWarehouse(loan.from_wh, other.code)


def _clean_source_tray(loan: Document, source_tray: str | None) -> str | None:
    """The 出貨盤 a piece is borrowed from: blank means loose stock; it cannot be the loan's own tray."""
    if source_tray is None or not source_tray.strip():
        return None
    source_tray = inventory.clean_tray_no(source_tray)
    if source_tray == loan.tray_no:
        raise InvalidInput("來源出貨盤不能是這張借出單的出貨盤")
    return source_tray


def taipei_today() -> date:
    """Today's date on a Taiwan wall calendar (no daylight saving time)."""
    return datetime.now(timezone(timedelta(hours=8))).date()


def add_loan_scan(
    repos: Repositories,
    loan: Document,
    scan: ScanResult,
    *,
    reason: str | None = None,
    source_tray: str | None = None,
    today: date | None = None,
) -> DocumentLine:
    """Take one scanned piece into a loan.

    A piece expiring within a year is refused.
    A piece of a prefilled item+lot that is not fully confirmed yet only raises that line's
    confirmed count; anything else becomes a new line taken from loose stock, or, with a
    `source_tray`, from that other 出貨盤 of the same company warehouse (cross-tray borrowing).
    """
    _require_draft(loan)
    source_tray = _clean_source_tray(loan, source_tray)
    if expiry_warning(scan.data.exp_date, today or taipei_today()):
        raise ExpiringSoon("效期剩不到一年，不得借出，請換貨")
    item_code = documents.scan_item(repos, scan, reason).code
    documents.lock_draft(repos, loan)  # a confirmation counts only while the loan is a draft
    if source_tray is None:  # a borrowed piece is always an addition, never a confirmation
        for line in loan.lines:
            if (
                line.source == "prefill"
                and not line.removed
                and (line.item_code, line.lot) == (item_code, scan.data.lot)
                and repos.documents.confirm_one(line)
            ):
                repos.commit()
                return line
    _refuse_if_held_elsewhere(repos, loan, item_code, scan.data.lot)
    return documents.add_line(repos, loan, scan, reason=reason, source_tray=source_tray)


def remove_line(repos: Repositories, line: DocumentLine, reason: str | None) -> None:
    """「移出此件」: a prefilled line stays out of the shipment; on submit it goes to loose stock.

    The reason must be one of REMOVE_REASONS and stays on the line.
    """
    loan = line.document
    if loan.kind != "loan":
        raise InvalidInput("只有借出單的行可以移出")
    _require_draft(loan)
    if reason not in REMOVE_REASONS:
        raise InvalidInput("請選擇移出原因：" + "、".join(REMOVE_REASONS))
    if line.source != "prefill":
        raise InvalidInput("只有帶入行可以移出")
    fresh = documents.lock_line(repos, line)  # AlreadySubmitted / NotFound when it changed meanwhile
    if fresh.removed:
        repos.rollback()
        raise InvalidInput("這一行已經移出")
    fresh.removed = True
    fresh.reason = reason
    repos.commit()


def _refuse_if_expiring(loan: Document, today: date) -> None:
    expiring = [
        f"{line.item_code} 批號 {line.lot or '（無）'}（效期 {line.exp_date}）"
        for line in loan.lines
        if not line.removed and expiry_warning(line.exp_date, today)
    ]
    if expiring:
        raise ExpiringSoon("效期剩不到一年，不得借出，請先移出或刪除：" + "、".join(expiring))


def _refuse_if_stale(repos: Repositories, loan: Document) -> None:
    """The prefilled lines (removed ones included, they still leave the tray) must match what the tray holds now."""
    prefilled: dict[tuple[str, str | None], int] = {}
    for line in loan.lines:
        if line.source == "prefill":
            key = (line.item_code, line.lot)
            prefilled[key] = prefilled.get(key, 0) + line.qty
    held: dict[tuple[str, str | None], int] = {}
    for b in inventory.tray_content(repos, loan.from_wh, loan.tray_no):
        if b.qty > 0:
            key = (b.item_code, b.lot)
            held[key] = held.get(key, 0) + b.qty
    if prefilled != held:
        raise StaleDraft("出貨盤的內容在開單後有變動，請丟棄草稿後重新開立")


def submit_loan(repos: Repositories, loan: Document, user: User, *, today: date | None = None) -> None:
    """Lock the loan and move every line from the company warehouse to the hospital warehouse.

    Refused while any line still being shipped expires within a year, however it got onto the loan.
    """
    if loan.kind != "loan":
        raise InvalidInput(f"不支援送出 {loan.kind} 單據")
    _require_draft(loan)
    # Loans of one tray may be submitted at the same moment from different drafts. Queue them on the
    # company warehouses first, so the "tray is at a hospital" check below sees every earlier submit;
    # then queue on this loan, so its lines cannot change while they are shipped.
    try:
        repos.warehouses.lock([w.code for w in inventory.warehouses(repos, "company")])
        documents.lock_draft(repos, loan)
        if not loan.lines:
            raise EmptyDocument("單據沒有任何行，不能送出")
        if all(line.removed for line in loan.lines):
            raise EmptyDocument("單據沒有任何要出貨的行，不能送出")
        _refuse_if_at_hospital(repos, loan.tray_no)
        _refuse_if_stale(repos, loan)
        _refuse_if_expiring(loan, today or taipei_today())
        if not repos.documents.mark_submitted(loan, utcnow()):
            raise AlreadySubmitted("單據已送出")
    except (TrayAtHospital, AlreadySubmitted, EmptyDocument, ExpiringSoon, StaleDraft):
        repos.rollback()  # let go of the locks; nothing was written
        raise
    inventory.post(
        repos,
        document=loan,
        specs=[
            MoveSpec(
                line.item_code,
                line.lot,
                line.mfg_date,
                line.exp_date,
                line.qty,
                (loan.from_wh, loan.tray_no if line.source == "prefill" else line.source_tray),
                (loan.from_wh, None) if line.removed else (loan.to_wh, loan.tray_no),
            )
            for line in loan.lines
        ],
        user=user,
    )
    repos.commit()


def last_shipped_loan(repos: Repositories, warehouse: str, tray_no: str) -> Document | None:
    """The last submitted loan of this 出貨盤 out of this company warehouse, if any."""
    try:
        tray_no = inventory.clean_tray_no(tray_no)
    except InvalidInput:
        return None
    return repos.documents.last_submitted_loan(warehouse, tray_no)


def shortfall(repos: Repositories, warehouse: str, tray_no: str) -> list[LotBalance]:
    """What the tray lacks compared with its last shipment: per item and lot, pieces shipped minus pieces held now.

    Only lines that were really shipped count (removed lines went to loose stock); lots the tray
    holds as many of as before, or more, are left out.
    """
    last = last_shipped_loan(repos, warehouse, tray_no)
    if last is None:
        return []
    shipped: dict[tuple[str, str | None], LotBalance] = {}
    for line in last.lines:
        if line.removed:
            continue
        key = (line.item_code, line.lot)
        if key in shipped:
            shipped[key].qty += line.qty
        else:
            shipped[key] = LotBalance(
                line.item_code, line.lot, line.mfg_date, line.exp_date, line.qty, line.item.name
            )
    held: dict[tuple[str, str | None], int] = {}
    for b in inventory.tray_content(repos, warehouse, last.tray_no):
        held[(b.item_code, b.lot)] = held.get((b.item_code, b.lot), 0) + b.qty
    missing = []
    for key, row in shipped.items():
        row.qty -= held.get(key, 0)
        if row.qty > 0:
            missing.append(row)
    return sorted(missing, key=lambda b: (b.item_code, b.lot or ""))


def discard_draft(repos: Repositories, loan: Document) -> None:
    """「丟棄草稿」: the draft is kept as a record but takes no more writes; nothing moves."""
    _require_draft(loan)
    documents.lock_draft(repos, loan)
    loan.status = "discarded"
    repos.commit()


def undo_scan(repos: Repositories, line: DocumentLine) -> None:
    """「復原這一件」: take back a confirmation on a prefilled line, or drop the line a scan added."""
    _require_draft(line.document)
    fresh = documents.lock_line(repos, line)
    if fresh.source != "prefill":
        repos.documents.delete_line(fresh)
    elif not repos.documents.unconfirm_one(fresh):
        repos.rollback()
        raise InvalidInput("沒有可以復原的掃描")
    repos.commit()


def open_loans(repos: Repositories) -> list[Document]:
    """Submitted loans whose tray has not been returned yet (the loan list)."""
    return repos.documents.open_loans()


def draft_loans(repos: Repositories) -> list[Document]:
    """Loans still being prepared."""
    return repos.documents.list("loan", status="draft")
