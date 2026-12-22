# Tandora

**A personal prospecting CRM that turns one-click captures into verified, AI-drafted outreach that you approve.**

> **Status: in progress.** Capture, de-duplication, email verification and AI drafts work, with 237 automated tests. Approval and sending (stage 5) are being built. Inbox tracking, scheduled follow-ups and Google Sheets sync come after that. This README describes only what is built, and marks the rest as planned.

## The problem

Doing outreach properly takes one person a lot of time. You find a prospect on LinkedIn, copy their details somewhere, hunt for an email, check it won't bounce, read their profile, write something personal and then remember to follow up. That's about 10 minutes per person before you've sent anything, so most people send fewer emails or send generic ones.

## What Tandora does

```
Capture  →  De-duplicate  →  Verify email  →  AI draft  →  You review
(1 click)    (automatic)      (automatic)      (automatic)   (≈1 min)
```

| Step | What happens | Status |
| :--- | :--- | :--- |
| **Capture** | A Chrome extension saves a prospect from a LinkedIn profile, a LinkedIn post, a company page or a job board in one click, keeping where each detail came from | ✅ Working |
| **De-duplicate** | Matches people by LinkedIn URL and email. A possible duplicate (same name, same company) is flagged for you to check, never merged silently | ✅ Working |
| **Verify** | Checks every email address before you can use it, and caches results for 30 days to save credits. Bad addresses are suppressed automatically | ✅ Working |
| **Draft** | Gemini (or a local Ollama model, for free) writes a personalised draft from the prospect's context. Every version is kept | ✅ Working |
| **Approve and send** | You approve the exact text. It's fingerprinted, so a draft that changes after approval can't be sent. Daily limit (max 20) and a global pause switch | 🛠️ Being built |
| **Track and follow up** | Replies and bounces read from the inbox. Follow-ups on days 3, 7 and 14 stop when someone replies, and pick up again after a restart | 📋 Planned |
| **Sheets sync** | Two-way sync with Google Sheets, with conflict detection | 📋 Planned |

## Who it's for

- **Freelancers and small agencies** finding clients for automation, cloud or AI services.
- **Job seekers** reaching hiring managers directly instead of only applying through job boards.

It runs on your own laptop (`127.0.0.1` only), so your prospect list never sits on someone else's server.

## Estimated impact

> **Estimate, not a measured client result.** Researching and writing one personalised email by hand takes about 10 minutes. Reviewing a Tandora draft takes about 1 minute. At 20 emails a day, that's **about 3 hours a day back**.

## Built to be safe with your reputation

- **Nothing is sent without your approval**, and approval is tied to the exact text you saw.
- **Daily send cap and pause switch**, so a bug or a bad list can't burn your email domain (stage 5, being built).
- **Suppression lists** for people, email addresses or whole companies who shouldn't be contacted.
- **The extension authenticates to the app** with a shared secret, compared in constant time.
- **No secrets in the code.** Everything comes from `.env`, which git ignores.

## Run it locally (Windows 11)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e backend[dev]
copy backend\.env.example backend\.env   # then fill in your keys
cd backend
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Open <http://127.0.0.1:8000>. To install the extension, go to `chrome://extensions`, turn on **Developer mode**, click **Load unpacked** and choose the `extension/` folder.

Run the tests with `cd backend` and then `pytest -v`.

## Under the hood

Python 3.12 · FastAPI · SQLite (SQLAlchemy 2 + Alembic) · Jinja2 web interface · Chrome extension (Manifest V3) · Gemini / Ollama · Reoon email verification · Zoho SMTP/IMAP (planned) · Google Sheets API (planned)

The design docs are in [`docs/`](docs/): [architecture](docs/ARCHITECTURE.md), [database schema](docs/DATABASE_SCHEMA.md), [workflows](docs/WORKFLOWS.md), [security](docs/SECURITY_AND_COMPLIANCE.md) and the [stage-by-stage roadmap](docs/IMPLEMENTATION_ROADMAP.md).

---

Built by [Abdulmuiz Sulaiman](https://github.com/Devzane), AI Automation Engineer. If you want something like this for your team, [email me](mailto:sulaimanabdulmuheez@gmail.com).
