"""Stage 5 Task 1 tests: config, SQLite pragmas, models, constraints, migrations, failure rollback, and lock contention."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import BatchOperations
import pytest
from sqlalchemy import MetaData, create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from app.config import Settings, get_settings
from app.database import set_sqlite_pragmas, utc_now_naive
from app.models import Base
from app.models.approval import Approval
from app.models.bounce import Bounce
from app.models.company import Company
from app.models.contact import Contact
from app.models.draft import Draft
from app.models.email_address import EmailAddress
from app.models.opportunity import Opportunity
from app.models.outreach_event import OutreachEvent
from app.models.outreach_thread import OutreachThread
from app.models.send_attempt import SendAttempt


class RetryableReservationError(RuntimeError):
    """Test-only retryable reservation boundary error representing pre-dispatch lock contention."""


def _sha256_hex(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _seed_thread_and_draft(
    db,
    *,
    email_addr: str = "jane@example.com",
    draft_type: str = "initial",
    followup_number: int | None = None,
    version: int = 1,
):
    comp = Company(name=f"Acme-{uuid.uuid4().hex[:6]}", type="employer")
    db.add(comp)
    db.flush()

    opp = Opportunity(company_id=comp.id, type="employment", title="Staff Engineer")
    db.add(opp)
    db.flush()

    contact = Contact(
        company_id=comp.id,
        first_name="Jane",
        last_name="Doe",
        full_name="Jane Doe",
    )
    db.add(contact)
    db.flush()

    email = EmailAddress(
        contact_id=contact.id,
        address=email_addr,
        is_primary=1,
        source="manual",
    )
    db.add(email)
    db.flush()

    thread = OutreachThread(
        opportunity_id=opp.id,
        contact_id=contact.id,
        selected_email_address_id=email.id,
        status="draft" if draft_type == "initial" else "sent",
    )
    db.add(thread)
    db.flush()

    draft = Draft(
        outreach_thread_id=thread.id,
        version=version,
        draft_type=draft_type,
        followup_number=followup_number,
        subject="Quick question on your team",
        body="Paragraph one.\n\nParagraph two.\n\nParagraph three.",
        is_edited=0,
    )
    db.add(draft)
    db.flush()
    return comp, opp, contact, email, thread, draft


def _make_approval(
    *,
    draft: Draft,
    thread: OutreachThread,
    email: EmailAddress,
    status: str = "active",
    invalidated_at: datetime | None = None,
    invalidation_reason: str | None = None,
) -> Approval:
    return Approval(
        draft_id=draft.id,
        outreach_thread_id=thread.id,
        selected_email_address_id=email.id,
        draft_type=draft.draft_type,
        followup_number=draft.followup_number,
        status=status,
        approved_content_hash=_sha256_hex(f"{email.id}:{draft.id}:{draft.version}:{uuid.uuid4()}"),
        recipient_address=email.address.strip().lower(),
        subject_snapshot=draft.subject,
        body_snapshot=draft.body,
        approved_at=utc_now_naive(),
        invalidated_at=invalidated_at,
        invalidation_reason=invalidation_reason,
    )


def _alembic_config(backend_dir: str) -> Config:
    cfg = Config(os.path.join(backend_dir, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(backend_dir, "alembic"))
    cfg.set_main_option("path_separator", "os")
    cfg.config_file_name = None
    return cfg


def _seed_c41_database(db_file: str, *, dry_run_event: int = 0) -> dict[str, int]:
    """Populate a c41d9e7a2b18-migrated SQLite database with pre-Stage 5 records."""
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        conn.execute(
            "INSERT INTO companies (external_id, name, type, suppressed, created_at, updated_at) "
            "VALUES ('comp-1', 'Acme Corp', 'employer', 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')"
        )
        comp_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO opportunities (external_id, company_id, type, title, status, created_at, updated_at) "
            "VALUES ('opp-1', ?, 'employment', 'Platform Lead', 'active', '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (comp_id,),
        )
        opp_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO contacts (external_id, company_id, first_name, last_name, full_name, duplicate_flag, suppressed, created_at, updated_at) "
            "VALUES ('ct-1', ?, 'Jane', 'Doe', 'Jane Doe', 0, 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (comp_id,),
        )
        contact_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO email_addresses (external_id, contact_id, address, is_primary, source, captured_at, suppressed, created_at, updated_at) "
            "VALUES ('em-1', ?, 'Jane.Doe@Example.COM', 1, 'manual', '2026-11-01 10:00:00', 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (contact_id,),
        )
        email_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO outreach_threads (external_id, opportunity_id, contact_id, selected_email_address_id, status, created_at, updated_at) "
            "VALUES ('th-1', ?, ?, ?, 'sent', '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (opp_id, contact_id, email_id),
        )
        thread_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO drafts (outreach_thread_id, version, draft_type, followup_number, subject, body, is_edited, created_at) "
            "VALUES (?, 1, 'initial', NULL, 'Sub v1', 'Body v1', 0, '2026-11-01 10:01:00')",
            (thread_id,),
        )
        draft1_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO drafts (outreach_thread_id, version, draft_type, followup_number, subject, body, is_edited, created_at) "
            "VALUES (?, 2, 'initial', NULL, 'Sub v2', 'Body v2', 1, '2026-11-01 10:02:00')",
            (thread_id,),
        )
        draft2_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO approvals (draft_id, outreach_thread_id, approved_content_hash, recipient_address, subject_snapshot, body_snapshot, approved_at) "
            "VALUES (?, ?, ?, 'Jane.Doe@Example.COM', 'Sub v1', 'Body v1', '2026-11-01 10:03:00')",
            (draft1_id, thread_id, _sha256_hex("app-1")),
        )
        app1_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO approvals (draft_id, outreach_thread_id, approved_content_hash, recipient_address, subject_snapshot, body_snapshot, approved_at) "
            "VALUES (?, ?, ?, 'Jane.Doe@Example.COM', 'Sub v2', 'Body v2', '2026-11-01 10:04:00')",
            (draft2_id, thread_id, _sha256_hex("app-2")),
        )
        app2_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO send_attempts (outreach_thread_id, draft_id, approval_id, idempotency_key, status, attempt_number, recipient_address, message_id, dry_run, created_at, started_at, completed_at) "
            "VALUES (?, ?, ?, ?, 'sent', 1, 'Jane.Doe@Example.COM', '<msg-1@local>', 0, '2026-11-01 10:05:00', '2026-11-01 10:05:01', '2026-11-01 10:05:02')",
            (thread_id, draft2_id, app2_id, _sha256_hex("sa-1")),
        )
        attempt_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO outreach_events (outreach_thread_id, draft_id, approval_id, send_attempt_id, event_type, followup_number, sent_at, message_id, recipient_address, dry_run) "
            "VALUES (?, ?, ?, ?, 'initial', NULL, '2026-11-01 10:05:02', '<msg-1@local>', 'Jane.Doe@Example.COM', ?)",
            (thread_id, draft2_id, app2_id, attempt_id, dry_run_event),
        )
        event_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO bounces (outreach_event_id, email_address_id, bounce_type, bounce_message, detected_at) "
            "VALUES (?, ?, 'hard', '550 5.1.1 User unknown', '2026-11-01 10:10:00')",
            (event_id, email_id),
        )
        bounce_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        return {
            "email_id": email_id,
            "thread_id": thread_id,
            "draft1_id": draft1_id,
            "draft2_id": draft2_id,
            "app1_id": app1_id,
            "app2_id": app2_id,
            "attempt_id": attempt_id,
            "event_id": event_id,
            "bounce_id": bounce_id,
        }
    finally:
        conn.close()


def _seed_single_active_c41_database(db_file: str) -> dict[str, int]:
    """Populate a c41d9e7a2b18 database with one active approval, attempt, event, and bounce for roundtrip downgrade."""
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        conn.execute(
            "INSERT INTO companies (external_id, name, type, suppressed, created_at, updated_at) "
            "VALUES ('comp-r', 'Roundtrip Corp', 'employer', 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')"
        )
        comp_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO opportunities (external_id, company_id, type, title, status, created_at, updated_at) "
            "VALUES ('opp-r', ?, 'employment', 'SRE', 'active', '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (comp_id,),
        )
        opp_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO contacts (external_id, company_id, first_name, last_name, full_name, duplicate_flag, suppressed, created_at, updated_at) "
            "VALUES ('ct-r', ?, 'Alex', 'Smith', 'Alex Smith', 0, 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (comp_id,),
        )
        contact_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO email_addresses (external_id, contact_id, address, is_primary, source, captured_at, suppressed, created_at, updated_at) "
            "VALUES ('em-r', ?, 'alex@roundtrip.example', 1, 'manual', '2026-11-01 10:00:00', 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (contact_id,),
        )
        email_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO outreach_threads (external_id, opportunity_id, contact_id, selected_email_address_id, status, created_at, updated_at) "
            "VALUES ('th-r', ?, ?, ?, 'sent', '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
            (opp_id, contact_id, email_id),
        )
        thread_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO drafts (outreach_thread_id, version, draft_type, followup_number, subject, body, is_edited, created_at) "
            "VALUES (?, 1, 'initial', NULL, 'Sub', 'Body', 0, '2026-11-01 10:01:00')",
            (thread_id,),
        )
        draft_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO approvals (draft_id, outreach_thread_id, approved_content_hash, recipient_address, subject_snapshot, body_snapshot, approved_at) "
            "VALUES (?, ?, ?, 'alex@roundtrip.example', 'Sub', 'Body', '2026-11-01 10:03:00')",
            (draft_id, thread_id, _sha256_hex("app-r")),
        )
        app_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO send_attempts (outreach_thread_id, draft_id, approval_id, idempotency_key, status, attempt_number, recipient_address, message_id, dry_run, created_at, started_at, completed_at) "
            "VALUES (?, ?, ?, ?, 'sent', 1, 'alex@roundtrip.example', '<msg-r@local>', 0, '2026-11-01 10:05:00', '2026-11-01 10:05:01', '2026-11-01 10:05:02')",
            (thread_id, draft_id, app_id, _sha256_hex("sa-r")),
        )
        attempt_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO outreach_events (outreach_thread_id, draft_id, approval_id, send_attempt_id, event_type, followup_number, sent_at, message_id, recipient_address, dry_run) "
            "VALUES (?, ?, ?, ?, 'initial', NULL, '2026-11-01 10:05:02', '<msg-r@local>', 'alex@roundtrip.example', 0)",
            (thread_id, draft_id, app_id, attempt_id),
        )
        event_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO bounces (outreach_event_id, email_address_id, bounce_type, bounce_message, detected_at) "
            "VALUES (?, ?, 'soft', '451 Temp fail', '2026-11-01 10:10:00')",
            (event_id, email_id),
        )
        bounce_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        return {
            "app_id": app_id,
            "attempt_id": attempt_id,
            "event_id": event_id,
            "bounce_id": bounce_id,
        }
    finally:
        conn.close()


# --- A. Config & SQLite Pragmas ---


def test_stage5_settings_defaults_and_validation():
    """Stage 5 settings enforce dry_run/live defaults, 1..20 daily cap, and lease > timeout."""
    cfg = Settings()
    assert cfg.dry_run is True
    assert cfg.allow_live_sending is False
    assert cfg.email_provider == "dry_run"
    assert cfg.daily_sending_limit == 20
    assert cfg.delivery_timeout_seconds == 30.0
    assert cfg.send_attempt_lease_seconds is None
    assert cfg.effective_send_attempt_lease_seconds() == 60.0

    assert Settings(daily_sending_limit=1).daily_sending_limit == 1
    assert Settings(daily_sending_limit=20).daily_sending_limit == 20
    assert Settings(email_provider="  DRY_RUN ").email_provider == "dry_run"
    assert Settings(delivery_timeout_seconds=15.0, send_attempt_lease_seconds=30.0).effective_send_attempt_lease_seconds() == 30.0

    for bad_limit in (0, -5, 21, 100):
        with pytest.raises(ValueError, match="daily_sending_limit"):
            Settings(daily_sending_limit=bad_limit)

    with pytest.raises(ValueError, match="email_provider"):
        Settings(email_provider="   ")

    with pytest.raises(ValueError, match="delivery_timeout_seconds"):
        Settings(delivery_timeout_seconds=0.0)

    with pytest.raises(ValueError, match="delivery_timeout_seconds"):
        Settings(delivery_timeout_seconds=30.0, send_attempt_lease_seconds=30.0)

    with pytest.raises(ValueError, match="delivery_timeout_seconds"):
        Settings(delivery_timeout_seconds=30.0, send_attempt_lease_seconds=10.0)


def test_sqlite_busy_timeout_pragma_enabled():
    """set_sqlite_pragmas must enforce foreign_keys=ON, WAL mode, and busy_timeout=5000."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "pragmas.db")
        engine = create_engine(f"sqlite:///{db_file}")
        event.listen(engine, "connect", set_sqlite_pragmas)
        try:
            with engine.connect() as conn:
                assert conn.execute(text("PRAGMA foreign_keys;")).scalar() == 1
                assert conn.execute(text("PRAGMA journal_mode;")).scalar().lower() == "wal"
                assert conn.execute(text("PRAGMA busy_timeout;")).scalar() == 5000
        finally:
            engine.dispose()


