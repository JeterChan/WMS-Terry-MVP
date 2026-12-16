from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, column
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Warehouse(Base):
    __tablename__ = "warehouses"

    code: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String)  # supplier/company/hospital/consumed/opening
    paired_with: Mapped[str | None] = mapped_column(ForeignKey("warehouses.code"), nullable=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True)
    display_name: Mapped[str] = mapped_column(String, default="")
    password_hash: Mapped[str] = mapped_column(String, default="")
    # Bumped on logout; sessions carrying an older value are rejected.
    session_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class Item(Base):
    __tablename__ = "items"

    code: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    spec: Mapped[str] = mapped_column(String, default="")
    registered: Mapped[bool] = mapped_column(Boolean, default=True)


class GtinBinding(Base):
    __tablename__ = "gtin_bindings"

    gtin: Mapped[str] = mapped_column(String, primary_key=True)
    item_code: Mapped[str] = mapped_column(ForeignKey("items.code"), unique=True)
    bound_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    bound_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Document(Base):
    __tablename__ = "documents"
    # A loan takes one return document only, discarded ones aside (a backstop for the check in services.returns).
    __table_args__ = (
        Index(
            "uq_documents_loan_id",
            "loan_id",
            unique=True,
            sqlite_where=column("status") != "discarded",
            postgresql_where=column("status") != "discarded",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String)  # inbound/baseline/exchange_out/loan/return
    number: Mapped[str] = mapped_column(String, unique=True)
    status: Mapped[str] = mapped_column(String, default="draft")
    from_wh: Mapped[str] = mapped_column(ForeignKey("warehouses.code"))
    to_wh: Mapped[str] = mapped_column(ForeignKey("warehouses.code"))
    tray_no: Mapped[str | None] = mapped_column(String, nullable=True)
    loan_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), nullable=True)
    pairing_overridden: Mapped[bool] = mapped_column(Boolean, default=False)
    needs_physical_check: Mapped[bool] = mapped_column(Boolean, default=False)
    physical_check_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    lines: Mapped[list["DocumentLine"]] = relationship(
        back_populates="document", order_by="DocumentLine.id"
    )
    photos: Mapped[list["Photo"]] = relationship(back_populates="document")


class DocumentLine(Base):
    __tablename__ = "document_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"))
    item_code: Mapped[str] = mapped_column(ForeignKey("items.code"))
    lot: Mapped[str | None] = mapped_column(String, nullable=True)
    mfg_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    exp_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    qty: Mapped[int] = mapped_column(Integer)
    confirmed_qty: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String)  # prefill/scan/manual
    source_tray: Mapped[str | None] = mapped_column(String, nullable=True)
    removed: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Why a piece expiring within a year was loaned anyway (借出規則); `reason` keeps the unlisted-item
    # reason, or on a prefilled line the 「移出此件」 reason.
    expiry_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    used_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    document: Mapped[Document] = relationship(back_populates="lines")
    item: Mapped[Item] = relationship()


class Movement(Base):
    """Append-only record of one lot moving between locations (ADR 0001)."""

    __tablename__ = "movements"
    # A movement is reversed at most once (a backstop for the check in services.inventory.reverse).
    __table_args__ = (Index("uq_movements_reverses_id", "reverses_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), nullable=True)
    item_code: Mapped[str] = mapped_column(ForeignKey("items.code"))
    lot: Mapped[str | None] = mapped_column(String, nullable=True)
    mfg_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    exp_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    qty: Mapped[int] = mapped_column(Integer)
    from_wh: Mapped[str] = mapped_column(ForeignKey("warehouses.code"))
    from_tray: Mapped[str | None] = mapped_column(String, nullable=True)
    to_wh: Mapped[str] = mapped_column(ForeignKey("warehouses.code"))
    to_tray: Mapped[str | None] = mapped_column(String, nullable=True)
    reverses_id: Mapped[int | None] = mapped_column(ForeignKey("movements.id"), nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    document: Mapped["Document | None"] = relationship()
    operator: Mapped["User"] = relationship()


class Photo(Base):
    __tablename__ = "photos"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"))
    key: Mapped[str] = mapped_column(String)
    uploaded_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    document: Mapped[Document] = relationship(back_populates="photos")


class ActivityLog(Base):
    __tablename__ = "activity_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    method: Mapped[str] = mapped_column(String)
    path: Mapped[str] = mapped_column(String)
    status_code: Mapped[int] = mapped_column(Integer)


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    screen: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text)
    photo_key: Mapped[str | None] = mapped_column(String, nullable=True)
