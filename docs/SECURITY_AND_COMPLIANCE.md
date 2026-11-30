# Security and Compliance — Tandora Lead Management & Outreach Application

## 1. Secrets Management & Configuration Strategy

### 1.1 Strict Rules
- **No secrets in source code**: API keys, passwords, and tokens must never appear in Python files, JavaScript files, or any committed repository files.
- **No secrets in version control**: The `.env` file is explicitly ignored in `.gitignore`. It must never be committed.
- **Environment variables are authoritative**: All sensitive credentials are loaded via `python-dotenv` at runtime.

### 1.2 Required & Optional Environment Variables

| Variable | Purpose | Classification |
|----------|---------|----------------|
| `EXTENSION_API_SECRET` | Shared secret header (`X-Extension-Secret`) for Chrome Extension | Core Local Security |
| `DATABASE_PATH` | Path to SQLite database file (default: `./data/tandora.db`) | Local Storage |
| `DRY_RUN` | Enable simulated delivery mode without live transport (default: `true`) | Delivery Safeguard |
| `ALLOW_LIVE_SENDING` | Explicit opt-in gate required alongside `DRY_RUN=false` (default: `false`) | Delivery Safeguard |
| `EMAIL_PROVIDER` | Configured email delivery provider identifier (default: `dry_run`) | Delivery Safeguard |
| `DELIVERY_TIMEOUT_SECONDS` | Per-attempt delivery timeout in seconds (default: `30.0`) | Delivery Safeguard |
| `SEND_ATTEMPT_LEASE_SECONDS` | Optional lease duration > `DELIVERY_TIMEOUT_SECONDS` (default: +`30.0s`) | Delivery Safeguard |
| `GEMINI_API_KEY` | Gemini API key for AI draft generation | Integration |
| `REOON_API_KEY` | Reoon Email Verifier API key | Integration |
| `ZOHO_SMTP_USERNAME` | Zoho Mail sender email address (Stage 6+; Zoho Free SMTP unsupported in Stage 5) | Integration |
| `ZOHO_SMTP_PASSWORD` | Zoho Mail application-specific password | Integration |
| `ZOHO_IMAP_USERNAME` | Zoho Mail inbox monitoring address | Integration |
| `ZOHO_IMAP_PASSWORD` | Zoho Mail IMAP application-specific password | Integration |
| `GOOGLE_CREDENTIALS_PATH` | Path to Google Cloud Service Account credentials JSON | Integration |
| `GOOGLE_SHEETS_ID` | Target spreadsheet ID for bidirectional sync | Integration |
| `OLLAMA_BASE_URL` | Base URL for local Ollama instance (default: `http://127.0.0.1:11434`) | Integration |

### 1.3 Integration-Specific On-Demand Validation
The application boots cleanly without requiring all external service credentials upfront. 

- Unconfigured integrations do not block unrelated features or application startup.
- When an operation requires an unconfigured service (e.g., verifying an address without `REOON_API_KEY`), the service raises a clear, actionable error identifying the missing variable.
- Secrets are never exposed in logs, error traces, or API responses.

---

## 2. API & Network Security

### 2.1 Localhost Binding
- The FastAPI application binds strictly to `127.0.0.1:8000`.
- Binding to `0.0.0.0` or public interfaces is strictly prohibited.
- No remote access, tunneling, or public port forwarding is configured.

### 2.2 Chrome Extension Authentication
- Every request from the Chrome Extension to `/api/v1/captures` must include the `X-Extension-Secret` header.
- The extension stores this secret securely in `chrome.storage.local`.
- The backend validates the secret via dependency injection (`require_extension_secret`). Missing or incorrect secrets return HTTP 401.

---

## 3. Database Security & Integrity

### 3.1 SQL Injection Prevention
- All database interactions use SQLAlchemy 2.x parameterized statements (`select()`, `insert()`).
- Raw SQL string concatenation is strictly prohibited.
- `PRAGMA foreign_keys = ON` is enforced on every SQLite connection.

### 3.2 Audit Log Immutability
- The `audit_log` table is strictly append-only (INSERT-only).
- No code path or API endpoint may execute `UPDATE` or `DELETE` on `audit_log`.

---

## 4. Approval Integrity & Content Hashing

### 4.1 6-Part SHA-256 Approval Content Hash
To guarantee that the exact text and locked recipient approved by the user are what get transmitted, Tandora enforces cryptographic content hashing:

$$\text{approved\_content\_hash} = \text{SHA256}\Big(\text{str(selected\_email\_address\_id)} + \text{"\textbackslash n"} + \text{address.strip().lower()} + \text{"\textbackslash n"} + \text{subject.strip()} + \text{"\textbackslash n"} + \text{normalize\_newlines(body).strip()} + \text{"\textbackslash n"} + \text{str(draft\_id)} + \text{"\textbackslash n"} + \text{str(version)}\Big)$$

