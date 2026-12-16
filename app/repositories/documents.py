from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import ObjectDeletedError
from sqlalchemy.orm import Session

from app.models import Document, DocumentLine


class DocumentRepo:
    def __init__(self, session: Session):
        self.session = session

    def add(self, doc: Document) -> Document:
        self.session.add(doc)
        self.session.flush()
        return doc

    def get(self, document_id: int) -> Document | None:
        return self.session.get(Document, document_id)

    def add_numbered(self, kind: str, make: Callable[[int], Document], attempts: int = 20) -> Document:
        """Insert a document numbered with the next serial of its kind, retrying on a number clash.

        `make(seq)` builds the document. Two requests may pick the same serial; the unique
        number makes the later insert fail, and it then simply takes the next free one. A clash
        rolls the session back, so call this on a session with no other pending changes.
        """
        for _ in range(attempts):
            doc = make(self.next_seq(kind))
            self.session.add(doc)
            try:
                self.session.flush()
            except IntegrityError:
                self.session.rollback()
                continue
            return doc
        raise RuntimeError("could not allocate a document number")

    def next_seq(self, kind: str) -> int:
        """The next serial number for this kind of document (documents are never deleted)."""
        count = self.session.scalar(select(func.count()).select_from(Document).where(Document.kind == kind))
        return (count or 0) + 1

    def list(self, kind: str, limit: int = 50, status: str | None = None) -> list[Document]:
        stmt = select(Document).where(Document.kind == kind)
        if status is not None:
            stmt = stmt.where(Document.status == status)
        return list(self.session.scalars(stmt.order_by(Document.id.desc()).limit(limit)))

    def open_loans(self, limit: int = 200) -> list[Document]:
        """Submitted loans that have no submitted return yet, newest first."""
        returned = (
            select(Document.loan_id)
            .where(Document.kind == "return", Document.status == "submitted", Document.loan_id.is_not(None))
            .scalar_subquery()
        )
        stmt = (
            select(Document)
            .where(Document.kind == "loan", Document.status == "submitted", Document.id.not_in(returned))
            .order_by(Document.id.desc())
            .limit(limit)
        )
        return list(self.session.scalars(stmt))

    def return_for(self, loan_id: int) -> Document | None:
        """The return document of this loan (draft or submitted), discarded ones aside."""
        return self.session.scalars(
            select(Document)
            .where(Document.kind == "return", Document.loan_id == loan_id, Document.status != "discarded")
            .limit(1)
        ).first()

    def last_submitted_loan(self, from_wh: str, tray_no: str) -> Document | None:
        """The loan of this tray out of this warehouse that was submitted most recently."""
        return self.session.scalars(
            select(Document)
            .where(
                Document.kind == "loan",
                Document.status == "submitted",
                Document.from_wh == from_wh,
                Document.tray_no == tray_no,
            )
            .order_by(Document.submitted_at.desc(), Document.id.desc())
            .limit(1)
        ).first()

    def refresh(self, doc: Document) -> None:
        self.session.refresh(doc)

    def confirm_one(self, line: DocumentLine) -> bool:
        """Count one more confirmed piece on a line of a still-draft document; False when it cannot.

        A single conditional UPDATE, so simultaneous rescans neither lose a count nor go past the
        line's quantity, and a document submitted meanwhile is left alone.
        """
        draft = select(Document.id).where(Document.status == "draft").scalar_subquery()
        result = self.session.execute(
            update(DocumentLine)
            .where(
                DocumentLine.id == line.id,
                DocumentLine.confirmed_qty < DocumentLine.qty,
                DocumentLine.removed.is_(False),
                DocumentLine.document_id.in_(draft),
            )
            .values(confirmed_qty=DocumentLine.confirmed_qty + 1)
            .execution_options(synchronize_session=False)
        )
        self.session.refresh(line)
        return result.rowcount == 1

    def unconfirm_one(self, line: DocumentLine) -> bool:
        """Take one confirmation back; False when the line has none. The caller holds the draft lock."""
        result = self.session.execute(
            update(DocumentLine)
            .where(DocumentLine.id == line.id, DocumentLine.confirmed_qty > 0)
            .values(confirmed_qty=DocumentLine.confirmed_qty - 1)
            .execution_options(synchronize_session=False)
        )
        self.session.refresh(line)
        return result.rowcount == 1

    def add_line(self, line: DocumentLine) -> DocumentLine:
        self.session.add(line)
        self.session.flush()
        self.session.refresh(line.document, ["lines"])
        return line

    def get_line(self, line_id: int) -> DocumentLine | None:
        try:
            return self.session.get(DocumentLine, line_id)
        except ObjectDeletedError:  # loaded earlier, deleted by another request since
            return None

    def delete_line(self, line: DocumentLine) -> None:
        doc = line.document
        self.session.delete(line)
        self.session.flush()
        self.session.refresh(doc, ["lines"])

    def lock_draft(self, doc: Document) -> bool:
        """Take the document's row lock if it is still a draft; False when it is not (any more).

        A no-op conditional UPDATE: on PostgreSQL it holds the row lock and on SQLite the write
        lock until the transaction ends, so every draft write and the submit queue up one behind
        the other. On success everything this session loaded is dropped (after flushing what is
        pending), so the next read sees what the previous holder committed.
        """
        self.session.flush()
        result = self.session.execute(
            update(Document)
            .where(Document.id == doc.id, Document.status == "draft")
            .values(status=Document.status)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            return False
        self.session.expire_all()
        return True

    def mark_submitted(self, doc: Document, at: datetime) -> bool:
        """Atomically flip draft -> submitted; False when someone else already did.

        A single conditional UPDATE, so two simultaneous submits cannot both win.
        """
        result = self.session.execute(
            update(Document)
            .where(Document.id == doc.id, Document.status == "draft")
            .values(status="submitted", submitted_at=at)
            .execution_options(synchronize_session=False)
        )
        self.session.refresh(doc)
        return result.rowcount == 1
