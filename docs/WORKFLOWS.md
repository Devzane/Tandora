# Workflows — Tandora Lead Management & Outreach Application

## Overview

This document specifies the complete user and system workflows for Tandora. Each workflow defines the exact interaction sequence across the Chrome Extension, Local Web UI, FastAPI backend, SQLite database, and external integrations.

---

## Workflow 1: Capture a LinkedIn Individual Profile

**Purpose**: Extract structured prospect and organization data while browsing an individual's LinkedIn profile.

```mermaid
flowchart TD
    A[User opens LinkedIn profile in Chrome] --> B[User triggers extension via Alt+Shift+T or popup icon]
    B --> C[Extension injects activeTab content script]
    C --> D[Script extracts visible DOM fields: full_name, headline, current_company, title, location, linkedin_url]
    D --> E[Popup pre-fills extracted data into editable fields]
    E --> F[User verifies details, selects Opportunity Type, adds notes]
    F --> G[User clicks 'Capture Prospect']
    G --> H[POST /api/v1/captures with X-Extension-Secret]
    H --> I[Backend normalizes LinkedIn URL - strip params and trailing slash]
    I --> J[Insert raw capture record into captures table]
    J --> K{Contact with normalized LinkedIn URL exists?}
    K -->|Yes| L[Update existing Contact & link new Opportunity]
    K -->|No| M[Create new Contact record]
    L --> N[Return created/updated Contact ID to extension]
    M --> N
    N --> O[Extension displays green success state with link to Local UI]
```

**Steps**:
1. User navigates to a LinkedIn profile (e.g. `https://www.linkedin.com/in/janedoe/`).
2. User triggers the Tandora extension popup via keyboard shortcut (`Alt+Shift+T`) or toolbar icon.
3. Content script reads visible profile elements:
   - Full Name, First Name, Last Name.
   - Headline / Current Job Title.
   - Current Company / Organization Name.
   - Company Website (if linked).
   - Location.
   - LinkedIn Profile URL.
4. Popup pre-populates extracted fields in an editable review form.
5. User selects opportunity intent: `employment` (e.g. hiring manager/recruiter) or `freelance_prospect` (e.g. potential client).
6. User clicks **"Capture Prospect"**.
7. Extension submits JSON payload to `POST /api/v1/captures` with `X-Extension-Secret`.
8. Backend canonicalizes the LinkedIn URL and evaluates deduplication rules.
9. Database commits records in `captures`, `companies`, `contacts`, and `opportunities`.
10. Extension displays success confirmation.

---

## Workflow 2: Capture a LinkedIn Post (Author & Context)

**Purpose**: Capture a hiring announcement or business opportunity post from LinkedIn, preserving the author as a decision-maker without conflating the post with a personal profile.

```mermaid
flowchart TD
    A[User views a LinkedIn post] --> B[User activates Tandora Extension]
    B --> C[Extension detects post container]
    C --> D[Extracts post author name, author LinkedIn URL, headline, post URL, post excerpt, timestamp]
    D --> E[Popup classifies as 'LinkedIn Post Capture']
    E --> F[User reviews post context and designates author role]
    F --> G[POST /api/v1/captures payload including post sub-object]
    G --> H[Backend records Capture and inserts linkedin_posts record]
    H --> I{Create Contact for Post Author?}
    I -->|Yes| J[Create/match Contact for Author & link to linkedin_posts]
    I -->|No| K[Store post solely as opportunity context]
    J --> L[Create Opportunity linked to author and company]
    K --> L
    L --> M[Write audit_log: post_captured]
```

**Steps**:
1. User views a post on LinkedIn (e.g. a CTO posting *"We're hiring a Senior DevOps Engineer"*).
2. User activates the Tandora extension.
3. Content script identifies post container and extracts:
   - Post author full name.
   - Author LinkedIn URL.
   - Author headline.
   - Post canonical URL and timestamp.
   - Post text body / excerpt.
   - Mentioned organizations.
4. Popup displays extracted post context and pre-fills an Opportunity title (e.g., *"Hiring DevOps Engineer"*).
5. User confirms whether the author should be registered as a decision-maker contact.
6. Extension submits payload to `POST /api/v1/captures`.
7. Backend inserts a `captures` record and a child `linkedin_posts` record, linking the author to `contacts` and creating the associated `opportunities` record.

---

## Workflow 3: Capture Third-Party Overlays (ContactOut & Apollo) with Essential Manual Fallback

