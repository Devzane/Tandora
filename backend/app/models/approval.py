"""Approval SQLAlchemy Model."""

from datetime import datetime
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base, utc_now_naive

VALID_APPROVAL_STATUSES = ("active", "revoked", "invalidated")


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    draft_id: Mapped[int] = mapped_column(Integer, ForeignKey("drafts.id", ondelete="CASCADE"), nullable=False)
    outreach_thread_id: Mapped[int] = mapped_column(Integer, ForeignKey("outreach_threads.id", ondelete="CASCADE"), nullable=False)
    selected_email_address_id: Mapped[int] = mapped_column(Integer, ForeignKey("email_addresses.id", ondelete="RESTRICT"), nullable=False)
    draft_type: Mapped[str] = mapped_column(String(50), nullable=False)
    followup_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    approved_content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    recipient_address: Mapped[str] = mapped_column(String(255), nullable=False)
    subject_snapshot: Mapped[str] = mapped_column(String(255), nullable=False)
    body_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now_naive)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    invalidation_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("draft_type IN ('initial', 'followup')", name="ck_approvals_draft_type"),
        CheckConstraint("status IN ('active', 'revoked', 'invalidated')", name="ck_approvals_status"),
        CheckConstraint(
            "(draft_type = 'initial' AND followup_number IS NULL) OR "
            "(draft_type = 'followup' AND followup_number IS NOT NULL AND followup_number IN (1, 2, 3))",
            name="ck_approvals_sequence_target",
        ),
        Index(
            "uq_approvals_active_draft",
            "draft_id",
            unique=True,
            sqlite_where=text("status = 'active'"),
        ),
        Index(
            "uq_approvals_active_initial",
            "outreach_thread_id",
            "draft_type",
            unique=True,
            sqlite_where=text("draft_type = 'initial' AND status = 'active'"),
        ),
        Index(
            "uq_approvals_active_followup",
            "outreach_thread_id",
            "draft_type",
            "followup_number",
            unique=True,
            sqlite_where=text("draft_type = 'followup' AND status = 'active'"),
        ),
        Index("ix_approvals_thread_status", "outreach_thread_id", "status", unique=False),
    )

    draft = relationship("Draft", back_populates="approvals")
    thread = relationship("OutreachThread", back_populates="approvals")
    selected_email_address = relationship("EmailAddress")
    send_attempts = relationship("SendAttempt", back_populates="approval")
    events = relationship("OutreachEvent", back_populates="approval")