### 4.2 Pre-Send Hash & Snapshot Validation
Immediately before dispatching an email:
1. The delivery service verifies `approval.status == 'active'`, exact ownership (`draft_id`, `outreach_thread_id`, `selected_email_address_id`), exact recipient address match, latest version in sequence, and exact snapshot equality (`subject_snapshot == draft.subject` and `body_snapshot == draft.body`).
2. It recalculates the 6-part SHA-256 hash from the current draft and selected recipient and compares against `approvals.approved_content_hash`.
3. If any check fails, sending is immediately aborted, flagged as an approval integrity failure, and logged as `send_blocked`.

### 4.3 Historical Preservation & Invalidation on Edit
All approval records (`active`, `revoked`, `invalidated`) are preserved permanently. Any manual edit or regeneration of a draft creates a new version (`vN+1`) and atomically transitions prior `'active'` approvals in that sequence to `'invalidated'`, requiring fresh explicit approval.

---

## 5. Email Delivery Reliability & Persistent Send Attempts

### 5.1 Distributed Transaction Limitation
External delivery providers and SQLite do not participate in a shared two-phase distributed transaction. To eliminate duplicate delivery and quota drift, Tandora implements a two-phase persistent lifecycle state machine:
$$\text{Pre-Send Checks} \rightarrow \text{Phase 1A: Persist 'pending' (dispatch\_started=0)} \rightarrow \text{Phase 1B: Commit 'sending' (dispatch\_started=1)} \rightarrow \text{Invoke Provider} \rightarrow \text{Phase 2 CAS: 'accepted'/'failed'/'unknown'}$$

### 5.2 Send Attempt Lifecycle States

| State | Definition | Next Action |
|-------|------------|-------------|
| `pending` | Pre-send checks passed; unique attempt and lease reserved (`dispatch_started = 0`, `delivery_outcome = NULL`) | Validate config/headers; transition to `sending` |
| `sending` | `dispatch_started = 1` committed; external provider dispatch initiated (`delivery_outcome = NULL`) | Await provider `DeliveryResult` |
| `accepted` | Provider confirmed relay acceptance (`delivery_outcome = 'accepted'`; does **not** prove inbox delivery) | If `dry_run = 0`, create `outreach_event` & transition initial thread to `'sent'` |
| `failed` | Pre-dispatch error (`dispatch_started = 0`, quota released) or definitive provider rejection (`dispatch_started = 1`, quota retained) | Log sanitized error; explicit manual retry only |
| `unknown` | Timeout, indeterminate error, or expired `sending` lease (`dispatch_started = 1`, quota retained) | **NEVER auto-resend**; block sends (`409`) until operator reconciliation (with duplicate-send risk warning) |

### 5.3 Idempotency, Provider Boundaries & Concurrency Coordination
- **Pure 64-Char SHA-256 Idempotency Keys**: Enforced by `UNIQUE(send_attempts.idempotency_key)` using a pure 64-character hex SHA-256 digest (`client:{thread_id}:{key}` or `auto:{thread_id}:{draft_id}:{approval_id}:{attempt_number}:{uuid4()}`), plus `uq_send_attempts_thread_client_key` and sequence-scoped partial unique indexes.
- **Authoritative Transactional Coordination**: Quota checks, reservation, and CAS updates run inside SQLite `BEGIN IMMEDIATE` transactions with `PRAGMA busy_timeout=5000` and bounded lock-contention handling (never dispatching to a provider after a transaction/reservation failure).
- **Provider Policy**: Live sending requires `DRY_RUN=false` AND `ALLOW_LIVE_SENDING=true`. Zoho Free SMTP is unsupported for automated outreach and disabled in Stage 5; zero automatic provider fallback is permitted.

### 5.4 Dry-Run Isolation
- Controlled by `DRY_RUN = true` (default).
- Executes complete pre-send checks, 6-part hash verification, and `send_attempts` lifecycle with `dry_run = 1`, using a separate dry-run quota pool.
- **Strict Isolation**: Dry-run attempts and dry-run reconciliations never mutate `outreach_threads.status` and never insert rows into `outreach_events` (enforced by `CHECK (dry_run = 0)`).

---

## 6. Safe Sending Controls (10 Mandatory Pre-Send Checks)

Every outbound email dispatch must satisfy all 10 checks against persistent database records inside Phase 1A (`BEGIN IMMEDIATE`):

