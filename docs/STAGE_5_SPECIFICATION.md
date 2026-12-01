# Stage 5 Architecture Specification — Approval Integrity, Delivery Safety & Sending

**Status:** Finalized Specification (Pre-Implementation Review)  
**Baseline Verified:** `2130aa8` (`275 passed` via `.\.venv\Scripts\pytest -c backend/pyproject.toml backend/tests -v`)  
**Scope:** Stage 5 only (Approval integrity, persistent send-attempt lifecycle, dry-run/provider safety boundaries, quota accounting, lease recovery, REST API, and local web UI). Live Zoho Free SMTP, IMAP polling, follow-up scheduling, and Google Sheets sync remain out of scope for Stage 5.

---

## 1. Existing Codebase Baseline & Findings

1. **`Approval` ([approval.py](backend/app/models/approval.py)) & Initial Migration ([4a386b6fd0d9](backend/alembic/versions/4a386b6fd0d9_create_initial_21_tables.py))**:
   - Currently defines an unnamed table-level `UNIQUE(draft_id)`, `outreach_thread_id`, `approved_content_hash`, `recipient_address`, `subject_snapshot`, `body_snapshot`, `approved_at`, `notes`.
   - `Draft.approval` ([draft.py](backend/app/models/draft.py)) currently uses `uselist=False`, which must become one-to-many (`Draft.approvals` / `Approval.draft`) to preserve historical approvals.
   - Lacks `selected_email_address_id`, `draft_type`, `followup_number`, `status`, `invalidated_at`, `invalidation_reason`, and active-scoped sequence uniqueness.
2. **SQLite Alembic Foreign-Key Rebuild Hazard ([env.py](backend/alembic/env.py))**:
   - `env.py` sets `PRAGMA foreign_keys=ON;` on every connection, and `send_attempts.approval_id`, `outreach_events.approval_id`, and `outreach_events.send_attempt_id` define `ON DELETE CASCADE`, while `bounces.outreach_event_id` defines `ON DELETE SET NULL`.
   - Verified on SQLite `3.50.4` + SQLAlchemy `2.1.9` + Alembic `1.20.1`: running `PRAGMA foreign_keys=OFF` inside an active SQLite transaction after DML is a silent no-op, causing `op.batch_alter_table(...)` (`DROP TABLE`) to cascade-delete child `send_attempts` rows or null out `bounces.outreach_event_id`.
3. **`SendAttempt` ([send_attempt.py](backend/app/models/send_attempt.py)) & `OutreachEvent` ([outreach_event.py](backend/app/models/outreach_event.py))**:
   - `SendAttempt` has `idempotency_key` (`String(64)`, `unique=True`, `nullable=False`), `status`, `attempt_number`, `recipient_address`, `message_id`, `error_message`, `smtp_response`, `dry_run`, `created_at`, `started_at`, `completed_at`.
   - `OutreachEvent` uses `sent_at` (it has **no** `created_at` column).
   - [routes.py](backend/app/ui/routes.py) (`dashboard_view`) currently mixes timezone-aware `datetime.now(timezone.utc)` with SQLite `DateTime` and legacy `SendAttempt.status.in_(["sent", "sending"])` queries without `dry_run` isolation or `app_config` quota bounds.
4. **Drafting Boundaries ([draft_service.py](backend/app/services/draft_service.py))**:
   - `Draft.is_edited` is `Integer` (`0` / `1`, preserved as `Integer`).
   - `_validate_thread_for_drafting()` blocks `INELIGIBLE_THREAD_STATUSES = ("suppressed", "replied", "bounced", "closed", "sending")` and blocks `initial` drafts when `thread.status == "sent"`, but follow-ups run when `thread.status == "sent"`, requiring sequence-scoped lock checks against active/accepted/uncertain sends and live `OutreachEvent` rows.
   - Neither `edit_and_persist_draft()` nor `generate_and_persist_draft_with_status()` currently invalidates prior active approvals.
5. **Database, Config, Lifespan & Security Middleware**:
   - [database.py](backend/app/database.py) sets `PRAGMA foreign_keys=ON`, `PRAGMA journal_mode=WAL`, and append-only `audit_log` triggers, but does not yet set `PRAGMA busy_timeout=5000`.
   - [config.py](backend/app/config.py) defaults `dry_run: bool = True` and `daily_sending_limit: int = 20`, and needs `allow_live_sending: bool = False`, `email_provider: str = "dry_run"`, `delivery_timeout_seconds: float = 30.0`, and `send_attempt_lease_seconds: float | None = None`.
   - [main.py](backend/app/main.py) implements session-safe `run_startup_stale_generation_recovery()`; [security.py](backend/app/middleware/security.py) enforces `Host`, `Origin`/`Referer`/`Sec-Fetch-Site` CSRF defense, and `script-src 'self'` CSP; [outreach.js](backend/app/static/js/outreach.js) provides progressive enhancement.

---

## 2. Final Architecture Decisions (Non-Negotiable)

