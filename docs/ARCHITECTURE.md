# Architecture — Tandora Lead Management & Outreach Application

## 1. System Overview

Tandora is a locally deployed, single-user application designed for high-precision prospect management and outreach on Windows 11.

The system consists of:

- **FastAPI Core Application**: A Python backend that serves both a RESTful API and a lightweight, server-rendered web management interface (using Jinja2 templates and vanilla HTML/CSS/JS).
- **SQLite Database**: The single, authoritative persistence engine managed via SQLAlchemy 2.x and Alembic migrations.
- **Chrome Extension (Manifest V3)**: A browser companion that captures prospect data from LinkedIn profiles, LinkedIn posts, company pages, job boards, and visible ContactOut/Apollo.io panels, submitting structured payloads to the local backend.
- **Persistent Scheduler**: A database-backed dispatch engine using APScheduler for executing follow-ups on days 3, 7, and 14, complete with startup recovery.
- **External Integration Connectors**:
  - *Gemini API* (primary) and *Ollama* (optional local) for AI draft generation.
  - *Reoon Email Verifier API* for deliverability checks with 30-day caching.
  - *Zoho Mail* (SMTP for sending with persistent send attempts; IMAP for reply/bounce tracking).
  - *Google Sheets API v4* for user-initiated bidirectional synchronization.

The application binds strictly to `127.0.0.1:8000`. No cloud infrastructure, containerization, or external network exposure is introduced.

---

## 2. Component Responsibilities

### 2.1 FastAPI Core & Local Web Interface

**Responsibilities**:
- Serves the local web management interface (Jinja2 templates + responsive CSS) accessible at `http://127.0.0.1:8000`.
- Exposes RESTful endpoints under `/api/v1/` for extension capture, third-party integrations, and automated operations.
- Enforces the shared extension authentication secret (`X-Extension-Secret`).
- Orchestrates business workflows across deduplication, verification, AI drafting, approval, sending, and synchronization.
- Manages database sessions, connection pooling, and SQLite foreign key pragmas.

### 2.2 Local Web Interface Views (Server-Rendered)

