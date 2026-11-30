"""SendAttempt SQLAlchemy Model."""

from datetime import datetime
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base, utc_now_naive

VALID_SEND_ATTEMPT_STATUSES = ("pending", "sending", "accepted", "failed", "unknown")


class SendAttempt(Base):
    __tablename__ = "send_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    outreach_thread_id: Mapped[int] = mapped_column(Integer, ForeignKey("outreach_threads.id", ondelete="CASCADE"), nullable=False, index=True)
    draft_id: Mapped[int] = mapped_column(Integer, ForeignKey("drafts.id", ondelete="CASCADE"), nullable=False)
    approval_id: Mapped[int] = mapped_column(Integer, ForeignKey("approvals.id", ondelete="CASCADE"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    client_idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    draft_type: Mapped[str] = mapped_column(String(50), nullable=False)
    followup_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="pending", index=True)
    delivery_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    dispatch_started: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    recipient_address: Mapped[str] = mapped_column(String(255), nullable=False)
    message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_response: Mapped[str | None] = mapped_column(Text, nullable=True)
    dry_run: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now_naive)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reconciled_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reconciliation_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'sending', 'accepted', 'failed', 'unknown')",
            name="ck_send_attempts_status",
        ),
        CheckConstraint(
            "(status IN ('pending', 'sending') AND delivery_outcome IS NULL) OR "
            "(status IN ('accepted', 'failed', 'unknown') AND delivery_outcome IS NOT NULL AND delivery_outcome IN ('accepted', 'failed', 'unknown'))",
            name="ck_send_attempts_delivery_outcome",
        ),
        CheckConstraint("draft_type IN ('initial', 'followup')", name="ck_send_attempts_draft_type"),
        CheckConstraint(
            "(draft_type = 'initial' AND followup_number IS NULL) OR "
            "(draft_type = 'followup' AND followup_number IS NOT NULL AND followup_number IN (1, 2, 3))",
            name="ck_send_attempts_sequence_target",
        ),
        CheckConstraint("dry_run IN (0, 1)", name="ck_send_attempts_dry_run"),
        CheckConstraint("dispatch_started IN (0, 1)", name="ck_send_attempts_dispatch_started"),
        CheckConstraint(
            "reconciled_outcome IS NULL OR reconciled_outcome IN ('accepted', 'failed')",
            name="ck_send_attempts_reconciled_outcome",
        ),
        UniqueConstraint(
            "outreach_thread_id",
            "draft_id",
            "attempt_number",
            name="uq_send_attempts_thread_draft_attempt",
        ),
        Index(
            "uq_send_attempts_thread_client_key",
            "outreach_thread_id",
            "client_idempotency_key",
            unique=True,
            sqlite_where=text("client_idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_send_attempts_live_initial",
            "outreach_thread_id",
            "draft_type",
            unique=True,
            sqlite_where=text(
                "dry_run = 0 AND draft_type = 'initial' AND status IN ('pending', 'sending', 'accepted', 'unknown')"
            ),
        ),
        Index(
            "uq_send_attempts_live_followup",
            "outreach_thread_id",
            "draft_type",
            "followup_number",
            unique=True,
            sqlite_where=text(
                "dry_run = 0 AND draft_type = 'followup' AND status IN ('pending', 'sending', 'accepted', 'unknown')"
            ),
        ),
        Index(
            "uq_send_attempts_dryrun_inflight_initial",
            "outreach_thread_id",
            "draft_type",
            unique=True,
            sqlite_where=text(
                "dry_run = 1 AND draft_type = 'initial' AND status IN ('pending', 'sending', 'unknown')"
            ),
        ),
        Index(
            "uq_send_attempts_dryrun_inflight_followup",
            "outreach_thread_id",
            "draft_type",
            "followup_number",
            unique=True,
            sqlite_where=text(
                "dry_run = 1 AND draft_type = 'followup' AND status IN ('pending', 'sending', 'unknown')"
            ),
        ),
        Index(
            "ix_send_attempts_inflight_lease",
            "lease_expires_at",
            unique=False,
            sqlite_where=text("status IN ('pending', 'sending')"),
        ),
        Index(
            "ix_send_attempts_quota_lookup",
            "dry_run",
            "created_at",
            "status",
            "dispatch_started",
            "reconciled_at",
            unique=False,
        ),
    )

    thread = relationship("OutreachThread", back_populates="send_attempts")
    draft = relationship("Draft", back_populates="send_attempts")
    approval = relationship("Approval", back_populates="send_attempts")
    event = relationship("OutreachEvent", back_populates="send_attempt", uselist=False)
