"""add_stage5_approval_and_sending_schema

Revision ID: e1a7f3c9d052
Revises: c41d9e7a2b18
Create Date: 2026-11-30 15:00:00.000000

"""
from collections.abc import Sequence
import hashlib
import json
from typing import Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e1a7f3c9d052"
down_revision: Union[str, None] = "c41d9e7a2b18"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _compute_legacy_fingerprint(
    *,
    thread_id: int,
    draft_id: int,
    approval_id: int,
    draft_type: str,
    followup_number: int | None,
    dry_run: int,
) -> str:
    payload = json.dumps(
        {
            "thread_id": thread_id,
            "draft_id": draft_id,
            "approval_id": approval_id,
            "draft_type": draft_type,
            "followup_number": followup_number,
            "dry_run": int(dry_run),
            "retry_of_attempt_id": None,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _validate_pre_upgrade_data(bind: sa.Connection) -> None:
    """Fail safely before disabling FKs or altering tables if existing data cannot migrate losslessly."""
    non_live_events = bind.execute(
        sa.text("SELECT COUNT(*) FROM outreach_events WHERE dry_run != 0")
    ).scalar() or 0
    if non_live_events > 0:
        raise RuntimeError(
            f"Cannot migrate outreach_events: found {non_live_events} row(s) with dry_run != 0."
        )

    invalid_events = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM outreach_events "
            "WHERE event_type NOT IN ('initial', 'followup') "
            "OR (event_type = 'initial' AND followup_number IS NOT NULL) "
            "OR (event_type = 'followup' AND (followup_number IS NULL OR followup_number NOT IN (1, 2, 3)))"
        )
    ).scalar() or 0
    if invalid_events > 0:
        raise RuntimeError(
            f"Cannot migrate outreach_events: found {invalid_events} row(s) with invalid event_type/followup_number."
        )

    dup_event_attempts = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM ("
            "  SELECT send_attempt_id FROM outreach_events GROUP BY send_attempt_id HAVING COUNT(*) > 1"
            ")"
        )
    ).scalar() or 0
    if dup_event_attempts > 0:
        raise RuntimeError(
            "Cannot migrate outreach_events: duplicate send_attempt_id rows violate uniqueness."
        )

    invalid_approvals = bind.execute(
        sa.text(
            "SELECT a.id FROM approvals a "
            "LEFT JOIN outreach_threads t ON t.id = a.outreach_thread_id "
            "LEFT JOIN email_addresses e ON e.id = t.selected_email_address_id "
            "LEFT JOIN drafts d ON d.id = a.draft_id "
            "WHERE t.id IS NULL OR t.selected_email_address_id IS NULL OR e.id IS NULL OR d.id IS NULL "
            "OR length(trim(COALESCE(a.recipient_address, ''))) = 0 "
            "OR d.draft_type NOT IN ('initial', 'followup') "
            "OR (d.draft_type = 'initial' AND d.followup_number IS NOT NULL) "
            "OR (d.draft_type = 'followup' AND (d.followup_number IS NULL OR d.followup_number NOT IN (1, 2, 3))) "
            "ORDER BY a.id"
        )
    ).fetchall()
    if invalid_approvals:
        bad_ids = ", ".join(str(row[0]) for row in invalid_approvals)
        raise RuntimeError(
            f"Cannot migrate approvals: row(s) [{bad_ids}] cannot be backfilled losslessly."
        )

    mismatched_approvals = bind.execute(
        sa.text(
            "SELECT a.id, a.outreach_thread_id, t.selected_email_address_id, "
            "       a.recipient_address, e.address "
            "FROM approvals a "
            "JOIN outreach_threads t ON t.id = a.outreach_thread_id "
            "JOIN email_addresses e ON e.id = t.selected_email_address_id "
            "WHERE lower(trim(COALESCE(e.address, ''))) != lower(trim(COALESCE(a.recipient_address, ''))) "
            "ORDER BY a.id"
        )
    ).fetchall()
    if mismatched_approvals:
        details = ", ".join(
            f"approval_id={row[0]} (thread_id={row[1]}, selected_email_address_id={row[2]}, "
            f"recorded={row[3]!r}, selected={row[4]!r})"
            for row in mismatched_approvals
        )
        raise RuntimeError(
            "Cannot migrate approvals: selected email address does not match recorded recipient_address "
            f"for {details}."
        )

    invalid_attempts = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM send_attempts sa "
            "LEFT JOIN drafts d ON d.id = sa.draft_id "
            "WHERE d.id IS NULL "
            "OR d.draft_type NOT IN ('initial', 'followup') "
            "OR (d.draft_type = 'initial' AND d.followup_number IS NOT NULL) "
            "OR (d.draft_type = 'followup' AND (d.followup_number IS NULL OR d.followup_number NOT IN (1, 2, 3))) "
            "OR sa.status NOT IN ('pending', 'sending', 'sent', 'accepted', 'failed', 'unknown') "
            "OR sa.dry_run NOT IN (0, 1)"
        )
    ).scalar() or 0
    if invalid_attempts > 0:
        raise RuntimeError(
            f"Cannot migrate send_attempts: found {invalid_attempts} row(s) with invalid draft or status metadata."
        )