1. **Dashboard**: High-level metrics, daily sending quota utilization (today's count vs. 20 limit), global pause toggle status, and recent activity feed.
2. **Organizations / Companies**: List, search, detail view, suppression status, and associated opportunities/contacts.
3. **Opportunities / Prospects**: Track employment and freelance opportunities, statuses (`active`, `paused`, `closed`, `won`, `lost`), and linked decision-makers.
4. **Contacts**: Contact profiles, normalized LinkedIn URLs, titles, locations, notes, duplicate warning flags, and linked opportunities.
5. **Emails & Phone Numbers**: Individual records with full provenance (source: `ContactOut`, `Apollo`, `LinkedIn`, `manual`; source URL, timestamp) and deliverability status.
6. **Email Verification**: Reoon verification trigger, cached results viewer, credit consumption stats, and automated verification classification badges (`safe`, `catch-all`, `role_account` vs suppressed statuses).
7. **Outreach Threads & Drafts**: Thread history, locked selected email address, draft generator, version history viewer, per-sequence status badges (`Draft`, `Approved`, `Sending`, `Sent`, `Failed`, `Unknown`), and editor.
8. **Approval Center**: Content review, 6-part SHA-256 approval content hash generation, approval/revocation actions, and preserved approval history.
9. **Send Attempts & Outbound Queue**: Persistent send attempt lifecycle viewer (`pending`, `sending`, `accepted`, `failed`, `unknown`), dry-run/live mode isolation, sanitized error logs, and explicit manual reconciliation for `unknown` states with duplicate-send risk notice.
10. **Suppression Management**: Person-level, address-level, and organization-level suppression lists with reason tracking and audit trail.
11. **Google Sheets Sync**: Manual sync trigger, diff inspection, conflict resolution table, and sync history.

### 2.3 Chrome Extension (Manifest V3)

**Responsibilities**:
- **Supported Page Types**:
  - LinkedIn individual profile pages (extracts full name, headline, current company, title, location, LinkedIn URL).
  - LinkedIn posts (extracts post author name, author LinkedIn URL, headline, post URL, post excerpt, timestamp, mentioned companies; keeps post author distinct from profile viewed).
  - LinkedIn company pages and job listings.
  - Arbitrary prospect websites and career pages.
  - Visible ContactOut and Apollo.io browser-extension overlays and panels (strictly best-effort and conditional when rendered in the active DOM; closed shadow roots, isolated extension contexts, and sandboxed frames can prevent DOM access).
- **Essential Manual Paste Fallback**: Provides a first-class, mandatory paste-and-parse interface within the popup when third-party extension overlays are isolated in closed shadow roots, sandboxed iframes, or inaccessible extension contexts.
- **Review Before Submit**: Displays all extracted data in an editable popup form allowing user review, correction, and annotation prior to persistence.
- **Provenance Tagging**: Tags each extracted email and phone with its detected source (`ContactOut`, `Apollo`, `LinkedIn`, `manual`).
- **Least-Privilege Security**: Requests only `activeTab`, `scripting`, and `storage`. Restricts network access exclusively to `http://127.0.0.1:8000/*`. Avoids `<all_urls>`.

### 2.4 SQLite Database

**Responsibilities**:
- Single source of truth for all application state.
- Authoritative transactional coordination for daily sending quotas, duplicate prevention, concurrent follow-up claims, and idempotency across processes and restarts.
- Enforces relational integrity with `PRAGMA foreign_keys = ON` and `PRAGMA journal_mode = WAL` on every connection.
- Stores 21 canonical tables covering organizations, opportunities, contacts, roles, emails, phones, verifications, captures, posts, threads, drafts, approvals, send attempts, events, schedules, replies, bounces, sync state, audit logs, and app config.
- Stores immutable event records in `audit_log` (INSERT-only).

### 2.5 Approval & Content Hashing Service

**Responsibilities**:
- Guarantees that only the exact content and locked recipient reviewed and approved by the user can be dispatched.
- Generates a 6-part SHA-256 hash over: `str(selected_email_address_id) + "\n" + address.strip().lower() + "\n" + subject.strip() + "\n" + normalize_newlines(body).strip() + "\n" + str(draft_id) + "\n" + str(version)`.
- Persists historical approvals (`Draft.approvals` one-to-many; `status` `'active' | 'revoked' | 'invalidated'`) with active-only partial unique constraints.
- Validates active approval status, exact snapshots (`subject_snapshot`, `body_snapshot`), latest version, recipient binding, and recalculated 6-part hash immediately prior to delivery.
- Enforces approval invalidation and sequence locks: any edit or regeneration creates `vN+1` and marks prior active approvals `'invalidated'`, while blocking modification of sequences with active, uncertain, or accepted sends.

### 2.6 Email Delivery & Persistent Send Attempt Service

**Responsibilities**:
- Executes the two-phase persistent send attempt lifecycle:
  $$\text{Pre-Send Checks} \rightarrow \text{Phase 1A: 'pending' (dispatch\_started=0)} \rightarrow \text{Phase 1B: 'sending' (dispatch\_started=1)} \rightarrow \text{Invoke Provider} \rightarrow \text{Phase 2 CAS: 'accepted'/'failed'/'unknown'}$$
- Prevents duplicate sends using pure 64-char SHA-256 `idempotency_key` values and sequence-scoped partial unique indexes partitioned by `dry_run`.
- Authoritatively enforces `1..20` daily sending quotas (default `20`, tracked via `dispatch_started` separately per `dry_run` mode) using SQLite `BEGIN IMMEDIATE`, `PRAGMA busy_timeout=5000`, `lease_token` CAS fencing, and bounded lock-contention handling (zero provider dispatch after reservation/transaction failures).
- Enforces `DRY_RUN=true` and `ALLOW_LIVE_SENDING=false` defaults, rejects Zoho Free SMTP in Stage 5 with zero automatic provider fallback, and guarantees dry-run attempts never mutate `outreach_threads.status` or insert `outreach_events` (`CHECK (dry_run = 0)`).
- Flags indeterminate failures or expired `sending` leases as `unknown` (`409 Conflict`); disables automated resending and mandates explicit operator reconciliation with duplicate-send risk communicated. Note: an `accepted` outcome indicates provider relay acceptance, not guaranteed inbox delivery.

### 2.7 Inbox Monitoring & Suppression Service

**Responsibilities**:
- Polls Zoho IMAP on a background schedule (e.g., every 15 minutes).
- Correlates incoming messages to outbound outreach threads via `In-Reply-To` and `References` headers.
- Automatically transitions thread status to `replied` and cancels/suppresses all pending follow-up schedules.
- Parses Delivery Status Notifications (DSNs), registers hard bounces, and flags the corresponding email address as suppressed.
- Enforces multi-level suppression (person, address, organization).

### 2.8 Database-Driven Scheduler & Recovery

**Responsibilities**:
- Follow-up dispatch on days 3, 7, and 14.
- Follow-up records stored authoritatively in SQLite (`followup_schedules`).
- On application restart:
  1. Queries SQLite for overdue or pending schedules.
  2. Verifies thread eligibility (not replied, bounced, or suppressed).
  3. Checks approval record and re-validates SHA-256 content hash.
  4. Verifies daily quota and global pause state.
  5. Schedules tasks safely with duplicate-dispatch guards.

### 2.9 AI Provider Integration (Gemini & Ollama)

**Responsibilities**:
- Generates tailored outreach drafts using entity context (organization description, opportunity requirements, contact background, notes, post content).
- Implements `LLMProvider` protocol interface for zero-code-change switching between cloud Gemini (`gemini-3.5-flash-lite`, with `gemini-3.8-flash` supported via configuration) and local Ollama (`llama3.2`).
- Validates structured output and prevents hallucinated placeholders.

### 2.10 Reoon Email Verifier Integration

**Responsibilities**:
- Calls Reoon API (`mode=power`) to verify address deliverability.
- Caches verification results for 30 days to protect API credits.
- Confirmed Stage 3 Classification Policy:
  - `safe`, `catch-all`, `role_account`: Automatically approved and eligible for outreach drafting.
  - `invalid`, `unknown`, `disposable`: Suppressed (blocked from outreach), with suppression reversible through manual review.
  - Network timeouts and technical API errors remain explicitly distinguished from genuine Reoon `unknown` deliverability results.
  - Verification approval does not authorize email sending: manual approval of every draft remains inviolable.

### 2.11 Google Sheets Synchronization

**Responsibilities**:
- User-triggered manual bidirectional synchronization via Google Sheets API v4.
- Matches records via stable UUID `external_id`.
- Detects field-level conflicts and stages them for manual user resolution.
- Enforces strict idempotency.

---

## 3. Technology Stack

| Layer | Technology | Version | Justification |
|-------|------------|---------|---------------|
| Backend Runtime | Python | 3.12+ | Type safety, modern async runtime, robust email/AI ecosystem |
| Web & API Framework | FastAPI | 0.110+ | High-performance ASGI framework, automatic validation, native Jinja2 support |
| Template Engine | Jinja2 | 3.1+ | Lightweight server-rendered local UI without frontend build complexity |
| ORM | SQLAlchemy | 2.0+ | Modern 2.0-style syntax, robust SQLite transaction & relationship handling |
| Schema Migrations | Alembic | 1.13+ | Version-controlled, reproducible database migrations |
| Persistence | SQLite | 3.40+ | Zero-cost, serverless, atomic transactions, embedded local file |
| Scheduling | APScheduler | 3.10+ | Lightweight in-process job scheduling backed by SQLite records |
| Browser Extension | Chrome Manifest V3 | MV3 | Modern standard, isolated service workers, least-privilege permissions |
| AI Drafting (Primary) | Gemini API | gemini-3.5-flash-lite | Fast, cost-conscious default (Gemini 1.5 Flash retired; gemini-3.8-flash configurable alternative) |
| AI Drafting (Optional) | Ollama | Local | Fully offline, zero-cost fallback for local LLM execution |
| Email Deliverability | Reoon API | v1 | Reliable deliverability verification, catch-all detection, credit efficiency |
| Email Delivery | Zoho SMTP | TLS 587 | Standard business email transport with STARTTLS encryption |
| Inbox Polling | Zoho IMAP | SSL 993 | Reliable inbox inspection, header analysis, DSN bounce detection |
| External Sheet Sync | Google Sheets API | v4 | Universal tabular access and spreadsheet backup interface |
| Configuration | python-dotenv | 1.0+ | Secure local environment variable isolation; gitignored `.env` |
| Testing | pytest / pytest-asyncio | 8.0+ | Comprehensive automated test coverage with in-memory SQLite and service mocks |

---

## 4. Mermaid Component Architecture

```mermaid
graph TD
    subgraph Browser["User Browser (Chrome)"]
        EXT["Tandora Extension (Manifest V3)\nContent Scripts + Review Popup"]
        WEBUI["Local Web UI (HTML/CSS/JS)\nServer-Rendered via Jinja2"]
    end

    subgraph Backend["FastAPI Backend (127.0.0.1:8000)"]
        API["REST API Routers\n/api/v1/captures, /api/v1/..."]
        UIR["UI View Routers\nDashboard, Contacts, Drafts, Approvals"]
        DEDUP["Deduplication Engine\nNormalized LinkedIn / Email"]
        AUTH["Extension Secret Guard\nX-Extension-Secret"]
        DRAFT_SVC["AI Drafting Service"]
        APP_SVC["Approval Service\nSHA-256 Content Hash Engine"]
        SEND_SVC["Email Delivery Service\nPersistent Send Attempts + Idempotency"]
        SCHED["APScheduler Engine\nDatabase-Driven Recovery"]
        INBOX_SVC["Inbox Poller\nIMAP Reply & Bounce Matching"]
        SYNC_SVC["Google Sheets Sync Service\nConflict Detection Engine"]
    end

    subgraph Storage["Persistence Layer"]
        DB[("SQLite Database (tandora.db)\n20 Normalized Tables\nPRAGMA foreign_keys = ON")]
        AUDIT["Immutable Audit Log\nINSERT-only Audit Trail"]
    end

    subgraph External["External Services"]
        GEMINI["Gemini API\n(gemini-3.5-flash-lite)"]
        OLLAMA["Ollama Local\n(llama3.2 Optional)"]
        REOON["Reoon Verifier API\n(30-day Cache)"]
        ZOHO_SMTP["Zoho SMTP\n(TLS Port 587)"]
        ZOHO_IMAP["Zoho IMAP\n(SSL Port 993)"]
        GSHEETS["Google Sheets API v4\n(Service Account)"]
    end

    EXT -->|Authenticated POST /captures| AUTH
    AUTH --> API
    WEBUI <-->|HTTP / HTML Form Actions| UIR
    UIR <--> DB
    API <--> DEDUP
    DEDUP <--> DB
    API <--> DB
    DRAFT_SVC <--> DB
    DRAFT_SVC -->|Prompt Context| GEMINI
    DRAFT_SVC -.->|Local Inference| OLLAMA
    APP_SVC <--> DB
    SEND_SVC <--> DB
    SEND_SVC -->|Serialized Delivery| ZOHO_SMTP
    SCHED <--> DB
    SCHED --> SEND_SVC
    INBOX_SVC -->|Poll Unread/DSN| ZOHO_IMAP
    INBOX_SVC <--> DB
    SYNC_SVC <--> DB
    SYNC_SVC <--> GSHEETS
    API -->|Deliverability Check| REOON
    REOON <--> DB
    SEND_SVC --> AUDIT
    APP_SVC --> AUDIT
    DEDUP --> AUDIT
```

---

## 5. Mermaid Data Flow Diagrams

### 5.1 Prospect Capture & Deduplication Flow

```mermaid
flowchart TD
    A[User views LinkedIn Profile / Post / Overlay] --> B[User activates Tandora Extension Alt+Shift+T]
    B --> C{Content Accessible in DOM?}
    C -->|Yes| D[Content Script reads visible fields]
    C -->|No / Isolated Overlay| E[User copies text into manual popup form]
    D --> F[Popup displays extracted entity preview]
    E --> F
    F --> G[User edits, adds notes & clicks 'Capture Prospect']
    G --> H[POST /api/v1/captures with X-Extension-Secret]
    H --> I[Backend records Raw Capture in captures table]
    I --> J{LinkedIn URL present?}
    J -->|Yes| K[Normalize LinkedIn URL - strip params/trailing slash]
    J -->|No| L[Normalize Email Address]
    K --> M{Existing Contact with normalized URL?}
    M -->|Yes| N[Update existing Contact & link new Opportunity]
    M -->|No| O{Email matches existing Contact?}
    O -->|Yes| N
    O -->|No| P{Name + Company match?}
    P -->|Yes| Q[Create Contact with duplicate_flag = 1 for review]
    P -->|No| R[Create new Contact record]
    N --> S[Insert distinct Email & Phone records with individual Provenance]
    Q --> S
    R --> S
    S --> T[Write audit_log entry: prospect_captured]
```

### 5.2 Approval & Reliable Send Attempt Flow

```mermaid
flowchart TD
    A[Latest draft version N] --> B[User reviews draft in Local Web UI]
    B --> C[User clicks 'Approve Draft']
    C --> D[Compute 6-part SHA-256 Hash over email_id + address + subject + norm_body + draft_id + version]
    D --> E[Invalidate prior active in sequence & insert active Approval row]
    E --> F[Initial: thread status = 'approved' / Follow-up: thread keeps 'sent']
    
    F --> G[Send triggered via UI or API]
    G --> H[Acquire per-thread mutex & open BEGIN IMMEDIATE with busy_timeout=5000]
    H --> I[Verify 10 Pre-Send Checks, snapshots & 6-part hash]
    I --> J{All Checks Pass?}
    J -->|No| K[Abort send, write send_blocked to audit_log, Release Lock]
    J -->|Yes| L[Phase 1A: Insert send_attempts 'pending' dispatch_started=0, pure 64-char SHA-256 key, lease_token & COMMIT]
    L --> M[Validate provider config & EmailMessage headers]
    M --> N{Pre-Dispatch Valid?}
    N -->|No| O[Mark 'failed' dispatch_started=0, release quota slot]
    N -->|Yes| P[Phase 1B: Commit 'sending', dispatch_started=1]
    P --> Q{Dry-Run Mode Active?}
    Q -->|Yes| R[DryRunEmailProvider simulation: 'accepted', dry_run=1, zero outreach_events, thread unchanged]
    Q -->|No| S[Invoke configured EmailDeliveryProvider - live disabled by default, no Zoho Free SMTP in Stage 5]
    S --> T{Provider DeliveryResult?}
    T -->|accepted| U[Phase 2 CAS: 'accepted', insert live outreach_events, initial thread -> 'sent']
    T -->|PermanentDeliveryError| V[Phase 2 CAS: 'failed' dispatch_started=1, slot retained, initial thread -> 'approved']
    T -->|Indeterminate / Timeout / Expired Lease| W[Phase 2 CAS: 'unknown', HTTP 409, require manual reconciliation]
```

---

## 6. Deployment Architecture

The application runs locally on a Windows 11 machine:

```
Windows 11 Laptop
├── Python 3.12 Virtual Environment (.venv)
│   ├── uvicorn app.main:app --host 127.0.0.1 --port 8000
│   ├── FastAPI (REST API + Jinja2 HTML Views)
│   ├── APScheduler (In-process background runner with SQLite recovery)
│   └── Integrations (Gemini, Reoon, Zoho, Google Sheets)
├── Local SQLite Database File (./data/tandora.db)
├── Environment Configuration (.env, gitignored)
├── Chrome Extension (Loaded unpacked from ./extension in Google Chrome)
└── Ollama Instance (Optional, http://127.0.0.1:11434)
```

---

## 7. Key Architectural Decisions and Rationales

| Decision | Choice | Rationale |
|----------|--------|-----------|
| Local UI Architecture | FastAPI + Jinja2 Server-Rendered HTML | Eliminates node_modules, build chains, and SPA complexity while delivering a full management UI in Stage 1. |
| Persistence Engine | SQLite + WAL mode | Zero infrastructure cost, instant backups, handles single-user volume easily, zero network latency. |
| Approval Content Integrity | 6-part SHA-256 `approved_content_hash` + snapshots | Mathematically binds locked email ID, address, subject, normalized body, draft ID, and version while preserving approval history (`Draft.approvals`). |
| Delivery Reliability | Two-phase `send_attempts` lifecycle + lease CAS | Eliminates duplicate sends and quota drift across crashes; `dispatch_started` isolates pre-dispatch from post-dispatch outcomes; dry-run stays isolated. |
| Concurrency Control & Quota Coordination | SQLite `BEGIN IMMEDIATE` + `busy_timeout=5000` + partial unique indexes | Authoritative protection across processes and restarts with bounded lock-contention handling; per-thread mutex is strictly auxiliary. |
| Deduplication Strategy | Normalized LinkedIn URL $\rightarrow$ Email $\rightarrow$ Name+Company Flag | Deterministic matching without accidentally conflating distinct individuals who share identical names. |
| Third-Party Overlay Extraction | Conditional DOM Reading + Essential Manual Paste Fallback | Inspection of third-party overlays (ContactOut, Apollo) is strictly conditional and best-effort due to closed shadow roots; manual paste fallback is essential and mandatory. |
| Scheduler State | SQLite `followup_schedules` authoritative | Survives laptop sleeps, restarts, and crashes; APScheduler merely polls the persistent schedule. |