1. ✅ **Exact Active Approval**: Active `approvals` record exists referencing exact `draft_id`, `outreach_thread_id`, and latest version in sequence.
2. ✅ **Global Pause Disabled**: `app_config.sending_paused == 'false'`.
3. ✅ **Dispatch-Aware Daily Quota Available**: Today's UTC count for active `dry_run` mode (`0` or `1`) is strictly below `daily_sending_limit` (`1..20`, default `20`).
4. ✅ **Contact & Company Not Suppressed**: `contacts.suppressed == 0` and neither opportunity nor contact company has `suppressed == 1`.
5. ✅ **Address Not Suppressed or Hard-Bounced**: `email_addresses.suppressed == 0` and zero hard `Bounce` rows (`lower(bounce_type) == 'hard'`).
6. ✅ **Verification Eligibility (`is_address_usable()`)**: Latest verification status is `safe`, `catch-all`, or `role_account` and `expires_at > _utc_now_naive()` (technical API errors/timeouts are never treated as valid verification).
7. ✅ **Recipient Binding**: `OutreachThread.selected_email_address_id` belongs to `thread.contact_id` and matches `approval.selected_email_address_id` and normalized `approval.recipient_address`.
8. ✅ **No Duplicate / Active Sequence Dispatch**: Zero live `outreach_events` for the sequence, and zero conflicting `send_attempts` in the active mode (`pending`/`sending`/`accepted`/`unknown` for live; `pending`/`sending`/`unknown` for dry-run).
9. ✅ **Thread Eligibility**: `outreach_threads.status` is eligible (`'approved'` for initial with active approval, `'sent'` for follow-up; not `'sending'`, `'suppressed'`, `'replied'`, `'bounced'`, or `'closed'`).
10. ✅ **Content & Snapshot Integrity**: `subject_snapshot == draft.subject`, `body_snapshot == draft.body`, and recalculated 6-part SHA-256 hash matches `approvals.approved_content_hash`.

If any check fails, dispatch is aborted, a `send_blocked` entry is recorded in `audit_log`, and no provider dispatch occurs.

---

## 7. Privacy, Third-Party Compliance & Outreach Regulations

### 7.1 Third-Party Extension Boundaries (ContactOut & Apollo)
- **Zero API Scraping**: Tandora never interacts with, reverse-engineers, or calls ContactOut or Apollo backend servers.
- **Strictly Conditional DOM Extraction**: Reading visible overlays from ContactOut or Apollo.io is strictly best-effort and conditional. Closed shadow roots, isolated extension contexts, and sandboxed iframes inherently prevent content scripts from inspecting or traversing third-party extension UI elements.
- **Essential Manual Paste Fallback**: Because DOM access cannot be guaranteed, the manual copy-paste fallback parser is a mandatory, first-class requirement. The popup provides a direct paste-and-parse interface with heuristic regex extraction so the user can paste contact text directly.
- **User Initiation**: Data is extracted only upon explicit user action (clicking Capture or pressing `Alt+Shift+T`). No background DOM scraping.

### 7.2 LinkedIn Terms Compliance
- No automated profile-discovery loops, scraping bots, or background crawling.
- Captures are strictly user-initiated from pages the user has manually navigated to.
- Preserves post author identity as distinct from profile owners.

### 7.3 Email Verification is Not Consent
- Reoon verification confirms deliverability only. It does not imply consent.
- Outreach messages must include a clear, natural-language opt-out statement.

### 7.4 Multi-Level Suppression
- **Contact-Level**: `contacts.suppressed = 1`. Permanently blocks outreach to that individual across all opportunities.
- **Address-Level**: `email_addresses.suppressed = 1`. Blocks outreach using that specific email address.
- **Organization-Level**: `companies.suppressed = 1`. Blocks outreach to any contact employed by that organization.
- **Auto-Cancellation**: Suppressing an entity immediately cancels all associated pending `followup_schedules`.

### 7.5 SPF, DKIM & DMARC Deliverability Requirements
Stage 5 ships with `DRY_RUN = true` and `ALLOW_LIVE_SENDING = false`, and explicitly rejects Zoho Free SMTP for automated outreach. Before any future compliant live provider is enabled (`DRY_RUN = false`, `ALLOW_LIVE_SENDING = true`), the user must ensure their custom domain is configured with:
- **SPF**: Valid TXT record authorizing the compliant sending provider.
- **DKIM**: Valid domain key TXT record configured with the provider.
- **DMARC**: Policy TXT record (e.g. `v=DMARC1; p=none; ...`) to protect domain reputation.
- The `1..20` daily sending limit (default `20`) is Tandora's internal safety cap to protect domain warm-up and account standing.

---

## 8. Failure Handling & Recovery

| Failure Mode | Detection | System Action |
|--------------|-----------|---------------|
| Pre-Dispatch Validation / Lock Failure | Config/header check or SQLite lock contention (`dispatch_started = 0`) | Mark `pending` attempt `failed` (or abort pre-reservation); release quota slot; never invoke provider |
| Provider Definitive Rejection | `PermanentDeliveryError` (`dispatch_started = 1`) | Mark attempt `failed`; retain consumed quota slot; allow explicit manual retry only |
| Provider Timeout / Indeterminate Error | `IndeterminateDeliveryError`, timeout, or expired `sending` lease | Mark attempt `unknown`; retain quota slot; block sends (`409`) until operator reconciliation with duplicate-send warning |
| IMAP Connection Failure | Poller connection exception | Log error in audit log; retry on next 15-minute polling cycle |
| Reoon API Downtime | HTTP 5xx or connection error | Abort verification; return actionable error; address remains unverified (never interpreted as valid) |
| LLM API Outage | Gemini/Ollama HTTP error | Abort draft generation; return error to user; no draft version created |
| Application Restart Mid-Dispatch / Mid-Queue | Startup recovery routine | Recover expired `pending` $\rightarrow$ `failed` and expired `sending` $\rightarrow$ `unknown`; re-verify 10 pre-send checks for pending follow-ups |