**Purpose**: Capture contact information displayed by the user's installed third-party extensions when available, with a mandatory manual paste fallback.

**Compliance & Boundary Rules**:
- *No undocumented API calls, no token scraping, no server-side crawling.*
- *Read visibly rendered DOM elements in the active browser tab only when accessible.*
- *DOM extraction is strictly conditional and best-effort: closed shadow roots, isolated extension contexts, and sandboxed iframes prevent content script traversal. The manual paste fallback is essential and mandatory.*

```mermaid
flowchart TD
    A[User opens LinkedIn profile or company site] --> B[User manually opens ContactOut or Apollo panel]
    B --> C[Provider renders visible email/phone information]
    C --> D[User opens Tandora Extension]
    D --> E{Are overlay elements accessible in active DOM?}
    E -->|Yes (Conditional)| F[Content script extracts visible emails, phones, names]
    E -->|No / Closed Shadow DOM| G[Essential Manual Fallback: User copies text from overlay into Tandora form]
    F --> H[Tandora parser detects provider source: ContactOut or Apollo]
    G --> H
    H --> I[Popup displays extracted emails and phones with individual provenance tags]
    I --> J[User verifies details and clicks Save]
    J --> K[POST /api/v1/captures with emails and phone numbers arrays]
    K --> L[Backend inserts distinct email_addresses and phone_numbers with source metadata]
```

**Steps**:
1. User browses to a prospect profile and manually opens the ContactOut or Apollo.io overlay.
2. The third-party extension displays work emails, personal emails, or direct phone numbers.
3. User opens the Tandora extension.
4. Tandora content script attempts to inspect visible overlay containers in the active tab (conditional/best-effort).
5. If accessible: Tandora extracts contact strings and tags the source as `ContactOut` or `Apollo`.
6. **Essential Manual Fallback (Mandatory Core Feature)**: When the provider panel is rendered inside a closed shadow root (`shadowRoot` mode `closed`), sandboxed iframe, or isolated extension context:
   - User highlights and copies the visible contact text from the third-party panel.
   - User pastes the text into Tandora's popup **"Quick Import / Paste"** box.
   - Client-side heuristic parser extracts email patterns, phone patterns, and names into structured fields.
7. User reviews the structured emails and phone numbers.
8. Extension submits to `POST /api/v1/captures`.
9. Backend saves each email address in `email_addresses` and each phone number in `phone_numbers` as an independent record with `source = 'ContactOut'` or `source = 'Apollo'`, `source_url`, and `captured_at`.

---

## Workflow 4: Manage Records via Local Web UI

**Purpose**: Manage organizations, opportunities, contacts, and deliverability from the local server-rendered web application.