# --- B. Models, Relationships & Database Constraints ---


def test_approval_one_to_many_history_and_active_uniqueness(test_db):
    """Draft.approvals preserves historical approvals while enforcing active-only uniqueness."""
    _, _, _, email, thread, draft1 = _seed_thread_and_draft(test_db, draft_type="initial", version=1)

    revoked = _make_approval(
        draft=draft1,
        thread=thread,
        email=email,
        status="revoked",
        invalidated_at=utc_now_naive(),
        invalidation_reason="manual_revocation",
    )
    active1 = _make_approval(draft=draft1, thread=thread, email=email, status="active")
    test_db.add_all([revoked, active1])
    test_db.commit()

    test_db.refresh(draft1)
    assert len(draft1.approvals) == 2
    assert {a.status for a in draft1.approvals} == {"revoked", "active"}
    assert active1.draft is draft1

    # Second active approval for same draft_id blocked by uq_approvals_active_draft
    dup_active_same_draft = _make_approval(draft=draft1, thread=thread, email=email, status="active")
    test_db.add(dup_active_same_draft)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()

    # Second active approval for another draft in the same initial sequence blocked by uq_approvals_active_initial
    draft2 = Draft(
        outreach_thread_id=thread.id,
        version=2,
        draft_type="initial",
        followup_number=None,
        subject="Updated subject",
        body="Paragraph one.\n\nParagraph two.\n\nParagraph three.",
        is_edited=1,
    )
    test_db.add(draft2)
    test_db.flush()

    competing_initial = _make_approval(draft=draft2, thread=thread, email=email, status="active")
    test_db.add(competing_initial)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()

    # Follow-up sequences are isolated and independently enforceable
    fu1 = Draft(
        outreach_thread_id=thread.id,
        version=1,
        draft_type="followup",
        followup_number=1,
        subject="FU1 subject",
        body="Paragraph one.\n\nParagraph two.\n\nParagraph three.",
        is_edited=0,
    )
    fu2 = Draft(
        outreach_thread_id=thread.id,
        version=1,
        draft_type="followup",
        followup_number=2,
        subject="FU2 subject",
        body="Paragraph one.\n\nParagraph two.\n\nParagraph three.",
        is_edited=0,
    )
    test_db.add_all([fu1, fu2])
    test_db.flush()

    fu1_app = _make_approval(draft=fu1, thread=thread, email=email, status="active")
    fu2_app = _make_approval(draft=fu2, thread=thread, email=email, status="active")
    test_db.add_all([fu1_app, fu2_app])
    test_db.commit()

    # Deleting referenced EmailAddress blocked by ON DELETE RESTRICT
    test_db.delete(email)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()

    # Invalid Approval status rejected by CHECK constraint
    bad_app = _make_approval(draft=fu1, thread=thread, email=email, status="approved")
    test_db.add(bad_app)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()


