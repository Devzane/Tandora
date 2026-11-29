"""DraftGenerationRequest SQLAlchemy Model for server-side idempotency & in-flight guarding."""

from datetime import datetime, timezone
from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base


class DraftGenerationRequest(Base):
    __tablename__ = "draft_generation_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    outreach_thread_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("outreach_threads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    draft_type: Mapped[str] = mapped_column(String(50), nullable=False)
    followup_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="in_progress", index=True)
    draft_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("drafts.id", ondelete="SET NULL"),
        nullable=True,
    )
    error_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    __table_args__ = (
        Index(
            "uq_draft_gen_req_thread_key",
            "outreach_thread_id",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_draft_gen_inflight_initial",
            "outreach_thread_id",
            "draft_type",
            unique=True,
            sqlite_where=text("draft_type = 'initial' AND status = 'in_progress'"),
        ),
        Index(
            "uq_draft_gen_inflight_followup",
            "outreach_thread_id",
            "draft_type",
            "followup_number",
            unique=True,
            sqlite_where=text("draft_type = 'followup' AND status = 'in_progress'"),
        ),
        Index(
            "ix_draft_gen_req_inflight_lease",
            "lease_expires_at",
            unique=False,
            sqlite_where=text("status = 'in_progress'"),
        ),
    )

    thread = relationship("OutreachThread", back_populates="generation_requests")
    draft = relationship("Draft")