**Steps**:
1. User navigates to `http://127.0.0.1:8000/` in Chrome.
2. **Dashboard**: User checks key counts (total prospects, outreach threads, suppressed addresses, Reoon credits used, today's quota usage out of `daily_sending_limit` (`1..20`, default `20`), and global pause/dry-run status).
3. **Organizations**: User views organization list, adds descriptions, edits websites, or flags organization-level suppression.
4. **Contacts**: User views contacts, inspects normalized LinkedIn URLs, reviews duplicate warning flags (`duplicate_flag = 1`), and merges or approves distinct identities.
5. **Emails & Phones**: User inspects contact channels, viewing provenance tags (`ContactOut`, `Apollo`, etc.) and verified deliverability badges.
6. **Global Controls**: User can toggle the global pause switch with one click.

---

## Workflow 5: Email Verification via Reoon

**Purpose**: Verify deliverability via Reoon (`mode=power`) and enforce Stage 3 eligibility before draft generation.

```mermaid
flowchart TD
    A[User clicks 'Verify' in Local UI or API] --> B[Check email_verifications for address within 30 days]
    B --> C{Valid cached result exists?}
    C -->|Yes| D[Return cached status with expiry timestamp]
    C -->|No| E[Call Reoon API mode=power with REOON_API_KEY]
    E --> F[Parse Reoon status: safe, catch_all, role_account, invalid, unknown, disposable]
    F --> G[Insert record into email_verifications with 30-day expires_at]
    G --> H{Policy Classification}
    H -->|safe / catch-all / role_account| I[Automatically approved: Eligible for outreach drafting]
    H -->|invalid / unknown / disposable| K[Suppressed: Blocked from outreach; reversible via review]
    I --> L[Write audit_log: email_verified]
    K --> L
```

**Confirmed Stage 3 Email Classification Policy**:

| Reoon classification | Future Tandora handling |
|---|---|
| safe | Automatically approved |
| catch-all | Automatically approved; treated as safe |
| role_account | Automatically approved; treated as safe |
| invalid | Suppressed |
| unknown | Suppressed |
| disposable | Suppressed |

**Policy Rules**:
1. **Distinguish Failures**: Technical API failures and network timeouts must remain distinguishable from genuine Reoon `unknown` deliverability results.
2. **Approval Gate Separation**: Deliverability verification approval does NOT authorize email sending. The existing requirement for explicit manual approval of every outbound email draft remains unchanged.
3. **Reversible Suppression**: Suppression of invalid, unknown, or disposable addresses must remain reversible through an explicit manual review process in the UI.

**Steps**:
1. User triggers verification for an email address in the Local UI or via API `POST /api/v1/emails/{id}/verify`.
2. Backend checks `email_verifications` for a cached result from the last 30 days. If found, returns cache immediately.
3. If uncached, backend calls the Reoon API (`https://emailverifier.reoon.com/api/v1/verify?email=...&key=...&mode=power`).
4. Reoon returns deliverability classification and credits used.
5. Backend stores result in `email_verifications`.
6. Routing:
   - `safe`, `catch-all`, `role_account`: automatically approved and eligible for AI draft generation.
   - `invalid`, `unknown`, `disposable`: suppressed and held from outreach, reversible via manual review.
7. Event recorded in `audit_log`.

---

## Workflow 6: Generate AI Outreach Drafts

**Purpose**: Generate personalized email drafts with full version history using Gemini or local Ollama.

**Steps**:
1. User navigates to Outreach Thread in Local UI and clicks **"Generate AI Draft"**.
2. Backend verifies that the thread's `selected_email_address_id` is eligible via `is_address_usable()` (`safe`, `catch-all`, or `role_account`, unexpired and unsuppressed).
3. Backend checks that contact and organization are not suppressed.
4. Backend retrieves context:
   - Organization name, description, website.
   - Opportunity title, description, and requirements.
   - Contact name, roles, headline, notes.
   - Associated LinkedIn post text (if captured from a post).
5. Backend formats prompt template and calls configured provider (Gemini or Ollama).
6. Backend parses structured output into subject and body, validating absence of placeholders (`[COMPANY]`, `{{...}}`).
7. Backend inserts a new row in `drafts` with an incremented version number (`version = N+1`).
8. Local UI displays the newly generated draft alongside version history and diffs.

---

## Workflow 7: Review, Edit & Approve Draft with 6-Part SHA-256 Content Hash

**Purpose**: Guarantee that an email can only be sent if its content and locked recipient are bit-for-bit identical to what the user explicitly approved, while preserving historical approval records.

```mermaid
flowchart TD
    A[User reviews draft in Local UI] --> B{User edits draft text?}
    B -->|Yes| C[PUT /api/v1/drafts/id: Insert vN+1 with is_edited = 1 & invalidate prior active approvals]
    B -->|No| D[Keep current latest draft version]
    C --> E[User reviews latest version]
    D --> E
    E --> F[User clicks 'Approve Draft']
    F --> G[POST /api/v1/drafts/id/approve]
    G --> H[Compute 6-part SHA-256 hash over selected_email_address_id + address + subject + normalized body + draft_id + version]
    H --> I[Mark prior active sequence approval invalidated & insert active record into approvals]
    I --> J[Initial draft: outreach_threads status = 'approved' / Follow-up: thread keeps 'sent']
    J --> K[Write audit_log: draft_approved]
```

**Steps**:
1. User reviews the latest draft in the Local UI.
2. If user modifies subject or body (or regenerates):
   - Backend creates a new row in `drafts` (`vN+1`) and marks any active approval in that sequence `'invalidated'` (preserving historical rows; blocked if sequence has active/uncertain/accepted live sends, live `outreach_events`, or in-flight/unknown dry-run sends).
3. When satisfied, user clicks **"Approve Draft"**.
4. Backend calculates the 6-part SHA-256 hash:
   $$\text{approved\_content\_hash} = \text{SHA256}\Big(\text{str(selected\_email\_address\_id)} + \text{"\textbackslash n"} + \text{address.strip().lower()} + \text{"\textbackslash n"} + \text{subject.strip()} + \text{"\textbackslash n"} + \text{normalize\_newlines(body).strip()} + \text{"\textbackslash n"} + \text{str(draft\_id)} + \text{"\textbackslash n"} + \text{str(version)}\Big)$$
5. Backend inserts an `active` approval record in `approvals` storing `selected_email_address_id`, `draft_type`, `followup_number`, the hash, and exact content snapshots.
6. Initial approvals transition `outreach_threads.status` to `approved`; follow-up approvals preserve `outreach_threads.status = 'sent'` while displaying per-sequence status badges.

---

## Workflow 8: Send Approved Email via Persistent Send Attempt Lifecycle

**Purpose**: Deliver email safely with zero risk of duplicate delivery, enforcing all 10 pre-send checks, dispatch-aware quota accounting, dry-run isolation, and persistent state machine tracking.

**10 Mandatory Pre-Send Checks**:
1. Active approval exists for the exact current `draft_id`, `outreach_thread_id`, and latest version in sequence.
2. Global pause toggle is disabled (`app_config.sending_paused == 'false'`).
3. Daily quota for active `dry_run` mode (`0` or `1`) is below `daily_sending_limit` (`1..20`, default `20`).
4. Contact and associated companies are not suppressed (`suppressed == 0`).
5. Selected email address is not suppressed (`email_addresses.suppressed == 0`) and has zero hard `Bounce` rows.
6. Email address passes `is_address_usable()` (`safe`, `catch-all`, or `role_account`, unexpired).
7. Recipient `selected_email_address_id` matches `thread.selected_email_address_id`, belongs to `thread.contact_id`, and matches `approval.selected_email_address_id` and normalized `approval.recipient_address`.
8. Zero live `outreach_events` exist for this thread sequence, and zero conflicting `send_attempts` exist in the active mode.
9. Outreach thread is eligible (`approved` for initial, `sent` for follow-up; not `sending`, `suppressed`, `replied`, `bounced`, or `closed`).
10. Exact snapshot equality (`subject_snapshot == draft.subject`, `body_snapshot == draft.body`) and recalculated 6-part SHA-256 hash matches `approvals.approved_content_hash`.

**Steps**:
1. Dispatch triggered manually in UI or via API (`POST /api/v1/drafts/{draft_id}/send`, optional `Idempotency-Key`).
2. Auxiliary per-thread mutex acquired (`_draft_lock_registry.lock(thread_id)`), never held across external provider dispatch.
3. Phase 1A (`BEGIN IMMEDIATE` with `PRAGMA busy_timeout=5000` and bounded lock-contention handling): execute all 10 checks, verify dispatch-aware daily quota, generate pure 64-char SHA-256 `idempotency_key`, insert `send_attempts` (`status = 'pending'`, `dispatch_started = 0`, `delivery_outcome = NULL`, `lease_token`), and **COMMIT**.
4. Validate provider configuration (`provider.validate_configuration()`) and `EmailMessage` headers; any pre-dispatch failure updates `status = 'failed'`, `delivery_outcome = 'failed'`, `dispatch_started = 0` (releasing quota slot) without invoking `provider.send()`.
5. Phase 1B (`BEGIN IMMEDIATE`): commit `status = 'sending'`, `dispatch_started = 1`, `started_at = now` (and `outreach_threads.status = 'sending'` for live initial sends only).
6. **Mode Execution**:
   - *If `DRY_RUN = true`*: `DryRunEmailProvider` simulates delivery with `dry_run = 1`; **never** creates `outreach_events` and **never** mutates `outreach_threads.status`.
   - *If `DRY_RUN = false` and `ALLOW_LIVE_SENDING = true`*: configured authorized `EmailDeliveryProvider` dispatches message (Zoho Free SMTP is unsupported and rejected in Stage 5; zero automatic provider fallback).
7. **Phase 2 CAS Outcome Handling** (fenced on `status = 'sending' AND lease_token = :token`):
   - *Accepted*: Update `status = 'accepted'`, `delivery_outcome = 'accepted'`, record `message_id`. If `dry_run = 0`, insert `outreach_events` and transition live initial thread to `'sent'` (follow-up threads remain `'sent'`). Note: provider acceptance does not prove inbox delivery.
   - *Definitive Rejection (`PermanentDeliveryError`)*: Update `status = 'failed'`, `delivery_outcome = 'failed'`, record sanitized error; restore live initial thread to `'approved'`. Slot remains consumed (`dispatch_started = 1`); explicit manual retry only.
   - *Timeout / Indeterminate Error*: Update `status = 'unknown'`, `delivery_outcome = 'unknown'`. Return `409 Conflict` (`reconciliation_required=true`). **NEVER auto-resend**; require explicit operator reconciliation (`accepted` or `failed`) with duplicate-send risk clearly communicated.

---

## Workflow 9: Monitor Replies, Bounces & Auto-Suppress

**Purpose**: Continuously inspect Zoho inbox via IMAP to correlate replies, auto-suppress follow-ups, and flag hard bounces.

**Steps** (Runs every 15 minutes via APScheduler or manual UI trigger):
1. Poller connects to Zoho IMAP over SSL (port 993).
2. Fetches unread messages in `INBOX` and delivery status failure folders.
3. For each message:
   - **Reply Matching**: Inspects `In-Reply-To` and `References` headers. If matching a sent `outreach_events.message_id`:
     - Inserts record into `replies`.
     - Updates `outreach_threads.status = 'replied'`.
     - Updates all pending `followup_schedules` for this thread to `status = 'suppressed'`, `suppressed_reason = 'reply_received'`.
     - Writes `reply_received` and `followup_suppressed` entries to `audit_log`.
   - **Bounce Detection**: If message is a DSN / bounce report:
     - Extracts bounced email address.
     - Inserts record into `bounces` table (`bounce_type = 'hard'`).
     - Updates `email_addresses.suppressed = 1`, `suppressed_reason = 'hard_bounce'`.
     - Cancels all pending follow-ups for that address.
4. Marks processed IMAP messages as seen.

---

## Workflow 10: Follow-up Scheduling & Startup Recovery

**Purpose**: Execute scheduled follow-ups reliably across laptop reboots without duplicate dispatches.

**Steps**:
1. When initial email is sent, records are inserted into `followup_schedules` with:
   - Follow-up 1: `scheduled_date = today + 3 days`
   - Follow-up 2: `scheduled_date = today + 7 days`
   - Follow-up 3: `scheduled_date = today + 14 days`
2. **On Application Startup (Recovery Routine)**:
   - Query SQLite for `followup_schedules` where `scheduled_date <= today` and `status = 'pending'`.
   - For each due task:
     - Verify parent thread status is still `sent` (not `replied`, `bounced`, or `suppressed`).
     - Check if follow-up draft has been generated; if not, trigger LLM generation (`status = 'draft_ready'`).
     - Local UI alerts user that follow-up draft is ready for review.
3. User reviews and approves follow-up draft (calculating its new SHA-256 approval hash).
4. Once approved, the follow-up executes via Workflow 8 (Persistent Send Attempt Lifecycle).

---

## Workflow 11: Multi-Level Suppression

**Purpose**: Comply with opt-out requests and prevent unwanted outreach at the person, address, or organization level.

**Steps**:
1. User navigates to Suppression view in Local UI or receives an opt-out request.
2. User selects suppression target:
   - **Contact-Level**: `contacts.suppressed = 1`. Blocks outreach across all opportunities for that person.
   - **Address-Level**: `email_addresses.suppressed = 1`. Blocks sending to that specific email.
   - **Organization-Level**: `companies.suppressed = 1`. Blocks outreach to any employee at that company.
3. Backend immediately updates all associated active `followup_schedules` to `status = 'cancelled'`.
4. Backend writes `suppression_added` entry to `audit_log`.
5. Any subsequent draft generation or send attempt targeting a suppressed entity is blocked automatically.

---

## Workflow 12: Manual Google Sheets Synchronization

**Purpose**: Synchronize local SQLite data bidirectionally with a Google Sheets spreadsheet on demand.

**Steps**:
1. User clicks **"Sync with Google Sheets"** in Local UI.
2. Backend reads `sheets_sync_state` for each entity type.
3. Backend queries Google Sheets API v4 using service account credentials.
4. Records are matched using stable UUID `external_id`:
   - New in Sheets $\rightarrow$ inserted into SQLite.
   - New in SQLite $\rightarrow$ appended to Sheets.
   - Modified in Sheets only $\rightarrow$ updated in SQLite.
   - Modified in SQLite only $\rightarrow$ updated in Sheets.
   - Modified in both since last sync $\rightarrow$ staged as a **Conflict** in Local UI.
5. If conflicts exist, Local UI displays side-by-side diffs allowing user to select which version wins (`POST /api/v1/sync/resolve-conflict`).
6. Update `last_sync_at` and `last_sync_checksum` in `sheets_sync_state`.
7. Write `sync_completed` to `audit_log`.