@pytest.mark.parametrize(
    "status,outcome,dispatch_started",
    [
        ("pending", None, 0),
        ("sending", None, 1),
        ("accepted", "accepted", 1),
        ("failed", "failed", 1),
        ("unknown", "unknown", 1),
    ],
)
def test_send_attempt_valid_statuses(test_db, status, outcome, dispatch_started):
    """All 5 canonical SendAttempt statuses and matching outcomes persist cleanly."""
    _, _, _, email, thread, draft = _seed_thread_and_draft(test_db)
    app_rec = _make_approval(draft=draft, thread=thread, email=email, status="active")
    test_db.add(app_rec)
    test_db.flush()

    attempt = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex(f"valid-{status}"),
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_sha256_hex("fp"),
        provider="dry_run",
        status=status,
        delivery_outcome=outcome,
        dispatch_started=dispatch_started,
        attempt_number=1,
        recipient_address=email.address,
        dry_run=1,
    )
    test_db.add(attempt)
    test_db.commit()
    assert attempt.status == status
    assert attempt.delivery_outcome == outcome


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"status": "sent", "delivery_outcome": "accepted"},
        {"status": "queued", "delivery_outcome": None},
        {"status": "pending", "delivery_outcome": "accepted"},
        {"status": "sending", "delivery_outcome": "failed"},
        {"status": "accepted", "delivery_outcome": None},
        {"status": "failed", "delivery_outcome": None},
        {"status": "unknown", "delivery_outcome": None},
        {"status": "accepted", "delivery_outcome": "accepted", "dry_run": 2},
        {"status": "pending", "delivery_outcome": None, "dispatch_started": 2},
        {"status": "unknown", "delivery_outcome": "unknown", "reconciled_outcome": "unknown"},
    ],
)
def test_send_attempt_invalid_statuses_and_outcomes_rejected(test_db, bad_kwargs):
    """Invalid SendAttempt statuses, non-null in-flight outcomes, and invalid flags fail DB CHECKs."""
    _, _, _, email, thread, draft = _seed_thread_and_draft(test_db)
    app_rec = _make_approval(draft=draft, thread=thread, email=email, status="active")
    test_db.add(app_rec)
    test_db.flush()

    fields = {
        "outreach_thread_id": thread.id,
        "draft_id": draft.id,
        "approval_id": app_rec.id,
        "idempotency_key": _sha256_hex(f"bad-{uuid.uuid4()}"),
        "draft_type": "initial",
        "followup_number": None,
        "request_fingerprint": _sha256_hex("fp"),
        "provider": "dry_run",
        "status": "pending",
        "delivery_outcome": None,
        "dispatch_started": 0,
        "attempt_number": 1,
        "recipient_address": email.address,
        "dry_run": 1,
    }
    fields.update(bad_kwargs)
    test_db.add(SendAttempt(**fields))
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()


def test_send_attempt_dryrun_live_separation_and_indexes(test_db):
    """Dry-run attempts never block live attempts; partial unique indexes enforce single-flight and live exclusivity."""
    _, _, _, email, thread, draft = _seed_thread_and_draft(test_db)
    app_rec = _make_approval(draft=draft, thread=thread, email=email, status="active")
    test_db.add(app_rec)
    test_db.flush()

    # Completed dry-run accepted attempt #1
    dry1 = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex("dry-1"),
        client_idempotency_key="client-key-1",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_sha256_hex("fp-dry"),
        provider="dry_run",
        status="accepted",
        delivery_outcome="accepted",
        dispatch_started=1,
        attempt_number=1,
        recipient_address=email.address,
        dry_run=1,
    )
    test_db.add(dry1)
    test_db.commit()

    # In-flight dry-run attempt #2 allowed after terminal accepted dry-run
    dry2 = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex("dry-2"),
        client_idempotency_key="client-key-2",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_sha256_hex("fp-dry"),
        provider="dry_run",
        status="pending",
        delivery_outcome=None,
        dispatch_started=0,
        attempt_number=2,
        recipient_address=email.address,
        dry_run=1,
    )
    test_db.add(dry2)
    test_db.commit()

    # Concurrent in-flight dry-run blocked by uq_send_attempts_dryrun_inflight_initial
    dry3 = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex("dry-3"),
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_sha256_hex("fp-dry"),
        provider="dry_run",
        status="sending",
        delivery_outcome=None,
        dispatch_started=1,
        attempt_number=3,
        recipient_address=email.address,
        dry_run=1,
    )
    test_db.add(dry3)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()

    # Live attempt #3 succeeds even while dry-run #2 is pending (dry_run=1 never blocks dry_run=0)
    live1 = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex("live-1"),
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_sha256_hex("fp-live"),
        provider="mock_live",
        status="accepted",
        delivery_outcome="accepted",
        dispatch_started=1,
        attempt_number=3,
        recipient_address=email.address,
        dry_run=0,
    )
    test_db.add(live1)
    test_db.commit()

    # Second live attempt for same initial sequence blocked by uq_send_attempts_live_initial
    live2 = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex("live-2"),
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_sha256_hex("fp-live"),
        provider="mock_live",
        status="pending",
        delivery_outcome=None,
        dispatch_started=0,
        attempt_number=4,
        recipient_address=email.address,
        dry_run=0,
    )
    test_db.add(live2)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()

    # Duplicate client_idempotency_key on same thread blocked by uq_send_attempts_thread_client_key
    dup_client = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex("dup-client"),
        client_idempotency_key="client-key-1",
        draft_type="followup",
        followup_number=1,
        request_fingerprint=_sha256_hex("fp-fu"),
        provider="dry_run",
        status="failed",
        delivery_outcome="failed",
        dispatch_started=0,
        attempt_number=4,
        recipient_address=email.address,
        dry_run=1,
    )
    test_db.add(dup_client)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()


