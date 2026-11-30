"""OutreachEvent SQLAlchemy Model (Live Accepted Outreach Only)."""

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


class OutreachEvent(Base):
    __tablename__ = "outreach_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    outreach_thread_id: Mapped[int] = mapped_column(Integer, ForeignKey("outreach_threads.id", ondelete="CASCADE"), nullable=False, index=True)
    draft_id: Mapped[int] = mapped_column(Integer, ForeignKey("drafts.id", ondelete="CASCADE"), nullable=False)
    approval_id: Mapped[int] = mapped_column(Integer, ForeignKey("approvals.id", ondelete="CASCADE"), nullable=False)
    send_attempt_id: Mapped[int] = mapped_column(Integer, ForeignKey("send_attempts.id", ondelete="CASCADE"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    followup_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    delivery_outcome: Mapped[str] = mapped_column(String(32), nullable=False, default="accepted")
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now_naive, index=True)
    message_id: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)
    recipient_address: Mapped[str] = mapped_column(String(255), nullable=False)
    smtp_response: Mapped[str | None] = mapped_column(Text, nullable=True)
    dry_run: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint("dry_run = 0", name="ck_outreach_events_live_only"),
        CheckConstraint("event_type IN ('initial', 'followup')", name="ck_outreach_events_event_type"),
        CheckConstraint(
            "(event_type = 'initial' AND followup_number IS NULL) OR "
            "(event_type = 'followup' AND followup_number IS NOT NULL AND followup_number IN (1, 2, 3))",
            name="ck_outreach_events_sequence_target",
        ),
        CheckConstraint("delivery_outcome = 'accepted'", name="ck_outreach_events_delivery_outcome"),
        UniqueConstraint("send_attempt_id", name="uq_outreach_events_send_attempt"),
        Index(
            "uq_outreach_events_initial",
            "outreach_thread_id",
            "event_type",
            unique=True,
            sqlite_where=text("event_type = 'initial'"),
        ),
        Index(
            "uq_outreach_events_followup",
            "outreach_thread_id",
            "event_type",
            "followup_number",
            unique=True,
            sqlite_where=text("event_type = 'followup'"),
        ),
    )

    thread = relationship("OutreachThread", back_populates="events")
    draft = relationship("Draft", back_populates="events")
    approval = relationship("Approval", back_populates="events")
    send_attempt = relationship("SendAttempt", back_populates="event")
    bounces = relationship("Bounce", back_populates="outreach_event")
