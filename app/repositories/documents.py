from datetime import datetime

from sqlalchemy import func, select, update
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

    def next_seq(self, kind: str) -> int:
        """The next serial number for this kind of document (documents are never deleted)."""
        count = self.session.scalar(select(func.count()).select_from(Document).where(Document.kind == kind))
        return (count or 0) + 1

    def list(self, kind: str, limit: int = 50) -> list[Document]:
        stmt = select(Document).where(Document.kind == kind).order_by(Document.id.desc()).limit(limit)
        return list(self.session.scalars(stmt))

    def add_line(self, line: DocumentLine) -> DocumentLine:
        self.session.add(line)
        self.session.flush()
        self.session.refresh(line.document, ["lines"])
        return line

    def get_line(self, line_id: int) -> DocumentLine | None:
        return self.session.get(DocumentLine, line_id)

    def delete_line(self, line: DocumentLine) -> None:
        doc = line.document
        self.session.delete(line)
        self.session.flush()
        self.session.refresh(doc, ["lines"])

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