def test_outreach_event_live_only_uniqueness_and_timestamps(test_db):
    """OutreachEvent rejects dry_run=1, enforces uniqueness, and uses UTC-naive timestamps."""
    _, _, _, email, thread, draft = _seed_thread_and_draft(test_db)
    app_rec = _make_approval(draft=draft, thread=thread, email=email, status="active")
    test_db.add(app_rec)
    test_db.flush()

    attempt = SendAttempt(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        idempotency_key=_sha256_hex("oe-attempt"),
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_sha256_hex("fp"),
        provider="mock_live",
        status="accepted",
        delivery_outcome="accepted",
        dispatch_started=1,
        attempt_number=1,
        recipient_address=email.address,
        dry_run=0,
    )
    test_db.add(attempt)
    test_db.commit()

    # dry_run=1 blocked by ck_outreach_events_live_only
    dry_event = OutreachEvent(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        send_attempt_id=attempt.id,
        event_type="initial",
        followup_number=None,
        provider="dry_run",
        delivery_outcome="accepted",
        recipient_address=email.address,
        dry_run=1,
    )
    test_db.add(dry_event)
    with pytest.raises(IntegrityError):
        test_db.commit()
    test_db.rollback()

    live_event = OutreachEvent(
        outreach_thread_id=thread.id,
        draft_id=draft.id,
        approval_id=app_rec.id,
        send_attempt_id=attempt.id,
        event_type="initial",
        followup_number=None,
        provider="mock_live",
        delivery_outcome="accepted",
        message_id="<live-1@example.com>",
        recipient_address=email.address,
        dry_run=0,
    )
    test_db.add(live_event)
    test_db.commit()

    # UTC-naive timestamp consistency and absence of created_at on OutreachEvent
    assert not hasattr(OutreachEvent, "created_at")
    assert live_event.sent_at.tzinfo is None
    assert attempt.created_at.tzinfo is None
    assert app_rec.approved_at.tzinfo is None

    # Verify required indexes exist on metadata/SQLite
    insp = inspect(test_db.connection())
    app_indexes = {idx["name"] for idx in insp.get_indexes("approvals")}
    sa_indexes = {idx["name"] for idx in insp.get_indexes("send_attempts")}
    oe_indexes = {idx["name"] for idx in insp.get_indexes("outreach_events")}
    assert {
        "uq_approvals_active_draft",
        "uq_approvals_active_initial",
        "uq_approvals_active_followup",
        "ix_approvals_thread_status",
    }.issubset(app_indexes)
    assert {
        "uq_send_attempts_thread_client_key",
        "uq_send_attempts_live_initial",
        "uq_send_attempts_live_followup",
        "uq_send_attempts_dryrun_inflight_initial",
        "uq_send_attempts_dryrun_inflight_followup",
        "ix_send_attempts_inflight_lease",
        "ix_send_attempts_quota_lookup",
    }.issubset(sa_indexes)
    assert {"uq_outreach_events_initial", "uq_outreach_events_followup"}.issubset(oe_indexes)


# --- C. Alembic Migration & Failure Tests ---