def _assert_foreign_keys_clean(bind: sa.Connection) -> None:
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"SQLite foreign_key_check failed: {violations}")


def _ensure_sqlite_tx_started(bind: sa.Connection) -> None:
    """Open an explicit SQLite transaction so DDL + DML rebuilds roll back atomically on failure."""
    if not op.get_context().as_sql:
        driver_conn = getattr(bind.connection, "driver_connection", None)
        if not getattr(driver_conn, "in_transaction", False):
            op.execute(sa.text("BEGIN"))


def upgrade() -> None:
    """Apply Stage 5 approval history, send-attempt lifecycle, and live outreach-event constraints."""
    bind = op.get_bind()
    _validate_pre_upgrade_data(bind)

    # Disable foreign-key cascades outside an active transaction across all table rebuilds
    # so DROP TABLE during batch_alter_table never deletes send_attempts/outreach_events or nulls bounces.
    with op.get_context().autocommit_block():
        op.execute("PRAGMA foreign_keys=OFF")
    _ensure_sqlite_tx_started(bind)

    # --- 1. approvals: backfill new fields and replace UNIQUE(draft_id) with active partial indexes ---
    op.add_column("approvals", sa.Column("selected_email_address_id", sa.Integer(), nullable=True))
    op.add_column("approvals", sa.Column("draft_type", sa.String(length=50), nullable=True))
    op.add_column("approvals", sa.Column("followup_number", sa.Integer(), nullable=True))
    op.add_column(
        "approvals",
        sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
    )
    op.add_column("approvals", sa.Column("invalidated_at", sa.DateTime(), nullable=True))
    op.add_column("approvals", sa.Column("invalidation_reason", sa.String(length=255), nullable=True))

    op.execute(
        sa.text(
            "UPDATE approvals "
            "SET selected_email_address_id = ("
            "      SELECT t.selected_email_address_id "
            "      FROM outreach_threads t "
            "      JOIN email_addresses e ON e.id = t.selected_email_address_id "
            "      WHERE t.id = approvals.outreach_thread_id "
            "        AND lower(trim(COALESCE(e.address, ''))) = lower(trim(COALESCE(approvals.recipient_address, '')))"
            "    ), "
            "    draft_type = ("
            "      SELECT d.draft_type FROM drafts d WHERE d.id = approvals.draft_id"
            "    ), "
            "    followup_number = ("
            "      SELECT d.followup_number FROM drafts d WHERE d.id = approvals.draft_id"
            "    ), "
            "    recipient_address = lower(trim(recipient_address))"
        )
    )

    # Keep only the latest active approval per (thread, draft_type, followup_number); mark older ones invalidated.
    op.execute(
        sa.text(
            "UPDATE approvals "
            "SET status = 'invalidated', "
            "    invalidated_at = COALESCE(invalidated_at, CURRENT_TIMESTAMP), "
            "    invalidation_reason = COALESCE(invalidation_reason, 'migration_backfill_superseded') "
            "WHERE status = 'active' "
            "  AND EXISTS ("
            "    SELECT 1 FROM approvals newer "
            "    WHERE newer.outreach_thread_id = approvals.outreach_thread_id "
            "      AND newer.draft_type = approvals.draft_type "
            "      AND COALESCE(newer.followup_number, 0) = COALESCE(approvals.followup_number, 0) "
            "      AND newer.status = 'active' "
            "      AND ("
            "        newer.approved_at > approvals.approved_at "
            "        OR (newer.approved_at = approvals.approved_at AND newer.id > approvals.id)"
            "      )"
            "  )"
        )
    )

    with op.batch_alter_table(
        "approvals",
        naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"},
    ) as batch_op:
        batch_op.drop_constraint("uq_approvals_draft_id", type_="unique")
        batch_op.alter_column("selected_email_address_id", existing_type=sa.Integer(), nullable=False)
        batch_op.alter_column("draft_type", existing_type=sa.String(length=50), nullable=False)
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=32),
            nullable=False,
            server_default=None,
        )
        batch_op.create_foreign_key(
            "fk_approvals_selected_email_address_id",
            "email_addresses",
            ["selected_email_address_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch_op.create_check_constraint(
            "ck_approvals_draft_type", "draft_type IN ('initial', 'followup')"
        )
        batch_op.create_check_constraint(
            "ck_approvals_status", "status IN ('active', 'revoked', 'invalidated')"
        )
        batch_op.create_check_constraint(
            "ck_approvals_sequence_target",
            "(draft_type = 'initial' AND followup_number IS NULL) OR "
            "(draft_type = 'followup' AND followup_number IS NOT NULL AND followup_number IN (1, 2, 3))",
        )

    op.create_index(
        "uq_approvals_active_draft",
        "approvals",
        ["draft_id"],
        unique=True,
        sqlite_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "uq_approvals_active_initial",
        "approvals",
        ["outreach_thread_id", "draft_type"],
        unique=True,
        sqlite_where=sa.text("draft_type = 'initial' AND status = 'active'"),
    )
    op.create_index(
        "uq_approvals_active_followup",
        "approvals",
        ["outreach_thread_id", "draft_type", "followup_number"],
        unique=True,
        sqlite_where=sa.text("draft_type = 'followup' AND status = 'active'"),
    )
    op.create_index(
        "ix_approvals_thread_status",
        "approvals",
        ["outreach_thread_id", "status"],
        unique=False,
    )

    # --- 2. send_attempts: add Stage 5 columns, backfill existing rows, rebuild for CHECK/UNIQUE ---
    op.add_column("send_attempts", sa.Column("client_idempotency_key", sa.String(length=128), nullable=True))
    op.add_column("send_attempts", sa.Column("draft_type", sa.String(length=50), nullable=True))
    op.add_column("send_attempts", sa.Column("followup_number", sa.Integer(), nullable=True))
    op.add_column("send_attempts", sa.Column("request_fingerprint", sa.String(length=64), nullable=True))
    op.add_column("send_attempts", sa.Column("provider", sa.String(length=50), nullable=True))
    op.add_column("send_attempts", sa.Column("delivery_outcome", sa.String(length=32), nullable=True))
    op.add_column(
        "send_attempts",
        sa.Column("dispatch_started", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("send_attempts", sa.Column("error_type", sa.String(length=100), nullable=True))
    op.add_column("send_attempts", sa.Column("reconciled_at", sa.DateTime(), nullable=True))
    op.add_column("send_attempts", sa.Column("reconciled_outcome", sa.String(length=32), nullable=True))
    op.add_column("send_attempts", sa.Column("reconciliation_notes", sa.Text(), nullable=True))
    op.add_column("send_attempts", sa.Column("lease_expires_at", sa.DateTime(), nullable=True))
    op.add_column("send_attempts", sa.Column("lease_token", sa.String(length=36), nullable=True))

    existing_attempts = bind.execute(
        sa.text(
            "SELECT sa.id, sa.outreach_thread_id, sa.draft_id, sa.approval_id, sa.status, sa.dry_run, "
            "       sa.recipient_address, d.draft_type, d.followup_number "
            "FROM send_attempts sa "
            "JOIN drafts d ON d.id = sa.draft_id"
        )
    ).fetchall()
    for (
        attempt_id,
        thread_id,
        draft_id,
        approval_id,
        raw_status,
        dry_run_val,
        recipient_addr,
        d_type,
        fu_num,
    ) in existing_attempts:
        canonical_status = "accepted" if raw_status == "sent" else raw_status
        outcome = None if canonical_status in ("pending", "sending") else canonical_status
        dispatch_started = 0 if canonical_status == "pending" else 1
        provider_name = "dry_run" if int(dry_run_val) == 1 else "legacy_unconfigured"
        fingerprint = _compute_legacy_fingerprint(
            thread_id=thread_id,
            draft_id=draft_id,
            approval_id=approval_id,
            draft_type=d_type,
            followup_number=fu_num,
            dry_run=dry_run_val,
        )
        bind.execute(
            sa.text(
                "UPDATE send_attempts "
                "SET draft_type = :draft_type, "
                "    followup_number = :followup_number, "
                "    request_fingerprint = :fingerprint, "
                "    provider = :provider, "
                "    status = :status, "
                "    delivery_outcome = :delivery_outcome, "
                "    dispatch_started = :dispatch_started, "
                "    recipient_address = :recipient_address "
                "WHERE id = :attempt_id"
            ),
            {
                "draft_type": d_type,
                "followup_number": fu_num,
                "fingerprint": fingerprint,
                "provider": provider_name,
                "status": canonical_status,
                "delivery_outcome": outcome,
                "dispatch_started": dispatch_started,
                "recipient_address": (recipient_addr or "").strip().lower(),
                "attempt_id": attempt_id,
            },
        )

    with op.batch_alter_table("send_attempts") as batch_op:
        batch_op.alter_column("draft_type", existing_type=sa.String(length=50), nullable=False)
        batch_op.alter_column("request_fingerprint", existing_type=sa.String(length=64), nullable=False)
        batch_op.alter_column("provider", existing_type=sa.String(length=50), nullable=False)
        batch_op.alter_column(
            "dispatch_started",
            existing_type=sa.Integer(),
            nullable=False,
            server_default=None,
        )
        batch_op.create_check_constraint(
            "ck_send_attempts_status",
            "status IN ('pending', 'sending', 'accepted', 'failed', 'unknown')",
        )
        batch_op.create_check_constraint(
            "ck_send_attempts_delivery_outcome",
            "(status IN ('pending', 'sending') AND delivery_outcome IS NULL) OR "
            "(status IN ('accepted', 'failed', 'unknown') AND delivery_outcome IS NOT NULL AND delivery_outcome IN ('accepted', 'failed', 'unknown'))",
        )
        batch_op.create_check_constraint(
            "ck_send_attempts_draft_type", "draft_type IN ('initial', 'followup')"
        )
        batch_op.create_check_constraint(
            "ck_send_attempts_sequence_target",
            "(draft_type = 'initial' AND followup_number IS NULL) OR "
            "(draft_type = 'followup' AND followup_number IS NOT NULL AND followup_number IN (1, 2, 3))",
        )
        batch_op.create_check_constraint("ck_send_attempts_dry_run", "dry_run IN (0, 1)")
        batch_op.create_check_constraint(
            "ck_send_attempts_dispatch_started", "dispatch_started IN (0, 1)"
        )
        batch_op.create_check_constraint(
            "ck_send_attempts_reconciled_outcome",
            "reconciled_outcome IS NULL OR reconciled_outcome IN ('accepted', 'failed')",
        )
        batch_op.create_unique_constraint(
            "uq_send_attempts_thread_draft_attempt",
            ["outreach_thread_id", "draft_id", "attempt_number"],
        )

    op.create_index(
        "uq_send_attempts_thread_client_key",
        "send_attempts",
        ["outreach_thread_id", "client_idempotency_key"],
        unique=True,
        sqlite_where=sa.text("client_idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_send_attempts_live_initial",
        "send_attempts",
        ["outreach_thread_id", "draft_type"],
        unique=True,
        sqlite_where=sa.text(
            "dry_run = 0 AND draft_type = 'initial' AND status IN ('pending', 'sending', 'accepted', 'unknown')"
        ),
    )
    op.create_index(
        "uq_send_attempts_live_followup",
        "send_attempts",
        ["outreach_thread_id", "draft_type", "followup_number"],
        unique=True,
        sqlite_where=sa.text(
            "dry_run = 0 AND draft_type = 'followup' AND status IN ('pending', 'sending', 'accepted', 'unknown')"
        ),
    )
    op.create_index(
        "uq_send_attempts_dryrun_inflight_initial",
        "send_attempts",
        ["outreach_thread_id", "draft_type"],
        unique=True,
        sqlite_where=sa.text(
            "dry_run = 1 AND draft_type = 'initial' AND status IN ('pending', 'sending', 'unknown')"
        ),
    )
    op.create_index(
        "uq_send_attempts_dryrun_inflight_followup",
        "send_attempts",
        ["outreach_thread_id", "draft_type", "followup_number"],
        unique=True,
        sqlite_where=sa.text(
            "dry_run = 1 AND draft_type = 'followup' AND status IN ('pending', 'sending', 'unknown')"
        ),
    )
    op.create_index(
        "ix_send_attempts_inflight_lease",
        "send_attempts",
        ["lease_expires_at"],
        unique=False,
        sqlite_where=sa.text("status IN ('pending', 'sending')"),
    )
    op.create_index(
        "ix_send_attempts_quota_lookup",
        "send_attempts",
        ["dry_run", "created_at", "status", "dispatch_started", "reconciled_at"],
        unique=False,
    )

    # --- 3. outreach_events: add provider/delivery_outcome and rebuild with CHECK (dry_run = 0) ---
    op.add_column("outreach_events", sa.Column("provider", sa.String(length=50), nullable=True))
    op.add_column(
        "outreach_events",
        sa.Column("delivery_outcome", sa.String(length=32), nullable=False, server_default="accepted"),
    )
    op.execute(
        sa.text(
            "UPDATE outreach_events "
            "SET provider = COALESCE(("
            "      SELECT sa.provider FROM send_attempts sa WHERE sa.id = outreach_events.send_attempt_id"
            "    ), 'legacy_unconfigured'), "
            "    recipient_address = lower(trim(recipient_address))"
        )
    )

    with op.batch_alter_table("outreach_events") as batch_op:
        batch_op.alter_column("provider", existing_type=sa.String(length=50), nullable=False)
        batch_op.alter_column(
            "delivery_outcome",
            existing_type=sa.String(length=32),
            nullable=False,
            server_default=None,
        )
        batch_op.create_check_constraint("ck_outreach_events_live_only", "dry_run = 0")
        batch_op.create_check_constraint(
            "ck_outreach_events_event_type", "event_type IN ('initial', 'followup')"
        )
        batch_op.create_check_constraint(
            "ck_outreach_events_sequence_target",
            "(event_type = 'initial' AND followup_number IS NULL) OR "
            "(event_type = 'followup' AND followup_number IS NOT NULL AND followup_number IN (1, 2, 3))",
        )
        batch_op.create_check_constraint(
            "ck_outreach_events_delivery_outcome", "delivery_outcome = 'accepted'"
        )
        batch_op.create_unique_constraint("uq_outreach_events_send_attempt", ["send_attempt_id"])

    op.create_index(
        "uq_outreach_events_initial",
        "outreach_events",
        ["outreach_thread_id", "event_type"],
        unique=True,
        sqlite_where=sa.text("event_type = 'initial'"),
    )
    op.create_index(
        "uq_outreach_events_followup",
        "outreach_events",
        ["outreach_thread_id", "event_type", "followup_number"],
        unique=True,
        sqlite_where=sa.text("event_type = 'followup'"),
    )

    # --- 4. Seed default app_config sending controls ---
    op.execute(
        sa.text(
            "INSERT OR IGNORE INTO app_config (key, value, description, updated_at) "
            "VALUES ('sending_paused', 'false', 'Global outbound sending pause switch', CURRENT_TIMESTAMP)"
        )
    )
    op.execute(
        sa.text(
            "INSERT OR IGNORE INTO app_config (key, value, description, updated_at) "
            "VALUES ('daily_sending_limit', '20', 'Maximum outbound emails permitted per UTC day (1-20)', CURRENT_TIMESTAMP)"
        )
    )

    _assert_foreign_keys_clean(bind)

    # Re-enable FK enforcement ONLY on the successful path (never inside finally).
    with op.get_context().autocommit_block():
        op.execute("PRAGMA foreign_keys=ON")


def downgrade() -> None:
    """Revert Stage 5 schema changes safely, refusing if historical approval records would be lost."""
    bind = op.get_bind()

    dup_draft_ids = bind.execute(
        sa.text("SELECT draft_id FROM approvals GROUP BY draft_id HAVING COUNT(*) > 1")
    ).fetchall()
    if dup_draft_ids:
        raise RuntimeError(
            "Cannot downgrade Stage 5 schema: multiple approval records exist for the same draft_id."
        )

    non_active_count = bind.execute(
        sa.text("SELECT COUNT(*) FROM approvals WHERE status != 'active'")
    ).scalar() or 0
    if non_active_count > 0:
        raise RuntimeError(
            "Cannot downgrade Stage 5 schema: non-active historical approvals ('revoked'/'invalidated') "
            "cannot be represented safely without the status column."
        )

    mismatched_bound_approvals = bind.execute(
        sa.text(
            "SELECT a.id FROM approvals a "
            "LEFT JOIN outreach_threads t ON t.id = a.outreach_thread_id "
            "LEFT JOIN email_addresses e ON e.id = a.selected_email_address_id "
            "WHERE t.id IS NULL OR t.selected_email_address_id IS NULL OR e.id IS NULL "
            "OR a.selected_email_address_id != t.selected_email_address_id "
            "OR lower(trim(COALESCE(e.address, ''))) != lower(trim(COALESCE(a.recipient_address, '')))"
        )
    ).fetchall()
    if mismatched_bound_approvals:
        bad_ids = ", ".join(str(row[0]) for row in mismatched_bound_approvals)
        raise RuntimeError(
            "Cannot downgrade Stage 5 schema: approval selected_email_address_id binding "
            f"cannot be preserved losslessly for approval_id(s) [{bad_ids}]."
        )

    inflight_or_uncertain_attempts = bind.execute(
        sa.text(
            "SELECT id, status FROM send_attempts "
            "WHERE status IN ('pending', 'sending', 'unknown') "
            "OR lease_token IS NOT NULL "
            "OR lease_expires_at IS NOT NULL "
            "ORDER BY id"
        )
    ).fetchall()
    if inflight_or_uncertain_attempts:
        details = ", ".join(f"{row[0]}({row[1]})" for row in inflight_or_uncertain_attempts)
        raise RuntimeError(
            "Cannot downgrade Stage 5 schema: in-flight or uncertain send_attempts "
            f"[{details}] require Stage 5 lease and sequence-lock protections."
        )

    reconciled_or_predispatch_attempts = bind.execute(
        sa.text(
            "SELECT id FROM send_attempts "
            "WHERE reconciled_at IS NOT NULL "
            "OR reconciled_outcome IS NOT NULL "
            "OR reconciliation_notes IS NOT NULL "
            "OR (status = 'failed' AND dispatch_started = 0) "
            "OR (status = 'accepted' AND dispatch_started != 1) "
            "ORDER BY id"
        )
    ).fetchall()
    if reconciled_or_predispatch_attempts:
        bad_ids = ", ".join(str(row[0]) for row in reconciled_or_predispatch_attempts)
        raise RuntimeError(
            "Cannot downgrade Stage 5 schema: reconciled or pre-dispatch quota send_attempts "
            f"[{bad_ids}] cannot be represented losslessly without Stage 5 columns."
        )

    stage5_only_attempts = bind.execute(
        sa.text(
            "SELECT id FROM send_attempts "
            "WHERE client_idempotency_key IS NOT NULL "
            "OR error_type IS NOT NULL "
            "OR provider NOT IN ('legacy_unconfigured', 'dry_run') "
            "OR COALESCE(delivery_outcome, '') != status "
            "ORDER BY id"
        )
    ).fetchall()
    if stage5_only_attempts:
        bad_ids = ", ".join(str(row[0]) for row in stage5_only_attempts)
        raise RuntimeError(
            "Cannot downgrade Stage 5 schema: Stage 5 provider, idempotency, or structured "
            f"outcome metadata would be lost for send_attempt_id(s) [{bad_ids}]."
        )

    incompatible_events = bind.execute(
        sa.text(
            "SELECT id FROM outreach_events "
            "WHERE dry_run != 0 "
            "OR delivery_outcome != 'accepted' "
            "OR provider != 'legacy_unconfigured' "
            "ORDER BY id"
        )
    ).fetchall()
    if incompatible_events:
        bad_ids = ", ".join(str(row[0]) for row in incompatible_events)
        raise RuntimeError(
            "Cannot downgrade Stage 5 schema: Stage 5 outreach_events metadata "
            f"cannot be represented losslessly for outreach_event_id(s) [{bad_ids}]."
        )

    with op.get_context().autocommit_block():
        op.execute("PRAGMA foreign_keys=OFF")
    _ensure_sqlite_tx_started(bind)

    # --- 1. Revert outreach_events ---
    op.drop_index("uq_outreach_events_followup", table_name="outreach_events")
    op.drop_index("uq_outreach_events_initial", table_name="outreach_events")
    with op.batch_alter_table("outreach_events") as batch_op:
        batch_op.drop_constraint("uq_outreach_events_send_attempt", type_="unique")
        batch_op.drop_constraint("ck_outreach_events_delivery_outcome", type_="check")
        batch_op.drop_constraint("ck_outreach_events_sequence_target", type_="check")
        batch_op.drop_constraint("ck_outreach_events_event_type", type_="check")
        batch_op.drop_constraint("ck_outreach_events_live_only", type_="check")
        batch_op.drop_column("delivery_outcome")
        batch_op.drop_column("provider")

    # --- 2. Revert send_attempts ---
    op.drop_index("ix_send_attempts_quota_lookup", table_name="send_attempts")
    op.drop_index("ix_send_attempts_inflight_lease", table_name="send_attempts")
    op.drop_index("uq_send_attempts_dryrun_inflight_followup", table_name="send_attempts")
    op.drop_index("uq_send_attempts_dryrun_inflight_initial", table_name="send_attempts")
    op.drop_index("uq_send_attempts_live_followup", table_name="send_attempts")
    op.drop_index("uq_send_attempts_live_initial", table_name="send_attempts")
    op.drop_index("uq_send_attempts_thread_client_key", table_name="send_attempts")
    # Drop Stage 5 CHECK/UNIQUE constraints first so legacy 'sent' status is permitted
    # while the Stage 5 provider column is still present for safe reverse mapping.
    with op.batch_alter_table("send_attempts") as batch_op:
        batch_op.drop_constraint("uq_send_attempts_thread_draft_attempt", type_="unique")
        batch_op.drop_constraint("ck_send_attempts_reconciled_outcome", type_="check")
        batch_op.drop_constraint("ck_send_attempts_dispatch_started", type_="check")
        batch_op.drop_constraint("ck_send_attempts_dry_run", type_="check")
        batch_op.drop_constraint("ck_send_attempts_sequence_target", type_="check")
        batch_op.drop_constraint("ck_send_attempts_draft_type", type_="check")
        batch_op.drop_constraint("ck_send_attempts_delivery_outcome", type_="check")
        batch_op.drop_constraint("ck_send_attempts_status", type_="check")

    op.execute(
        sa.text(
            "UPDATE send_attempts "
            "SET status = 'sent' "
            "WHERE status = 'accepted' AND provider = 'legacy_unconfigured'"
        )
    )

    with op.batch_alter_table("send_attempts") as batch_op:
        batch_op.drop_column("lease_token")
        batch_op.drop_column("lease_expires_at")
        batch_op.drop_column("reconciliation_notes")
        batch_op.drop_column("reconciled_outcome")
        batch_op.drop_column("reconciled_at")
        batch_op.drop_column("error_type")
        batch_op.drop_column("dispatch_started")
        batch_op.drop_column("delivery_outcome")
        batch_op.drop_column("provider")
        batch_op.drop_column("request_fingerprint")
        batch_op.drop_column("followup_number")
        batch_op.drop_column("draft_type")
        batch_op.drop_column("client_idempotency_key")

    # --- 3. Revert approvals ---
    op.drop_index("ix_approvals_thread_status", table_name="approvals")
    op.drop_index("uq_approvals_active_followup", table_name="approvals")
    op.drop_index("uq_approvals_active_initial", table_name="approvals")
    op.drop_index("uq_approvals_active_draft", table_name="approvals")
    with op.batch_alter_table("approvals") as batch_op:
        batch_op.drop_constraint("ck_approvals_sequence_target", type_="check")
        batch_op.drop_constraint("ck_approvals_status", type_="check")
        batch_op.drop_constraint("ck_approvals_draft_type", type_="check")
        batch_op.drop_constraint("fk_approvals_selected_email_address_id", type_="foreignkey")
        batch_op.drop_column("invalidation_reason")
        batch_op.drop_column("invalidated_at")
        batch_op.drop_column("status")
        batch_op.drop_column("followup_number")
        batch_op.drop_column("draft_type")
        batch_op.drop_column("selected_email_address_id")
        batch_op.create_unique_constraint("uq_approvals_draft_id", ["draft_id"])

    _assert_foreign_keys_clean(bind)

    with op.get_context().autocommit_block():
        op.execute("PRAGMA foreign_keys=ON")