1. **Thread Status & Per-Sequence Progress**: An `OutreachThread` remains `status = 'sent'` after its initial live send is accepted. Follow-up progress (#1, #2, #3) is displayed using per-sequence statuses (`Draft`, `Approved`, `Sending`, `Sent`, `Failed`, `Unknown`) without altering `OutreachThread.status` for follow-ups.
2. **Daily Sending Limit**: Default maximum is `20` per UTC calendar day, configurable only within `1..20` (hard ceiling `20`).
3. **Approval History**: Preserve all historical approval records (`active`, `revoked`, `invalidated`); never overwrite or delete prior rows on edit, regeneration, revocation, or re-approval. Enforce uniqueness only for `status = 'active'`.
4. **Dry-Run Isolation**: Dry-run attempts (`dry_run = 1`) must never mutate live `OutreachThread.status` or create live `OutreachEvent` rows (including during reconciliation).
5. **Live Sending Disabled by Default**: `DRY_RUN=true` and `ALLOW_LIVE_SENDING=false` are the defaults.
6. **Zoho Free Unsupported for Automated Outreach**: Do not implement or enable live Zoho Free SMTP sending in Stage 5. Never assume SMTP connectivity implies the provider permits automated outreach.
7. **Zero Automatic Provider Fallback**: The provider factory resolves exactly one configured/requested provider or fails explicitly; it never silently falls back to dry-run or an alternate provider.
8. **Unknown Outcomes Require Operator Reconciliation**: Never automatically retry an `unknown` send attempt. Require explicit operator reconciliation (`accepted` or `failed`), clearly communicating duplicate-send risk in API responses and UI warnings.
9. **Provider Acceptance Semantics**: An `accepted` provider/SMTP outcome means the provider accepted the message for relay; it does **not** prove inbox delivery.
10. **Dispatch-Aware Quota Accounting**: Track whether external provider dispatch began via `dispatch_started` (`0` vs `1`). Pre-dispatch failures (`dispatch_started = 0`) release the reserved quota slot; once dispatch begins (`dispatch_started = 1`), the attempt consumes quota even if rejected (`failed`) or indeterminate (`unknown`). Reconciling an `unknown` attempt to `failed` sets `reconciled_at` and releases its slot. Keep `dry_run = 0` (live) and `dry_run = 1` (dry-run) quota pools strictly separate.
11. **Authoritative Concurrency Coordination**: Enforce cross-thread and cross-process safety via SQLite `BEGIN IMMEDIATE`, `PRAGMA busy_timeout=5000`, sequence/key partial unique indexes, and `lease_token` compare-and-set (CAS) updates, with bounded lock-contention handling.

---

## 3. Model, Relationship & Schema Changes

All Stage 5 timestamps (`created_at`, `started_at`, `completed_at`, `approved_at`, `invalidated_at`, `reconciled_at`, `lease_expires_at`, `sent_at`) use **UTC-naive `datetime`** (`app.database.utc_now_naive()` / `datetime.now(timezone.utc).replace(tzinfo=None)`) consistently for SQLite `DateTime` storage and comparisons.

- **Cross-Table Timestamp Comparison Note (Legacy Stage 1–4 Tables)**: Earlier Stage 1–4 tables (`outreach_threads`, `drafts`, `bounces`, `app_config`, `audit_log`, etc.) retain `datetime.now(timezone.utc)` Python column defaults alongside SQLite `CURRENT_TIMESTAMP` trigger/migration values (stored as `YYYY-MM-DD HH:MM:SS` UTC-naive text). When reading `DateTime` columns back from SQLite, SQLAlchemy returns naive `datetime` objects (`tzinfo=None`). Comparing an aware `datetime` against a retrieved naive `datetime` in Python raises `TypeError`, and binding an aware `datetime` (with `+00:00` suffix) in raw SQL/SQLite lexical predicates can misorder boundary values around midnight. Therefore, Stage 5 queries and cross-table comparisons (such as daily quota windows and lease/staleness checks) MUST normalize all Python bounds and compared values to UTC-naive `datetime` (`utc_now_naive()`) rather than altering legacy Stage 1–4 column defaults in unrelated migrations.

### 3.1 `Draft` & `Approval` (`drafts`, `approvals`)

- **ORM Relationship (One-to-Many)**:
  - `Draft.approvals`: `relationship("Approval", back_populates="draft", cascade="all, delete-orphan")` (replaces `uselist=False` `Draft.approval`).
  - `Approval.draft`: `relationship("Draft", back_populates="approvals")`.
- **Schema Changes on `approvals`**:
  - Drop permanent table-level `UNIQUE(draft_id)`.
  - Add columns:
    - `selected_email_address_id`: `Integer`, `ForeignKey("email_addresses.id", ondelete="RESTRICT")`, `nullable=False` (after backfill).
    - `draft_type`: `String(50)`, `nullable=False` (`'initial' | 'followup'`).
    - `followup_number`: `Integer`, `nullable=True` (`1`, `2`, `3`, or `NULL`).
    - `status`: `String(32)`, `nullable=False`, default `'active'` (`'active' | 'revoked' | 'invalidated'`).
    - `invalidated_at`: `DateTime`, `nullable=True` (UTC-naive).
    - `invalidation_reason`: `String(255)`, `nullable=True`.
  - Keep `recipient_address` stored normalized (`address.strip().lower()`).
- **Indexes & Partial Unique Constraints on `approvals`**:
  - `uq_approvals_active_draft`: `UNIQUE (draft_id) WHERE status = 'active'`.
  - `uq_approvals_active_initial`: `UNIQUE (outreach_thread_id, draft_type) WHERE draft_type = 'initial' AND status = 'active'`.
  - `uq_approvals_active_followup`: `UNIQUE (outreach_thread_id, draft_type, followup_number) WHERE draft_type = 'followup' AND status = 'active'`.
  - `ix_approvals_thread_status`: non-unique index `(outreach_thread_id, status)`.

### 3.2 `SendAttempt` (`send_attempts`)

- **Canonical Status & Outcome Contract**:
  - `status`: strictly one of `'pending'`, `'sending'`, `'accepted'`, `'failed'`, `'unknown'`.
  - `delivery_outcome`: `String(32)`, `nullable=True` — **MUST remain `NULL`** while `status IN ('pending', 'sending')`, and strictly one of `'accepted'`, `'failed'`, `'unknown'` once terminal.
  - `dry_run`: `Integer`, `nullable=False`, default `0` (`0` = live, `1` = dry-run simulation).
- **Idempotency Key Contract (`idempotency_key` `String(64)`)**:
  - `idempotency_key` (`String(64)`, `unique=True`, `nullable=False`) **always** stores a pure 64-character lowercase hexadecimal SHA-256 digest (never prepend prefixes such as `manual:` or `auto:`):
    - Client-provided key: `sha256(f"client:{thread_id}:{client_idempotency_key}".encode("utf-8")).hexdigest()` (64 chars; thread-scoping prevents cross-thread collisions on the global unique index).
    - Auto-generated key: `sha256(f"auto:{thread_id}:{draft_id}:{approval_id}:{attempt_number}:{uuid4()}".encode("utf-8")).hexdigest()` (64 chars).
  - Optional `client_idempotency_key`: `String(128)`, `nullable=True` (stores normalized client-supplied `Idempotency-Key` for thread-scoped lookup).
- **Additional Columns on `send_attempts`**:
  - `draft_type`: `String(50)`, `nullable=False` (`'initial' | 'followup'`).
  - `followup_number`: `Integer`, `nullable=True`.
  - `request_fingerprint`: `String(64)`, `nullable=False`.
  - `provider`: `String(50)`, `nullable=False` (`'dry_run'` or configured provider name).
  - `delivery_outcome`: `String(32)`, `nullable=True`.
  - `dispatch_started`: `Integer`, `nullable=False`, default `0` (`0` before provider dispatch; `1` committed immediately before calling `provider.send()`).
  - `error_type`: `String(100)`, `nullable=True`.
  - `reconciled_at`: `DateTime`, `nullable=True` (UTC-naive).
  - `reconciled_outcome`: `String(32)`, `nullable=True` (`'accepted' | 'failed'`).
  - `reconciliation_notes`: `Text`, `nullable=True`.
  - `lease_expires_at`: `DateTime`, `nullable=True` (UTC-naive).
  - `lease_token`: `String(36)`, `nullable=True`.
- **Indexes & Constraints on `send_attempts`**:
  - Keep `ix_send_attempts_idempotency_key` (`UNIQUE` on `idempotency_key`).
  - `uq_send_attempts_thread_client_key`: `UNIQUE (outreach_thread_id, client_idempotency_key) WHERE client_idempotency_key IS NOT NULL`.
  - `uq_send_attempts_thread_draft_attempt`: `UNIQUE (outreach_thread_id, draft_id, attempt_number)`.
  - Live safety partial unique indexes (`dry_run = 0`):
    - `uq_send_attempts_live_initial`: `UNIQUE (outreach_thread_id, draft_type) WHERE dry_run = 0 AND draft_type = 'initial' AND status IN ('pending', 'sending', 'accepted', 'unknown')`.
    - `uq_send_attempts_live_followup`: `UNIQUE (outreach_thread_id, draft_type, followup_number) WHERE dry_run = 0 AND draft_type = 'followup' AND status IN ('pending', 'sending', 'accepted', 'unknown')`.
  - Dry-run in-flight single-flight partial unique indexes (`dry_run = 1`):
    - `uq_send_attempts_dryrun_inflight_initial`: `UNIQUE (outreach_thread_id, draft_type) WHERE dry_run = 1 AND draft_type = 'initial' AND status IN ('pending', 'sending', 'unknown')`.
    - `uq_send_attempts_dryrun_inflight_followup`: `UNIQUE (outreach_thread_id, draft_type, followup_number) WHERE dry_run = 1 AND draft_type = 'followup' AND status IN ('pending', 'sending', 'unknown')`.
  - `ix_send_attempts_inflight_lease`: `(lease_expires_at) WHERE status IN ('pending', 'sending')`.
  - `ix_send_attempts_quota_lookup`: `(dry_run, created_at, status, dispatch_started, reconciled_at)`.

### 3.3 `OutreachEvent` (`outreach_events`) — Live Accepted Outreach Only

- **Existing Timestamp Column**: Uses `sent_at` (no `created_at` column).
- **Add Columns**:
  - `provider`: `String(50)`, `nullable=False`.
  - `delivery_outcome`: `String(32)`, `nullable=False`, `server_default='accepted'` (documents provider acceptance, not guaranteed inbox delivery).
- **Constraints & Indexes**:
  - `CHECK (dry_run = 0)` (`ck_outreach_events_live_only`) enforced at SQLite table level so dry-run events can never exist in `outreach_events`.
  - `uq_outreach_events_send_attempt`: `UNIQUE (send_attempt_id)`.
  - `uq_outreach_events_initial`: `UNIQUE (outreach_thread_id, event_type) WHERE event_type = 'initial'`.
  - `uq_outreach_events_followup`: `UNIQUE (outreach_thread_id, event_type, followup_number) WHERE event_type = 'followup'`.

---

## 4. Safe Alembic Migration & Rollback Strategy

New Alembic revision revising `c41d9e7a2b18`:

### 4.1 `upgrade()` Sequence

1. **Pre-Migration Data-Loss Guards (Before Disabling FKs or Altering Tables)**:
   - Verify `SELECT COUNT(*) FROM outreach_events WHERE dry_run != 0` equals `0`; if nonzero, raise `RuntimeError` rather than silently deleting or corrupting existing rows.
   - Verify every existing `approvals` row resolves a valid `outreach_threads.selected_email_address_id` and `drafts.draft_type` (fail with `RuntimeError` if unbackfillable).
   - **Fail-Closed Approval Recipient Backfill Guard**: Pre-Stage-5 `approvals` rows stored `recipient_address` without `selected_email_address_id`, while `outreach_threads.selected_email_address_id` points to the thread's currently selected `email_addresses` row. If any existing approval's normalized `recipient_address` does not match the normalized `address` of `outreach_threads.selected_email_address_id` (`lower(trim(e.address)) != lower(trim(a.recipient_address))`), the migration **must refuse to proceed** with `RuntimeError`:
     - **Why**: Binding an existing approval to a different email address ID than the recipient the human approved would violate approval integrity and mask recipient divergence.
     - **No silent rebinding**: The migration must **never** guess or silently rebind an approval to a different `email_addresses` row (even if another matching address exists on the contact).
     - **Actionable error & operator remediation**: The `RuntimeError` message includes all affected `approval_id`s (alongside `thread_id`, `selected_email_address_id`, recorded recipient, and thread-selected address); operators must explicitly reconcile the approved recipient and thread selection before retrying `upgrade()`.
     - **Database preservation**: Because this check runs before disabling foreign keys or altering any table, the original database (`alembic_version`, schema, rows, and foreign-key integrity) remains completely intact after refusal.
2. **Disable Foreign Keys Outside Transaction**:
   - Execute `with op.get_context().autocommit_block(): op.execute("PRAGMA foreign_keys=OFF")` **before** any batch rebuild transaction begins.
   - Keep `PRAGMA foreign_keys=OFF` active across **both** the `approvals` and `outreach_events` rebuilds so `send_attempts` (`ON DELETE CASCADE`), `outreach_events` (`ON DELETE CASCADE`), and `bounces.outreach_event_id` (`ON DELETE SET NULL`) remain intact.
3. **Rebuild & Backfill `approvals`**:
   - Use `op.batch_alter_table("approvals", naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"})` to drop unnamed `uq_approvals_draft_id` and add `selected_email_address_id` (initially nullable), `draft_type` (initially nullable), `followup_number`, `status` (`server_default="active"`), `invalidated_at`, `invalidation_reason`.
   - Backfill `selected_email_address_id` from `outreach_threads`, `draft_type` and `followup_number` from `drafts`, and mark duplicate active rows per `(outreach_thread_id, draft_type, COALESCE(followup_number, 0))` (retaining latest `approved_at DESC, id DESC`) as `status = 'invalidated'`, `invalidated_at = CURRENT_TIMESTAMP`, `invalidation_reason = 'migration_backfill_superseded'`.
   - Run second `batch_alter_table("approvals")` enforcing `NOT NULL` on `selected_email_address_id`, `draft_type`, `status`, and adding `FK(selected_email_address_id -> email_addresses.id ON DELETE RESTRICT)`.
   - Create `uq_approvals_active_draft`, `uq_approvals_active_initial`, `uq_approvals_active_followup`, `ix_approvals_thread_status`.
4. **Extend `send_attempts` & Rebuild `outreach_events`**:
   - Add new columns on `send_attempts` (backfilling `draft_type`, `followup_number`, `request_fingerprint`, `provider`, `delivery_outcome`, `dispatch_started` safely for any pre-existing rows) and create Stage 5 partial unique & quota indexes.
   - Add `provider` and `delivery_outcome` (`server_default='accepted'`) to `outreach_events` and use `op.batch_alter_table("outreach_events")` (while `PRAGMA foreign_keys=OFF` is still active!) to add `CHECK (dry_run = 0)` (`ck_outreach_events_live_only`), then create `uq_outreach_events_send_attempt`, `uq_outreach_events_initial`, `uq_outreach_events_followup`.
5. **Seed `app_config` Defaults**:
   - `INSERT OR IGNORE` `sending_paused = 'false'` and `daily_sending_limit = '20'`.
6. **Integrity Verification & Happy-Path FK Re-Enable**:
   - Execute `PRAGMA foreign_key_check` and assert result is empty (`[]`); raise `RuntimeError` if any violation exists.
   - **Only on the successful path** (never inside a `finally:` block, because `autocommit_block()` commits an active transaction on entry), execute `with op.get_context().autocommit_block(): op.execute("PRAGMA foreign_keys=ON")`. On any exception before this point, the uncommitted transaction rolls back cleanly and `env.py`'s `NullPool` closes the connection.

### 4.2 `downgrade()` Sequence

1. **Pre-Downgrade Lossless Guards (Before Mutating Anything)**:
   - Refuse with `RuntimeError` if `SELECT draft_id FROM approvals GROUP BY draft_id HAVING COUNT(*) > 1` returns any rows (would violate `UNIQUE(draft_id)` or lose records).
   - Refuse with `RuntimeError` if `SELECT COUNT(*) FROM approvals WHERE status != 'active'` > `0` (dropping `status` would misrepresent historical `'revoked'` or `'invalidated'` approvals as active).
   - Refuse with `RuntimeError` if any active approval's `selected_email_address_id` or normalized `recipient_address` cannot be reconstructed from `outreach_threads.selected_email_address_id` (`approvals.selected_email_address_id` column is dropped on downgrade to `c41d9e7a2b18`).
   - Refuse with `RuntimeError` if any `send_attempts` rows contain Stage 5-only or lossy state relative to `c41d9e7a2b18`:
     - In-flight or uncertain states (`status IN ('pending', 'sending', 'unknown')`) or active leases (`lease_token IS NOT NULL` / `lease_expires_at IS NOT NULL`), since downgrade drops lease columns and Stage 5 sequence locks.
     - Reconciliation audit metadata (`reconciled_at`, `reconciled_outcome`, or `reconciliation_notes` non-null) or pre-dispatch/inconsistent quota states (`(status = 'failed' AND dispatch_started = 0)` or `(status = 'accepted' AND dispatch_started != 1)`), since dropping `dispatch_started` and reconciliation columns loses quota accounting and manual audit history.
     - Stage 5 retry/provider/outcome metadata (`client_idempotency_key IS NOT NULL`, `error_type IS NOT NULL`, `provider NOT IN ('legacy_unconfigured', 'dry_run')`, or `COALESCE(delivery_outcome, '') != status`).
   - Refuse with `RuntimeError` if any `outreach_events` rows contain Stage 5-only or non-representable delivery/provider state (`dry_run != 0`, `delivery_outcome != 'accepted'`, or `provider != 'legacy_unconfigured'`).
2. **FK-Safe Teardown & Safe Status Restoration**:
   - Disable FKs via `autocommit_block()` (`PRAGMA foreign_keys=OFF`), drop Stage 5 indexes/constraints/columns on `outreach_events` and `send_attempts`, rebuild `approvals` restoring `UNIQUE(draft_id)` and dropping Stage 5 columns.
   - Before dropping `send_attempts` Stage 5 columns (and immediately after dropping Stage 5 `CHECK` constraints so `'sent'` is valid), execute `UPDATE send_attempts SET status = 'sent' WHERE status = 'accepted' AND provider = 'legacy_unconfigured'` to restore historical pre-Stage-5 live attempts.
   - **Dry-Run Rollback Limitation**: Historical pre-Stage-5 `dry_run = 1` attempts that held `status = 'sent'` are backfilled during `upgrade()` with `provider = 'dry_run'` and `status = 'accepted'`, making them schema-indistinguishable from Stage 5-created dry-run attempts (`provider = 'dry_run'`, `status = 'accepted'`, `delivery_outcome = 'accepted'`, `dispatch_started = 1`, matching `request_fingerprint` structure). To preserve Stage 5 dry-run `accepted` records without mislabeling them as `'sent'` (and without inventing non-canonical provider identifiers or extra columns), `downgrade()` intentionally restricts `'accepted' -> 'sent'` restoration to `provider = 'legacy_unconfigured'` and leaves `provider = 'dry_run'` rows at `'accepted'`.
   - Run `PRAGMA foreign_key_check` asserting `[]`, then re-enable `PRAGMA foreign_keys=ON` via `autocommit_block()` on the happy path only.

---

## 5. Approval Integrity, Pre-Send Validation & Sequence Locking

### 5.1 Canonical 6-Part Approval Content Hash

$$\text{approved\_content\_hash} = \text{SHA256}\Big(\text{str(selected\_email\_address\_id)} + \text{"\textbackslash n"} + \text{address.strip().lower()} + \text{"\textbackslash n"} + \text{subject.strip()} + \text{"\textbackslash n"} + \text{normalize\_newlines(body).strip()} + \text{"\textbackslash n"} + \text{str(draft.id)} + \text{"\textbackslash n"} + \text{str(draft.version)}\Big)$$

Where `normalize_newlines(body)` replaces `\r\n` and `\r` with `\n`.

### 5.2 Pre-Approval & Pre-Send Integrity Rules

- **Pre-Approval Validation**:
  - Draft must be the latest version in its `(outreach_thread_id, draft_type, followup_number)` sequence (`409 Conflict` if superseded).
  - Recipient & thread must pass immediate pre-approval eligibility (Section 5.3) and have no existing live `OutreachEvent` or live `SendAttempt` in `('pending', 'sending', 'accepted', 'unknown')` for that sequence.
  - Approving while an older version in the sequence holds `status = 'active'` atomically marks the prior approval `'invalidated'` (`invalidation_reason = 'superseded_by_new_approval'`) in the same `BEGIN IMMEDIATE` transaction before inserting the new `'active'` row.
- **Pre-Send Integrity Verification (All 5 Required Before Dispatch)**:
  1. `approval.status == 'active'`, `approval.draft_id == draft.id`, and `approval.outreach_thread_id == thread.id`.
  2. `approval.selected_email_address_id == thread.selected_email_address_id` and `approval.recipient_address == email_obj.address.strip().lower()`.
  3. Exact snapshot equality: `approval.subject_snapshot == draft.subject` and `approval.body_snapshot == draft.body`.
  4. Recomputed 6-part SHA-256 hash matches `approval.approved_content_hash`.
  5. `draft.id` is still the latest version in `(thread.id, draft.draft_type, draft.followup_number)` (version has not changed since approval).
  - Failure records `send_blocked` in `audit_log` and aborts with `ApprovalIntegrityError` (HTTP `409` / `422`).

### 5.3 Immediate Pre-Send Email & 10-Point Safety Validation

Executed inside Phase 1A (`BEGIN IMMEDIATE`) immediately before reserving a `pending` `SendAttempt`:
1. Active exact-version `Approval` exists and passes all 5 integrity checks (Section 5.2).
2. Global pause is disabled (`app_config['sending_paused'] == 'false'`).
3. Daily quota for active `dry_run` mode (`0` or `1`) is strictly below `daily_sending_limit` (`1..20`, default `20`).
4. Contact is not suppressed (`contacts.suppressed == 0`) and neither opportunity company nor contact company is suppressed (`companies.suppressed == 0`).
5. Selected email address is not suppressed (`email_addresses.suppressed == 0`) and has **zero** hard `Bounce` rows (`lower(Bounce.bounce_type) == 'hard'`) for `selected_email_address_id`.
6. Reoon verification is usable via `is_address_usable()`: latest verification status (ordered by `verified_at DESC, id DESC`) is one of `safe`, `catch-all` (`catch_all`), or `role_account`, and verification cache has not expired (`expires_at > _utc_now_naive()`). Technical API failures and timeouts are never treated as valid verification results.
7. Thread is eligible (`thread.status in ('approved', 'draft')` for initial with active approval, `'sent'` for follow-up; `'sending'`, `'suppressed'`, `'replied'`, `'bounced'`, and `'closed'` blocked).
8. No live `OutreachEvent` already exists for `(outreach_thread_id, draft_type, followup_number)`.
9. No conflicting live `SendAttempt` (`pending`, `sending`, `accepted`, `unknown`) or dry-run in-flight `SendAttempt` (`pending`, `sending`, `unknown`) exists for the sequence in the active mode.
10. `OutreachThread.selected_email_address_id` matches `EmailAddress.id` owned by `thread.contact_id`.

### 5.4 Sequence-Level Editing, Regeneration & Revocation Locks

- Extend `_validate_thread_for_drafting(db, thread, draft_type, followup_number=...)` (used both pre-LLM and inside Phase 2 `BEGIN IMMEDIATE` in `generate_and_persist_draft_with_status()` and `edit_and_persist_draft()`) so a `(thread_id, draft_type, followup_number)` sequence **cannot** be edited, regenerated, or revoked if it has:
  - An active or uncertain live `SendAttempt` (`dry_run = 0`, `status IN ('pending', 'sending', 'unknown')`).
  - An accepted live `SendAttempt` (`dry_run = 0`, `status = 'accepted'`).
  - An existing live `OutreachEvent` (`dry_run = 0`) for that sequence.
  - An in-flight or uncertain dry-run `SendAttempt` (`dry_run = 1`, `status IN ('pending', 'sending', 'unknown')`).
- Sequence-scoping ensures that an active or sent Follow-up #1 does **not** block editing or generating Follow-up #2 or Follow-up #3.
- When allowed, creating draft `vN+1` atomically marks any `'active'` `Approval` in that sequence as `status = 'invalidated'`, `invalidated_at = now`, `invalidation_reason = 'superseded_by_edit' | 'superseded_by_regeneration'`, transitions `'approved'` initial threads back to `'draft'`, and writes `approval_invalidated` to `audit_log`.
- Manual revocation (`revoke_draft_approval()`) marks `'active'` approval `'revoked'`, resets `'approved'` initial thread to `'draft'`, and logs `approval_revoked`. Re-approving the same un-superseded draft creates a new `'active'` `Approval` row while preserving the `'revoked'` row.

---

## 6. Dry-Run vs. Live-Send Lifecycle & Provider Boundaries

| Aspect | Dry-Run (`DRY_RUN=true`, `dry_run=1`) | Live Mode (`DRY_RUN=false` + `ALLOW_LIVE_SENDING=true`, `dry_run=0`) |
|---|---|---|
| Provider resolved | Always `DryRunEmailProvider` (zero sockets) | Configured authorized `EmailDeliveryProvider` only |
| `OutreachThread.status` | Never mutated (stays `'approved'` or `'sent'`) | Initial: `'approved' -> 'sending' -> 'sent'` (or back to `'approved'` on `failed`); Follow-up stays `'sent'` |
| `OutreachEvent` row | Never created (`CHECK (dry_run = 0)`), even on reconciliation | Created only on `accepted` (or `unknown -> accepted` reconciliation), `delivery_outcome = 'accepted'` |
| `SendAttempt` row | `dry_run = 1`, `provider = 'dry_run'`, `message_id = '<dry-run-...>'` | `dry_run = 0`, `provider = <provider_name>` |
| Subsequent live send | Allowed freely (`dry_run = 1` never blocks `uq_send_attempts_live_*`) | Blocked once live attempt is `pending`/`sending`/`accepted`/`unknown` |
| Daily quota pool | Counted only in `WHERE dry_run = 1` | Counted only in `WHERE dry_run = 0` (`1..20` per UTC day) |

### 6.1 Provider Interface & Factory Policy

- **`backend/app/providers/email_interface.py`**:
  - `EmailMessage` (frozen dataclass): `recipient_address`, `sender_address`, `subject`, `body`, `message_id`, `in_reply_to: str | None = None`, `references: str | None = None`. Strictly single recipient (`@`, no commas/semicolons), rejects `\r`, `\n`, `\x00` in all headers.
  - `DeliveryResult` (frozen dataclass): `outcome: Literal["accepted", "failed", "unknown"]`, `provider: str`, `message_id: str | None`, `provider_response: str | None`, `error_type: str | None = None`, `error_message: str | None = None`, `is_simulation: bool = False`.
  - `@runtime_checkable EmailDeliveryProvider(Protocol)`: `provider_name: str`, `is_dry_run: bool`, `supports_live_outreach: bool`, `validate_configuration() -> None` (called before `dispatch_started = 1`), `send(message: EmailMessage) -> DeliveryResult`.
  - Exceptions: `EmailDeliveryError`, `PermanentDeliveryError` (`failed`), `IndeterminateDeliveryError` (`unknown`), `LiveSendingDisabledError`, `ProviderAuthorizationError`.
- **`backend/app/integrations/dry_run_email.py`**:
  - `DryRunEmailProvider` implements `EmailDeliveryProvider` (`is_dry_run = True`, returns simulated `accepted` with `<dry-run-{sha256[:12]}@local>` without network I/O).
- **`backend/app/providers/email_factory.py`**:
  - Settings defaults: `dry_run = True`, `allow_live_sending = False`, `email_provider = "dry_run"`, `delivery_timeout_seconds = 30.0`, `send_attempt_lease_seconds = None` (`> delivery_timeout_seconds`, default `delivery_timeout_seconds + 30.0`).
  - `DRY_RUN=true`: returns `DryRunEmailProvider` only; live provider override raises `LiveSendingDisabledError`.
  - `DRY_RUN=false` and `ALLOW_LIVE_SENDING=false`: raises `LiveSendingDisabledError` (no fallback).
  - `email_provider` in `("zoho_free", "zoho_smtp", ...)` or unsupported live provider: raises `ProviderAuthorizationError` explicitly explaining Zoho Free is unsupported for automated outreach and no live provider is shipped in Stage 5. Automated tests exercise live delivery via injected mock `EmailDeliveryProvider` doubles.
  - Zero automatic fallback to any other provider.

---

## 7. Idempotency, Quota Accounting, Concurrency & Lock Contention

### 7.1 Client-Key Idempotency & Sequence Locks

- Request fingerprint: SHA-256 of `(thread_id, draft_id, approval_id, draft_type, followup_number, dry_run, retry_of_attempt_id)`.
- Same `(thread_id, client_idempotency_key)` + different fingerprint -> `409 Conflict` (`SendIdempotencyConflictError`).
- Same key + same fingerprint:
  - Terminal `'accepted'` or `'failed'` -> replays existing `SendAttempt` (`HTTP 200`, `X-Idempotent-Replay: true`), zero duplicate dispatch.
  - `'pending'`, `'sending'`, or `'unknown'` -> `409 Conflict`.
- `retry_of_attempt_id` (if supplied): must belong to the same `(thread_id, draft_id)`, have `status == 'failed'`, and match active `dry_run` mode.
- Database partial unique indexes (`uq_send_attempts_live_*`, `uq_send_attempts_dryrun_inflight_*`, `uq_outreach_events_*`) enforce unbypassable exclusivity even without client keys.

### 7.2 Dispatch-Aware Daily Quota (`1..20` UTC Day)

- `app_config['daily_sending_limit']` (seeded `'20'`) and `Settings.daily_sending_limit` (default `20`) are strictly validated as integers `1 <= limit <= 20`.
- **Phase 1A (`pending`, `dispatch_started = 0`)**: Inside `BEGIN IMMEDIATE`, verify checks + quota and insert `SendAttempt(status='pending', dispatch_started=0, delivery_outcome=None, started_at=None, lease_token=uuid4, lease_expires_at=now + lease_delta)`. If `provider.validate_configuration()` or `EmailMessage` validation fails pre-dispatch, update `status = 'failed'`, `delivery_outcome = 'failed'`, `dispatch_started = 0` -> quota slot is released.
- **Phase 1B (`sending`, `dispatch_started = 1`)**: Commit `status = 'sending'`, `dispatch_started = 1`, `started_at = now` immediately before calling `provider.send()` outside locks. Once committed, the attempt consumes a quota slot regardless of `accepted`, `failed`, or `unknown` outcome.
- **Exact Daily Quota Predicate (Evaluated Separately for `dry_run = 0` and `dry_run = 1`)**:
  ```sql
  WHERE dry_run = :active_dry_run
    AND created_at >= :utc_day_start
    AND created_at < :utc_next_day_start
    AND (
      status IN ('pending', 'sending', 'accepted', 'unknown')
      OR (status = 'failed' AND dispatch_started = 1 AND reconciled_at IS NULL)
    )
  ```
  - Reconciling `unknown -> failed` sets `reconciled_at = now`, releasing the quota slot. Reconciling `unknown -> accepted` leaves it consuming quota.

### 7.3 SQLite Lock Contention & Bounded Failure Handling

- Configure `PRAGMA busy_timeout=5000;` on every SQLite connection in [database.py](backend/app/database.py).
- Because `BEGIN IMMEDIATE` and `busy_timeout=5000` can still raise `sqlite3.OperationalError` (`database is locked` / `database table is locked`) under extreme multi-connection contention:
  - Phase 1A / Phase 1B transactions must catch lock-timeout `OperationalError` with bounded handling (short bounded jittered retry on pre-reservation reads/Phase 1A if desired, or immediate clean rollback -> raising a clear retryable `DatabaseLockContentionError` mapped to HTTP `503 Service Unavailable` / UI retryable notice).
  - **Strict Invariant**: Provider `send()` must **never** be called if Phase 1A or Phase 1B fails due to lock contention or reservation failure.
  - Lock contention in Phase 2 (post-dispatch) must not lose the provider result silently: retry boundedly inside SQLite or surface actionable recovery state while preserving the persisted `sending` row for lease/operator reconciliation.

---

## 8. Lease Recovery, State Transitions & Reconciliation

- **Startup & Claim-Time Lease Recovery**:
  - [main.py](backend/app/main.py) `lifespan()` calls `run_startup_stale_send_recovery()` using the exact session/override cleanup rules of `run_startup_stale_generation_recovery()` and `has_send_attempt_lease_schema(db)` (`sa_inspect(db.connection())`).
  - Expired `pending` (`dispatch_started = 0`) recovers atomically via CAS to `failed` (`delivery_outcome = 'failed'`, slot released, retry allowed).
  - Expired `sending` (or defensive `dispatch_started = 1`) recovers atomically via CAS to `unknown` (`delivery_outcome = 'unknown'`, `error_type = 'LeaseExpiredMidFlight'`, slot retained, sends blocked with HTTP `409 Conflict` + `reconciliation_required=true`).
- **Phase 2 Lease-Token CAS Fencing**:
  - Phase 2 executes `UPDATE send_attempts ... WHERE id = :id AND status = 'sending' AND lease_token = :token`. If `rowcount != 1`, a stalled worker aborts cleanly without mutating `OutreachThread`, without creating `OutreachEvent`, and records `send_attempt_fenced_stale_worker` in `audit_log`.
- **Dry-Run Reconciliation Safety**:
  - Reconciling a `dry_run = 1` `unknown` attempt updates `SendAttempt` (`status = 'accepted' | 'failed'`, `delivery_outcome`, `reconciled_at`, `reconciled_outcome`, `reconciliation_notes`), **never** inserts `OutreachEvent`, and **never** alters `OutreachThread.status`.

---

## 9. REST API, Web UI & Security Requirements

- **REST API** (`backend/app/api/v1/sending.py`, `backend/app/schemas/sending.py`):
  - `POST /api/v1/drafts/{draft_id}/approve` and `POST /api/v1/drafts/{draft_id}/revoke`
  - `POST /api/v1/drafts/{draft_id}/send` (accepts `Idempotency-Key` header/body and optional `retry_of_attempt_id`; returns `201`/`200` on `accepted`/replay, `502` on definitive `failed`, `503` on bounded pre-dispatch SQLite lock contention, `409` on duplicate-in-flight / `unknown` with duplicate-send warning / fingerprint conflict / unapproved / tamper, `400`/`422` on eligibility/pause/quota/validation errors). Exposes `dry_run`, `status`, `delivery_outcome`, `simulated`, `delivery_status_note` (`"Accepted by provider; inbox delivery not guaranteed"`).
  - `GET /api/v1/send-attempts`, `GET /api/v1/send-attempts/{attempt_id}`, `POST /api/v1/send-attempts/{attempt_id}/reconcile` (`outcome: Literal["accepted", "failed"]`, `message_id`, `notes`).
  - `GET /api/v1/sending/controls`, `POST /api/v1/sending/pause`, `POST /api/v1/sending/resume` (and configurable daily limit `1..20`).
- **Local Web UI** (`routes.py`, templates, `outreach.js`):
  - Fix `dashboard_view` to read `get_sending_controls()` and UTC-naive `get_daily_quota_status()` separated for live vs dry-run, plus Global Pause/Resume toggle.
  - Display per-sequence status badges (`Draft`, `Approved`, `Sending`, `Sent`, `Failed`, `Unknown`) on `thread_detail.html` and `draft_detail.html` while keeping `OutreachThread.status == 'sent'` after initial send.
  - Provide Approve / Revoke / Simulate Dry-Run Send (or Send Approved Email) / Manual Retry (only after `failed`) / Unknown — Action Required reconciliation panel with duplicate-send risk warning, plus `/sending` outbound activity view.
- **Security**:
  - Redact secrets, URLs, and control characters from all `error_message`, `smtp_response`, logs, API responses, and UI alerts (`raise ... from None`).
  - Enforce CRLF/null rejection, single-recipient validation, TLS >= 1.2 + `ssl.CERT_REQUIRED` + `check_hostname=True` + STARTTLS contract for any future SMTP adapter, `LocalSecurityMiddleware` CSRF/Origin checks, Jinja2 autoescaping + external `outreach.js` (strict CSP), and append-only `audit_log`.

---

## 10. Task Plan & Mandatory Test Requirements

1. **Task 1 — Config, Pragmas, Models & Migration**: `PRAGMA busy_timeout=5000`; `Settings` extensions (`allow_live_sending`, `email_provider`, `delivery_timeout_seconds`, `send_attempt_lease_seconds`, `daily_sending_limit` `1..20`); `Draft.approvals`, `Approval`, `SendAttempt`, `OutreachEvent` updates; FK-safe Alembic migration (`upgrade` + `downgrade`).
2. **Task 2 — Provider Interface & Factory**: `email_interface.py`, `dry_run_email.py`, `email_factory.py` + `test_email_providers.py`.
3. **Task 3 — Approval Integrity & Draft Integration**: `approval_service.py` + `draft_service.py` sequence lock & invalidation + `test_approval_service.py`.
4. **Task 4 — Sending Service, Quota, Lock Contention, Lease Recovery & Reconciliation**: `sending_service.py` + `main.py` startup recovery + `test_sending_service.py`.
5. **Task 5 — REST API, Local UI, Verification & Docs**: `schemas/sending.py`, `api/v1/sending.py`, UI routes/templates/JS + `test_sending_api_ui.py` + full regression & `AGENT_PROGRESS.md`.

### Mandatory Stage 5 Test Coverage (All External Delivery Mocked / Zero Real SMTP)

- **Approval Tampering, History & Invalidation**: 6-part SHA-256 + snapshot mismatch; direct DB mutation of `draft`, `email_addresses.address`, or `selected_email_address_id` blocked (`send_blocked`); edit/regeneration invalidates old approval & resets initial thread `'draft'`; `approve -> revoke -> approve` preserves `'revoked'` row with `Draft.approvals` one-to-many; sequence locks prevent editing/regenerating sequences with active/uncertain/accepted live attempts, live `OutreachEvent`, or in-flight/unknown dry-run attempts without blocking Follow-ups #2/#3.
- **Idempotency & Fingerprint Safety**: Pure 64-char SHA-256 `idempotency_key` for both client-supplied and auto-generated keys; terminal replay (`200`, `X-Idempotent-Replay: true`); mismatched fingerprint (`409`); unkeyed conflict blocked by partial unique indexes.
- **Quota & Contention**: Multi-session / multi-process / `ThreadPoolExecutor` + `Barrier` file-backed WAL tests at `19/20` quota; pre-dispatch `dispatch_started=0` releases slot; post-dispatch `dispatch_started=1` consumes slot; `1..20` cap validation; **SQLite lock contention tests** using independent database sessions/processes verifying bounded handling, retryable pre-dispatch errors, and zero provider dispatch after reservation/transaction failure.
- **Outcomes, Lease Recovery, Fencing & Reconciliation**: Mocked `accepted` / `PermanentDeliveryError` / `IndeterminateDeliveryError` / timeout; startup recovery of `pending` -> `failed` and `sending` -> `unknown` (`409`); `lease_token` CAS fencing prevents stale worker overwrite/duplicate `OutreachEvent`; manual retry after `failed`; operator reconciliation (`accepted` / `failed`, including dry-run `unknown` non-mutation).
- **Dry-Run Isolation & Provider Security**: `DRY_RUN=true` / `ALLOW_LIVE_SENDING=false` gating; Zoho Free / `zoho_smtp` rejection; zero auto-fallback; dry-run never mutates `OutreachThread.status`, inserts zero `OutreachEvent` (`CHECK (dry_run = 0)`), keeps separate quota, and does not block subsequent live send; CRLF/null/multi-recipient validation and secret redaction.
- **Alembic Migration & Failure Tests**:
  - Normal `upgrade("head")` / `downgrade("c41d9e7a2b18")` roundtrip preserving existing `approvals`, `send_attempts`, `outreach_events`, and `bounces` relationships (`PRAGMA foreign_key_check == []`, `PRAGMA foreign_keys == 1`), plus `downgrade()` refusal on duplicate `draft_id` or non-active approval history.
  - **Mandatory Migration Failure Tests**:
    1. Failure **before** `approvals` rebuild (e.g., pre-check / unbackfillable row / nonzero `outreach_events.dry_run`).
    2. Failure **during** `approvals` rebuild.
    3. Failure **during** `outreach_events` rebuild.
    Verifying in each failure scenario that data is not silently corrupted, `approvals` / `send_attempts` / `outreach_events` / `bounces` relationships remain preserved, and foreign-key state remains consistent.