def test_alembic_stage5_upgrade_preserves_data_and_bounce_fk(monkeypatch):
    """Upgrading from c41d9e7a2b18 -> head preserves approvals, attempts, events, and bounces cleanly."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "stage5_upgrade.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_c41_database(db_file)
            command.upgrade(cfg, "head")

            conn = sqlite3.connect(db_file)
            conn.execute("PRAGMA foreign_keys=ON;")
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

            app_rows = conn.execute(
                "SELECT id, selected_email_address_id, draft_type, followup_number, status, recipient_address, invalidation_reason "
                "FROM approvals ORDER BY id"
            ).fetchall()
            assert len(app_rows) == 2
            # Older duplicate initial approval invalidated; newer kept active
            assert app_rows[0] == (
                ids["app1_id"],
                ids["email_id"],
                "initial",
                None,
                "invalidated",
                "jane.doe@example.com",
                "migration_backfill_superseded",
            )
            assert app_rows[1] == (
                ids["app2_id"],
                ids["email_id"],
                "initial",
                None,
                "active",
                "jane.doe@example.com",
                None,
            )

            sa_row = conn.execute(
                "SELECT id, status, delivery_outcome, dispatch_started, draft_type, provider, length(request_fingerprint) "
                "FROM send_attempts WHERE id = ?",
                (ids["attempt_id"],),
            ).fetchone()
            assert sa_row == (
                ids["attempt_id"],
                "accepted",
                "accepted",
                1,
                "initial",
                "legacy_unconfigured",
                64,
            )

            oe_row = conn.execute(
                "SELECT id, provider, delivery_outcome, dry_run FROM outreach_events WHERE id = ?",
                (ids["event_id"],),
            ).fetchone()
            assert oe_row == (ids["event_id"], "legacy_unconfigured", "accepted", 0)

            bounce_row = conn.execute(
                "SELECT id, outreach_event_id, email_address_id FROM bounces WHERE id = ?",
                (ids["bounce_id"],),
            ).fetchone()
            assert bounce_row == (ids["bounce_id"], ids["event_id"], ids["email_id"])

            paused_cfg = conn.execute(
                "SELECT value FROM app_config WHERE key = 'sending_paused'"
            ).fetchone()
            limit_cfg = conn.execute(
                "SELECT value FROM app_config WHERE key = 'daily_sending_limit'"
            ).fetchone()
            assert paused_cfg == ("false",)
            assert limit_cfg == ("20",)
            conn.close()
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()


def test_alembic_stage5_downgrade_success_and_lossless_refusals(monkeypatch):
    """Downgrade succeeds cleanly when representable, and refuses when historical approvals would be lost."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "stage5_downgrade.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_single_active_c41_database(db_file)
            command.upgrade(cfg, "head")

            # Clean roundtrip downgrade with 1 active approval preserves all rows & bounce FK
            # and restores legacy 'sent' status for provider='legacy_unconfigured' attempts.
            command.downgrade(cfg, "c41d9e7a2b18")
            conn = sqlite3.connect(db_file)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM send_attempts").fetchone()[0] == 1
            assert conn.execute(
                "SELECT status, recipient_address, message_id, dry_run FROM send_attempts WHERE id = ?",
                (ids["attempt_id"],),
            ).fetchone() == ("sent", "alex@roundtrip.example", "<msg-r@local>", 0)
            assert conn.execute("SELECT COUNT(*) FROM outreach_events").fetchone()[0] == 1
            assert conn.execute(
                "SELECT outreach_event_id FROM bounces WHERE id = ?", (ids["bounce_id"],)
            ).fetchone() == (ids["event_id"],)
            conn.close()

            # Re-upgrade to head and verify legacy 'sent' maps back cleanly to 'accepted'.
            command.upgrade(cfg, "head")
            conn = sqlite3.connect(db_file)
            assert conn.execute(
                "SELECT status, delivery_outcome, provider FROM send_attempts WHERE id = ?",
                (ids["attempt_id"],),
            ).fetchone() == ("accepted", "accepted", "legacy_unconfigured")
            conn.close()

            # Add a Stage 5 dry_run attempt (provider='dry_run') and verify clean downgrade leaves it 'accepted'
            # while still restoring legacy_unconfigured attempt to 'sent'.
            conn = sqlite3.connect(db_file)
            conn.execute("PRAGMA foreign_keys=ON;")
            thread_id, draft_id = conn.execute(
                "SELECT outreach_thread_id, draft_id FROM approvals WHERE id = ?",
                (ids["app_id"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO send_attempts (outreach_thread_id, draft_id, approval_id, idempotency_key, "
                "draft_type, followup_number, request_fingerprint, provider, status, delivery_outcome, "
                "dispatch_started, attempt_number, recipient_address, dry_run, created_at, started_at, completed_at) "
                "VALUES (?, ?, ?, ?, 'initial', NULL, ?, 'dry_run', 'accepted', 'accepted', 1, 2, 'alex@roundtrip.example', "
                "1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                (thread_id, draft_id, ids["app_id"], _sha256_hex("dg-dryrun-keep"), _sha256_hex("fp-dryrun-keep")),
            )
            dryrun_keep_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
            conn.close()

            command.downgrade(cfg, "c41d9e7a2b18")
            conn = sqlite3.connect(db_file)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute(
                "SELECT status FROM send_attempts WHERE id = ?", (ids["attempt_id"],)
            ).fetchone() == ("sent",)
            assert conn.execute(
                "SELECT status FROM send_attempts WHERE id = ?", (dryrun_keep_id,)
            ).fetchone() == ("accepted",)
            conn.execute("DELETE FROM send_attempts WHERE id = ?", (dryrun_keep_id,))
            conn.commit()
            conn.close()

            # Re-upgrade to head and verify refusal on non-active status
            command.upgrade(cfg, "head")
            conn = sqlite3.connect(db_file)
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute(
                "UPDATE approvals SET status = 'revoked', invalidated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (ids["app_id"],),
            )
            conn.commit()
            conn.close()

            with pytest.raises(RuntimeError, match="non-active historical approvals"):
                command.downgrade(cfg, "c41d9e7a2b18")

            # Verify refusal on duplicate draft_id history (revoked + active)
            conn = sqlite3.connect(db_file)
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute(
                "INSERT INTO approvals (draft_id, outreach_thread_id, selected_email_address_id, draft_type, followup_number, status, approved_content_hash, recipient_address, subject_snapshot, body_snapshot, approved_at) "
                "SELECT draft_id, outreach_thread_id, selected_email_address_id, draft_type, followup_number, 'active', ?, recipient_address, subject_snapshot, body_snapshot, CURRENT_TIMESTAMP "
                "FROM approvals WHERE id = ?",
                (_sha256_hex("reapproved"), ids["app_id"]),
            )
            conn.commit()
            conn.close()

            with pytest.raises(RuntimeError, match="multiple approval records"):
                command.downgrade(cfg, "c41d9e7a2b18")

            conn = sqlite3.connect(db_file)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 2
            conn.close()
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()


@pytest.mark.parametrize("failure_stage", ["before_approvals", "during_approvals", "during_outreach_events"])
def test_alembic_stage5_migration_failures_preserve_data_and_fks(monkeypatch, failure_stage):
    """Failures before approvals, during approvals rebuild, or during outreach_events rebuild roll back cleanly."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, f"stage5_fail_{failure_stage}.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_c41_database(
                db_file,
                dry_run_event=1 if failure_stage == "before_approvals" else 0,
            )

            if failure_stage == "during_approvals":
                orig_create_fk = BatchOperations.create_foreign_key

                def boom_approvals(self, constraint_name, *args, **kwargs):
                    if constraint_name == "fk_approvals_selected_email_address_id":
                        raise RuntimeError("injected approvals rebuild failure")
                    return orig_create_fk(self, constraint_name, *args, **kwargs)

                monkeypatch.setattr(BatchOperations, "create_foreign_key", boom_approvals)

            elif failure_stage == "during_outreach_events":
                orig_create_uq = BatchOperations.create_unique_constraint

                def boom_events(self, constraint_name, *args, **kwargs):
                    if constraint_name == "uq_outreach_events_send_attempt":
                        raise RuntimeError("injected outreach_events rebuild failure")
                    return orig_create_uq(self, constraint_name, *args, **kwargs)

                monkeypatch.setattr(BatchOperations, "create_unique_constraint", boom_events)

            with pytest.raises(RuntimeError):
                command.upgrade(cfg, "head")

            with closing(sqlite3.connect(db_file)) as conn:
                conn.execute("PRAGMA foreign_keys=ON;")
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
                assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("c41d9e7a2b18",)
                assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 2
                assert conn.execute("SELECT COUNT(*) FROM send_attempts").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM outreach_events").fetchone()[0] == 1
                assert conn.execute(
                    "SELECT outreach_event_id, email_address_id FROM bounces WHERE id = ?",
                    (ids["bounce_id"],),
                ).fetchone() == (ids["event_id"], ids["email_id"])
                # Ensure approvals still retains pre-migration columns (status was rolled back)
                app_cols = {row[1] for row in conn.execute("PRAGMA table_info(approvals)").fetchall()}
                assert "status" not in app_cols
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()


# --- D. SQLite Lock Contention Tests (Independent Sessions & Processes) ---


def _reserve_pending_attempt_boundary(
    engine,
    *,
    thread_id: int,
    draft_id: int,
    approval_id: int,
    recipient_address: str,
    attempt_number: int,
    idem_seed: str,
    busy_timeout_ms: int | None = None,
) -> SendAttempt:
    """Test-only database reservation boundary demonstrating fail-closed pre-dispatch behavior."""
    SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = SessionCls()
    try:
        if busy_timeout_ms is not None:
            db.execute(text(f"PRAGMA busy_timeout={int(busy_timeout_ms)};"))
        try:
            db.execute(text("BEGIN IMMEDIATE"))
        except OperationalError as exc:
            db.rollback()
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise RetryableReservationError("Database is busy; retry reservation safely.") from exc
            raise

        attempt = SendAttempt(
            outreach_thread_id=thread_id,
            draft_id=draft_id,
            approval_id=approval_id,
            idempotency_key=_sha256_hex(idem_seed),
            draft_type="initial",
            followup_number=None,
            request_fingerprint=_sha256_hex("fp"),
            provider="dry_run",
            status="pending",
            delivery_outcome=None,
            dispatch_started=0,
            attempt_number=attempt_number,
            recipient_address=recipient_address,
            dry_run=1,
        )
        db.add(attempt)
        db.commit()
        db.refresh(attempt)
        return attempt
    except Exception:
        if db.in_transaction():
            db.rollback()
        raise
    finally:
        db.close()


_PROCESS_HOLD_WRITE_LOCK_SCRIPT = """
import sqlite3
import sys

conn = sqlite3.connect(sys.argv[1], isolation_level=None)
try:
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE app_config SET value = value WHERE key = 'sending_paused'")
    print("LOCKED", flush=True)
    sys.stdin.readline()
    conn.execute("COMMIT")
finally:
    conn.close()
"""


def test_sqlite_lock_contention_independent_sessions_fail_closed(monkeypatch):
    """Lock contention across independent sessions raises bounded retryable error with zero dispatch."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "contention_sessions.db")
        cfg = _alembic_config(backend_dir)

        orig_url = cfg.get_main_option("sqlalchemy.url")
        assert orig_url is not None
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "head")
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()

        engine_a = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
        engine_b = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
        event.listen(engine_a, "connect", set_sqlite_pragmas)
        event.listen(engine_b, "connect", set_sqlite_pragmas)

        try:
            SessionA = sessionmaker(autocommit=False, autoflush=False, bind=engine_a)
            db_a = SessionA()
            _, _, _, email, thread, draft = _seed_thread_and_draft(db_a)
            app_rec = _make_approval(draft=draft, thread=thread, email=email, status="active")
            db_a.add(app_rec)
            db_a.commit()
            thread_id, draft_id, app_id, addr = thread.id, draft.id, app_rec.id, email.address

            # Session A acquires exclusive write lock via BEGIN IMMEDIATE
            db_a.execute(text("BEGIN IMMEDIATE"))
            db_a.execute(text("UPDATE outreach_threads SET updated_at = updated_at WHERE id = :tid"), {"tid": thread_id})

            dispatched = False
            t0 = time.monotonic()
            with pytest.raises(RetryableReservationError, match="retry reservation"):
                _reserve_pending_attempt_boundary(
                    engine_b,
                    thread_id=thread_id,
                    draft_id=draft_id,
                    approval_id=app_id,
                    recipient_address=addr,
                    attempt_number=1,
                    idem_seed="contended-1",
                    busy_timeout_ms=100,
                )
                dispatched = True
            elapsed = time.monotonic() - t0
            assert dispatched is False
            assert elapsed < 2.0

            # Release Session A lock; retry succeeds cleanly
            db_a.commit()
            db_a.close()

            reserved = _reserve_pending_attempt_boundary(
                engine_b,
                thread_id=thread_id,
                draft_id=draft_id,
                approval_id=app_id,
                recipient_address=addr,
                attempt_number=1,
                idem_seed="contended-1",
                busy_timeout_ms=100,
            )
            assert reserved.status == "pending"
            assert reserved.dispatch_started == 0

            with engine_b.connect() as check_conn:
                count = check_conn.execute(text("SELECT COUNT(*) FROM send_attempts")).scalar()
                assert count == 1
        finally:
            engine_a.dispose()
            engine_b.dispose()


def test_sqlite_lock_contention_independent_processes(monkeypatch):
    """Independent OS process holding SQLite lock triggers bounded error, then succeeds via busy_timeout."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "contention_proc.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "head")
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()

        engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
        event.listen(engine, "connect", set_sqlite_pragmas)
        try:
            SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
            db = SessionLocal()
            _, _, _, email, thread, draft = _seed_thread_and_draft(db)
            app_rec = _make_approval(draft=draft, thread=thread, email=email, status="active")
            db.add(app_rec)
            db.commit()
            thread_id, draft_id, app_id, addr = thread.id, draft.id, app_rec.id, email.address
            db.close()

            proc = subprocess.Popen(
                [sys.executable, "-u", "-c", _PROCESS_HOLD_WRITE_LOCK_SCRIPT, db_file],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                ready_line = proc.stdout.readline().strip()
                if ready_line != "LOCKED":
                    stderr_out = proc.stderr.read() if proc.stderr is not None else ""
                    raise AssertionError(f"Lock-holder process failed to signal LOCKED (got {ready_line!r}): {stderr_out}")
                dispatched = False
                with pytest.raises(RetryableReservationError, match="retry reservation"):
                    _reserve_pending_attempt_boundary(
                        engine,
                        thread_id=thread_id,
                        draft_id=draft_id,
                        approval_id=app_id,
                        recipient_address=addr,
                        attempt_number=1,
                        idem_seed="proc-contended",
                        busy_timeout_ms=100,
                    )
                    dispatched = True
                assert dispatched is False
            finally:
                if proc.stdin is not None and not proc.stdin.closed:
                    try:
                        proc.stdin.write("RELEASE\n")
                        proc.stdin.flush()
                        proc.stdin.close()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5.0)

            assert proc.returncode == 0

            # Now default busy_timeout=5000 handles reservation cleanly after lock release
            reserved = _reserve_pending_attempt_boundary(
                engine,
                thread_id=thread_id,
                draft_id=draft_id,
                approval_id=app_id,
                recipient_address=addr,
                attempt_number=1,
                idem_seed="proc-contended",
            )
            assert reserved.status == "pending"
            assert reserved.dispatch_started == 0
        finally:
            engine.dispose()


# --- E. Stage 5 Task 1 Review Regression Coverage (Migration Integrity, FKs & Schema Drift) ---


def _normalize_sqlite_sql_clause(raw_sql) -> str | None:
    """Normalize SQLite partial-index WHERE and CHECK clauses across formatting differences."""
    if raw_sql is None:
        return None
    clause = str(raw_sql).strip()
    while clause.startswith("(") and clause.endswith(")"):
        depth = 0
        balanced_outer = True
        for ch in clause[:-1]:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if depth == 0:
                balanced_outer = False
                break
        if not balanced_outer:
            break
        clause = clause[1:-1].strip()
    clause = re.sub(r"\s+", " ", clause)
    return clause.replace('"', "")


def _collect_schema_differences(orm_engine, mig_engine) -> list[str]:
    """Compare ORM-created schema vs Alembic-migrated schema across tables, columns, indexes, checks, UCs, and FKs."""
    orm_insp = inspect(orm_engine)
    mig_insp = inspect(mig_engine)
    diffs: list[str] = []

    orm_tables = set(orm_insp.get_table_names())
    mig_tables = set(mig_insp.get_table_names()) - {"alembic_version"}
    if orm_tables != mig_tables:
        diffs.append(
            f"table set mismatch: only_in_orm={sorted(orm_tables - mig_tables)}, "
            f"only_in_mig={sorted(mig_tables - orm_tables)}"
        )

    for table in sorted(orm_tables & mig_tables):
        orm_cols = {
            c["name"]: (str(c["type"]).upper(), bool(c["nullable"]), bool(c["primary_key"]), c.get("default"))
            for c in orm_insp.get_columns(table)
        }
        mig_cols = {
            c["name"]: (str(c["type"]).upper(), bool(c["nullable"]), bool(c["primary_key"]), c.get("default"))
            for c in mig_insp.get_columns(table)
        }
        if orm_cols != mig_cols:
            changed = {
                k: (orm_cols.get(k), mig_cols.get(k))
                for k in sorted(set(orm_cols) | set(mig_cols))
                if orm_cols.get(k) != mig_cols.get(k)
            }
            diffs.append(f"columns[{table}]: {changed}")

        orm_idxs = {
            idx["name"]: (
                tuple(idx["column_names"]),
                bool(idx["unique"]),
                _normalize_sqlite_sql_clause(idx.get("dialect_options", {}).get("sqlite_where")),
            )
            for idx in orm_insp.get_indexes(table)
        }
        mig_idxs = {
            idx["name"]: (
                tuple(idx["column_names"]),
                bool(idx["unique"]),
                _normalize_sqlite_sql_clause(idx.get("dialect_options", {}).get("sqlite_where")),
            )
            for idx in mig_insp.get_indexes(table)
        }
        if orm_idxs != mig_idxs:
            diffs.append(f"indexes[{table}]: orm={orm_idxs} mig={mig_idxs}")

        orm_checks = sorted(
            (ck.get("name") or "", _normalize_sqlite_sql_clause(ck.get("sqltext")))
            for ck in orm_insp.get_check_constraints(table)
        )
        mig_checks = sorted(
            (ck.get("name") or "", _normalize_sqlite_sql_clause(ck.get("sqltext")))
            for ck in mig_insp.get_check_constraints(table)
        )
        if orm_checks != mig_checks:
            diffs.append(f"checks[{table}]: orm={orm_checks} mig={mig_checks}")

        orm_ucs = sorted(
            (uc.get("name") or "", tuple(uc["column_names"]))
            for uc in orm_insp.get_unique_constraints(table)
        )
        mig_ucs = sorted(
            (uc.get("name") or "", tuple(uc["column_names"]))
            for uc in mig_insp.get_unique_constraints(table)
        )
        if orm_ucs != mig_ucs:
            diffs.append(f"unique_constraints[{table}]: orm={orm_ucs} mig={mig_ucs}")

        orm_fks = sorted(
            (
                fk["referred_table"],
                tuple(fk["constrained_columns"]),
                tuple(fk["referred_columns"]),
                (fk.get("options") or {}).get("ondelete"),
            )
            for fk in orm_insp.get_foreign_keys(table)
        )
        mig_fks = sorted(
            (
                fk["referred_table"],
                tuple(fk["constrained_columns"]),
                tuple(fk["referred_columns"]),
                (fk.get("options") or {}).get("ondelete"),
            )
            for fk in mig_insp.get_foreign_keys(table)
        )
        if orm_fks != mig_fks:
            diffs.append(f"foreign_keys[{table}]: orm={orm_fks} mig={mig_fks}")

    return diffs


def test_orm_metadata_matches_alembic_head_schema(monkeypatch):
    """ORM domain metadata and Alembic upgrade head produce equivalent schemas across all tables."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    # Exclude test-only ORM models (e.g. tests/test_health.py ParentItem/ChildItem) bound on shared Base.
    domain_tables = [
        mapper.local_table
        for mapper in Base.registry.mappers
        if mapper.class_.__module__.startswith("app.models.")
    ]
    assert domain_tables, "Expected ORM metadata under app.models.* to yield domain tables"
    expected_tables = {tbl.name for tbl in domain_tables}
    domain_metadata = MetaData()
    for tbl in domain_tables:
        tbl.to_metadata(domain_metadata)

    with tempfile.TemporaryDirectory() as tmpdir:
        orm_db = os.path.join(tmpdir, "orm_schema.db")
        mig_db = os.path.join(tmpdir, "mig_schema.db")

        orm_engine = create_engine(f"sqlite:///{orm_db}", connect_args={"check_same_thread": False})
        event.listen(orm_engine, "connect", set_sqlite_pragmas)
        domain_metadata.create_all(orm_engine)

        monkeypatch.setenv("DATABASE_PATH", mig_db)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)
        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "head")
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()

        mig_engine = create_engine(f"sqlite:///{mig_db}", connect_args={"check_same_thread": False})
        event.listen(mig_engine, "connect", set_sqlite_pragmas)
        try:
            assert set(inspect(mig_engine).get_table_names()) - {"alembic_version"} == expected_tables
            assert _collect_schema_differences(orm_engine, mig_engine) == []
            with mig_engine.connect() as conn:
                mc = MigrationContext.configure(conn)
                assert compare_metadata(mc, domain_metadata) == []

            # Prove comparator detects real schema drift if an index is dropped.
            with mig_engine.begin() as conn:
                conn.execute(text("DROP INDEX uq_approvals_active_draft"))
            drift = _collect_schema_differences(orm_engine, mig_engine)
            assert any("indexes[approvals]" in item and "uq_approvals_active_draft" in item for item in drift)
        finally:
            orm_engine.dispose()
            mig_engine.dispose()


def test_stage5_migration_foreign_keys_enabled_on_fresh_connection(monkeypatch):
    """After migrating to head and closing migration connection, fresh engine connections enforce FKs automatically."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "stage5_fk_fresh.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_single_active_c41_database(db_file)
            command.upgrade(cfg, "head")
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()

        # Open a fresh SQLite connection via Tandora's engine setup without manual PRAGMA foreign_keys=ON in test.
        engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
        event.listen(engine, "connect", set_sqlite_pragmas)
        try:
            with engine.connect() as conn:
                assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
                assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []

                # Active FK enforcement must reject referencing a nonexistent draft_id.
                app_row = conn.execute(
                    text("SELECT outreach_thread_id, selected_email_address_id FROM approvals WHERE id = :id"),
                    {"id": ids["app_id"]},
                ).fetchone()
                with pytest.raises(IntegrityError):
                    conn.execute(
                        text(
                            "INSERT INTO approvals (draft_id, outreach_thread_id, selected_email_address_id, draft_type, "
                            "followup_number, status, approved_content_hash, recipient_address, subject_snapshot, "
                            "body_snapshot, approved_at) "
                            "VALUES (999999, :tid, :eid, 'initial', NULL, 'active', :h, 'bad@example.com', 'S', 'B', CURRENT_TIMESTAMP)"
                        ),
                        {"tid": app_row[0], "eid": app_row[1], "h": _sha256_hex("orphan-fk")},
                    )
        finally:
            engine.dispose()


def test_alembic_stage5_approval_backfill_normalizes_matching_recipient(monkeypatch):
    """Upgrade accepts case/whitespace differences between EmailAddress.address and approval.recipient_address."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "stage5_app_match.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_single_active_c41_database(db_file)
            with closing(sqlite3.connect(db_file)) as conn:
                conn.execute("PRAGMA foreign_keys=ON;")
                email_id = conn.execute("SELECT id FROM email_addresses").fetchone()[0]
                conn.execute(
                    "UPDATE email_addresses SET address = '  Alex@RoundTrip.Example ' WHERE id = ?",
                    (email_id,),
                )
                conn.execute(
                    "UPDATE approvals SET recipient_address = 'ALEX@roundtrip.example  ' WHERE id = ?",
                    (ids["app_id"],),
                )
                conn.commit()

            command.upgrade(cfg, "head")

            with closing(sqlite3.connect(db_file)) as conn:
                row = conn.execute(
                    "SELECT selected_email_address_id, recipient_address FROM approvals WHERE id = ?",
                    (ids["app_id"],),
                ).fetchone()
                assert row == (email_id, "alex@roundtrip.example")
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()


def test_alembic_stage5_approval_backfill_refuses_recipient_mismatch(monkeypatch):
    """Upgrade fails safely identifying affected rows if thread selected email diverges from approval recipient."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "stage5_app_mismatch.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_single_active_c41_database(db_file)
            with closing(sqlite3.connect(db_file)) as conn:
                conn.execute("PRAGMA foreign_keys=ON;")
                # Add another email on the same contact to verify migration does NOT guess or rebind silently.
                contact_id = conn.execute("SELECT contact_id FROM email_addresses").fetchone()[0]
                conn.execute(
                    "INSERT INTO email_addresses (external_id, contact_id, address, is_primary, source, captured_at, suppressed, created_at, updated_at) "
                    "VALUES ('em-alt', ?, 'old.approved@roundtrip.example', 0, 'manual', '2026-11-01 10:00:00', 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
                    (contact_id,),
                )
                conn.execute(
                    "UPDATE approvals SET recipient_address = 'old.approved@roundtrip.example' WHERE id = ?",
                    (ids["app_id"],),
                )
                conn.commit()

            with pytest.raises(
                RuntimeError,
                match=rf"approval_id={ids['app_id']}.*old\.approved@roundtrip\.example.*alex@roundtrip\.example",
            ):
                command.upgrade(cfg, "head")

            with closing(sqlite3.connect(db_file)) as conn:
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
                assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("c41d9e7a2b18",)
                app_cols = {row[1] for row in conn.execute("PRAGMA table_info(approvals)").fetchall()}
                assert "selected_email_address_id" not in app_cols
                assert conn.execute(
                    "SELECT recipient_address FROM approvals WHERE id = ?",
                    (ids["app_id"],),
                ).fetchone() == ("old.approved@roundtrip.example",)
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()


@pytest.mark.parametrize(
    "incompatible_case",
    [
        "pending_attempt",
        "unknown_attempt",
        "reconciled_attempt",
        "failed_predispatch_attempt",
        "stage5_provider_attempt",
        "stage5_outreach_event",
    ],
)
def test_alembic_stage5_downgrade_refuses_incompatible_send_attempts_and_events(monkeypatch, incompatible_case):
    """Downgrade refuses lossy/Stage-5 send_attempts and outreach_events states before mutating schema."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, f"stage5_dg_{incompatible_case}.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_single_active_c41_database(db_file)
            command.upgrade(cfg, "head")

            with closing(sqlite3.connect(db_file)) as conn:
                conn.execute("PRAGMA foreign_keys=ON;")
                row = conn.execute(
                    "SELECT outreach_thread_id, draft_id FROM approvals WHERE id = ?",
                    (ids["app_id"],),
                ).fetchone()
                thread_id, draft_id = row

                if incompatible_case == "pending_attempt":
                    conn.execute(
                        "INSERT INTO send_attempts (outreach_thread_id, draft_id, approval_id, idempotency_key, "
                        "draft_type, followup_number, request_fingerprint, provider, status, delivery_outcome, "
                        "dispatch_started, attempt_number, recipient_address, dry_run, created_at, lease_token, lease_expires_at) "
                        "VALUES (?, ?, ?, ?, 'initial', NULL, ?, 'smtp', 'pending', NULL, 0, 2, 'alex@roundtrip.example', "
                        "1, CURRENT_TIMESTAMP, ?, CURRENT_TIMESTAMP)",
                        (thread_id, draft_id, ids["app_id"], _sha256_hex("dg-pending"), _sha256_hex("fp-pending"), str(uuid.uuid4())),
                    )
                elif incompatible_case == "unknown_attempt":
                    conn.execute(
                        "DELETE FROM outreach_events WHERE send_attempt_id = ?",
                        (ids["attempt_id"],),
                    )
                    conn.execute(
                        "UPDATE send_attempts SET status = 'unknown', delivery_outcome = 'unknown', dispatch_started = 1 WHERE id = ?",
                        (ids["attempt_id"],),
                    )
                elif incompatible_case == "reconciled_attempt":
                    conn.execute(
                        "UPDATE send_attempts SET reconciled_at = CURRENT_TIMESTAMP, reconciled_outcome = 'accepted', "
                        "reconciliation_notes = 'Verified in Sent folder' WHERE id = ?",
                        (ids["attempt_id"],),
                    )
                elif incompatible_case == "failed_predispatch_attempt":
                    conn.execute(
                        "DELETE FROM outreach_events WHERE send_attempt_id = ?",
                        (ids["attempt_id"],),
                    )
                    conn.execute(
                        "UPDATE send_attempts SET status = 'failed', delivery_outcome = 'failed', dispatch_started = 0 WHERE id = ?",
                        (ids["attempt_id"],),
                    )
                elif incompatible_case == "stage5_provider_attempt":
                    conn.execute(
                        "UPDATE send_attempts SET provider = 'smtp', client_idempotency_key = 'cli-key-1' WHERE id = ?",
                        (ids["attempt_id"],),
                    )
                elif incompatible_case == "stage5_outreach_event":
                    conn.execute(
                        "UPDATE outreach_events SET provider = 'smtp' WHERE id = ?",
                        (ids["event_id"],),
                    )
                conn.commit()

            with pytest.raises(RuntimeError, match="Cannot downgrade Stage 5 schema"):
                command.downgrade(cfg, "c41d9e7a2b18")

            with closing(sqlite3.connect(db_file)) as conn:
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
                assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("e1a7f3c9d052",)
                sa_cols = {r[1] for r in conn.execute("PRAGMA table_info(send_attempts)").fetchall()}
                oe_cols = {r[1] for r in conn.execute("PRAGMA table_info(outreach_events)").fetchall()}
                assert {"lease_token", "dispatch_started", "delivery_outcome"}.issubset(sa_cols)
                assert {"provider", "delivery_outcome"}.issubset(oe_cols)
                if incompatible_case == "stage5_provider_attempt":
                    assert conn.execute(
                        "SELECT status, provider FROM send_attempts WHERE id = ?",
                        (ids["attempt_id"],),
                    ).fetchone() == ("accepted", "smtp")
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()


@pytest.mark.parametrize(
    "mismatch_mode",
    ["selected_email_address_id", "recipient_address"],
)
def test_alembic_stage5_downgrade_refuses_mismatched_bound_approvals(monkeypatch, mismatch_mode):
    """Downgrade refuses before mutating schema if approval binding diverges from thread selected email."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, f"stage5_dg_app_mismatch_{mismatch_mode}.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        cfg = _alembic_config(backend_dir)

        orig_cwd = os.getcwd()
        try:
            os.chdir(backend_dir)
            command.upgrade(cfg, "c41d9e7a2b18")
            ids = _seed_single_active_c41_database(db_file)
            command.upgrade(cfg, "head")

            with closing(sqlite3.connect(db_file)) as conn:
                conn.execute("PRAGMA foreign_keys=ON;")
                contact_id, thread_email_id = conn.execute(
                    "SELECT t.contact_id, t.selected_email_address_id "
                    "FROM approvals a JOIN outreach_threads t ON t.id = a.outreach_thread_id "
                    "WHERE a.id = ?",
                    (ids["app_id"],),
                ).fetchone()
                if mismatch_mode == "selected_email_address_id":
                    conn.execute(
                        "INSERT INTO email_addresses (external_id, contact_id, address, is_primary, source, captured_at, suppressed, created_at, updated_at) "
                        "VALUES ('em-alt-dg', ?, 'alt.dg@roundtrip.example', 0, 'manual', '2026-11-01 10:00:00', 0, '2026-11-01 10:00:00', '2026-11-01 10:00:00')",
                        (contact_id,),
                    )
                    alt_email_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    conn.execute(
                        "UPDATE approvals SET selected_email_address_id = ? WHERE id = ?",
                        (alt_email_id, ids["app_id"]),
                    )
                    expected_selected_id = alt_email_id
                    expected_recipient = "alex@roundtrip.example"
                else:
                    conn.execute(
                        "UPDATE approvals SET recipient_address = 'diverged@roundtrip.example' WHERE id = ?",
                        (ids["app_id"],),
                    )
                    expected_selected_id = thread_email_id
                    expected_recipient = "diverged@roundtrip.example"
                conn.commit()

            with pytest.raises(
                RuntimeError,
                match=rf"Cannot downgrade Stage 5 schema: approval selected_email_address_id binding.*approval_id\(s\) \[{ids['app_id']}\]",
            ):
                command.downgrade(cfg, "c41d9e7a2b18")

            with closing(sqlite3.connect(db_file)) as conn:
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
                assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("e1a7f3c9d052",)
                app_cols = {r[1] for r in conn.execute("PRAGMA table_info(approvals)").fetchall()}
                sa_cols = {r[1] for r in conn.execute("PRAGMA table_info(send_attempts)").fetchall()}
                oe_cols = {r[1] for r in conn.execute("PRAGMA table_info(outreach_events)").fetchall()}
                assert {"selected_email_address_id", "draft_type", "status"}.issubset(app_cols)
                assert {"provider", "delivery_outcome", "lease_token"}.issubset(sa_cols)
                assert {"provider", "delivery_outcome"}.issubset(oe_cols)
                assert conn.execute(
                    "SELECT selected_email_address_id, recipient_address, status FROM approvals WHERE id = ?",
                    (ids["app_id"],),
                ).fetchone() == (expected_selected_id, expected_recipient, "active")
                assert conn.execute("SELECT COUNT(*) FROM send_attempts").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM outreach_events").fetchone()[0] == 1
                assert conn.execute(
                    "SELECT outreach_event_id FROM bounces WHERE id = ?",
                    (ids["bounce_id"],),
                ).fetchone() == (ids["event_id"],)
        finally:
            os.chdir(orig_cwd)
            get_settings.cache_clear()
