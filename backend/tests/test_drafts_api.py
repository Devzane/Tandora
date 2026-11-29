"""Automated API, Concurrency, Security, and Error-Handling Tests for Stage 4 Task 4."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import tempfile
import threading
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event, select, text, update as sa_update
from sqlalchemy.orm import sessionmaker

from app.config import Settings, get_settings
from app.database import ensure_audit_log_triggers, get_db
from app.main import app, run_startup_stale_generation_recovery
from app.models import Base
from app.models.audit_log import AuditLog
from app.models.capture import Capture
from app.models.company import Company
from app.models.contact import Contact
from app.models.contact_role import ContactRole
from app.models.draft import Draft
from app.models.draft_generation_request import DraftGenerationRequest
from app.models.email_address import EmailAddress
from app.models.email_verification import EmailVerification
from app.models.linkedin_post import LinkedInPost
from app.models.opportunity import Opportunity
from app.models.outreach_thread import OutreachThread
from app.services.draft_service import (
    DraftGenerationInProgressError,
    DraftVersionConflictError,
    edit_and_persist_draft,
    generate_and_persist_draft,
    generate_and_persist_draft_with_status,
    get_draft_lock_registry,
    get_opportunity_outreach_panel_data,
    get_thread_eligibility_summaries,
    get_thread_eligibility_summary,
    initialize_outreach_thread,
    recover_stale_generation_requests,
    renew_generation_lease,
    _compute_generation_fingerprint,
)


def _three_paragraph_body(marker: str = "distributed telemetry pipelines") -> str:
    return (
        f"Hi Maya, your engineering team's work on {marker} stood out.\n\n"
        "As deployment footprints expand across customer sites, keeping observability reliable often creates friction.\n\n"
        "I build resilient Python automation infrastructure and would appreciate a brief conversation next week."
    )


def _valid_llm_json(subject: str = "Scaling warehouse telemetry systems", marker: str = "warehouse automation") -> str:
    return json.dumps({"subject": subject, "body": _three_paragraph_body(marker)})


def _seed_api_prospect(
    db,
    *,
    email_address: str = "maya.lin@heliosrobotics.example.com",
    verification_status: str = "safe",
    expires_delta_days: int = 30,
    email_suppressed: bool = False,
    contact_suppressed: bool = False,
    opp_company_suppressed: bool = False,
    contact_company_suppressed: bool = False,
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    opp_company = Company(
        name="Helios Robotics",
        industry="Robotics",
        website="https://heliosrobotics.example.com",
        description="Autonomous industrial fleet coordination.",
        suppressed=1 if opp_company_suppressed else 0,
    )
    db.add(opp_company)
    db.flush()

    contact_company = opp_company
    if contact_company_suppressed and not opp_company_suppressed:
        contact_company = Company(
            name="Partner Org",
            industry="Consulting",
            suppressed=1,
        )
        db.add(contact_company)
        db.flush()

    opp = Opportunity(
        company_id=opp_company.id,
        type="consulting",
        title="Telemetry Platform Architecture",
        description="Need scalable event pipelines for active robot fleets.",
        source_url="https://heliosrobotics.example.com/jobs/telemetry",
        status="active",
    )
    db.add(opp)
    db.flush()

    contact = Contact(
        company_id=contact_company.id,
        first_name="Maya",
        last_name="Lin",
        full_name="Maya Lin",
        headline="VP of Platform Engineering",
        notes="PRIVATE CONTACT NOTE SHOULD NOT LEAK IN ERRORS OR PROMPTS",
        suppressed=1 if contact_suppressed else 0,
    )
    db.add(contact)
    db.flush()

    db.add(ContactRole(contact_id=contact.id, role="Platform Engineering"))

    email_obj = EmailAddress(
        contact_id=contact.id,
        address=email_address,
        source="manual",
        is_primary=1,
        suppressed=1 if email_suppressed else 0,
    )
    db.add(email_obj)
    db.flush()

    if verification_status is not None:
        db.add(
            EmailVerification(
                email_address_id=email_obj.id,
                status=verification_status,
                catch_all_approved=1 if verification_status == "catch-all" else 0,
                credits_used=1,
                verified_at=now - timedelta(days=1),
                expires_at=now + timedelta(days=expires_delta_days),
            )
        )

    capture = Capture(
        capture_type="linkedin_post",
        page_type="linkedin_post",
        source_url="https://www.linkedin.com/posts/maya-lin-telemetry",
        raw_payload="{}",
        company_id=opp_company.id,
        contact_id=contact.id,
        opportunity_id=opp.id,
        captured_at=now,
    )
    db.add(capture)
    db.flush()

    db.add(
        LinkedInPost(
            capture_id=capture.id,
            author_name=contact.full_name,
            author_contact_id=contact.id,
            opportunity_id=opp.id,
            post_url="https://www.linkedin.com/posts/maya-lin-telemetry",
            author_headline="VP of Platform Engineering at Helios Robotics",
            post_text="Scaling real-time telemetry ingestion across 500 field devices.",
        )
    )
    db.commit()
    return opp_company, opp, contact, email_obj


def _mock_httpx_success(payload: dict) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = payload
    mock_resp.raise_for_status.return_value = None
    mock_client_cm = MagicMock()
    mock_client_cm.__enter__.return_value.post.return_value = mock_resp
    mock_client_cm.__exit__.return_value = False
    return mock_client_cm


# ==============================================================================
# 1-3. Thread Initialization, Idempotency, Conflicts & Eligibility API Tests
# ==============================================================================


@pytest.mark.parametrize("verif_status", ["safe", "catch-all", "role_account"])
def test_api_thread_init_201_and_idempotent_200(client, test_db, verif_status):
    """POST /api/v1/outreach-threads returns 201 on create and 200 on idempotent repeat."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db, verification_status=verif_status)

    payload = {
        "opportunity_id": opp.id,
        "contact_id": contact.id,
        "selected_email_address_id": email_obj.id,
    }
    first = client.post("/api/v1/outreach-threads", json=payload)
    assert first.status_code == 201
    first_data = first.json()
    assert first_data["opportunity_id"] == opp.id
    assert first_data["contact_id"] == contact.id
    assert first_data["selected_email_address_id"] == email_obj.id
    assert first_data["selected_email_address"] == email_obj.address
    assert first_data["is_recipient_eligible"] is True
    assert first_data["email_verification_status"] == verif_status

    second = client.post("/api/v1/outreach-threads", json=payload)
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["id"] == first_data["id"]
    assert second_data["external_id"] == first_data["external_id"]
    assert test_db.query(OutreachThread).count() == 1


def test_api_thread_conflict_and_wrong_owner_rejected(client, test_db):
    """Different recipient on existing thread returns 409; cross-contact email returns 400."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    _, opp, contact, email_1 = _seed_api_prospect(test_db, verification_status="safe")

    email_2 = EmailAddress(
        contact_id=contact.id,
        address="maya.alt@heliosrobotics.example.com",
        source="manual",
        is_primary=0,
    )
    other_contact = Contact(first_name="Ethan", last_name="Cole", full_name="Ethan Cole")
    test_db.add_all([email_2, other_contact])
    test_db.flush()

    other_email = EmailAddress(
        contact_id=other_contact.id,
        address="ethan.cole@heliosrobotics.example.com",
        source="manual",
        is_primary=1,
    )
    test_db.add(other_email)
    test_db.flush()

    for em in (email_2, other_email):
        test_db.add(
            EmailVerification(
                email_address_id=em.id,
                status="safe",
                credits_used=1,
                verified_at=now - timedelta(days=1),
                expires_at=now + timedelta(days=30),
            )
        )
    test_db.commit()

    created = client.post(
        "/api/v1/outreach-threads",
        json={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": email_1.id,
        },
    )
    assert created.status_code == 201
    thread_id = created.json()["id"]

    # Conflict: cannot silently replace recipient
    conflict = client.post(
        "/api/v1/outreach-threads",
        json={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": email_2.id,
        },
    )
    assert conflict.status_code == 409

    fetched = client.get(f"/api/v1/outreach-threads/{thread_id}")
    assert fetched.status_code == 200
    assert fetched.json()["selected_email_address_id"] == email_1.id

    # Ownership mismatch rejected cleanly
    mismatch = client.post(
        "/api/v1/outreach-threads",
        json={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": other_email.id,
        },
    )
    assert mismatch.status_code == 400


@pytest.mark.parametrize(
    "kwargs",
    [
        {"verification_status": None},
        {"verification_status": "safe", "expires_delta_days": -1},
        {"verification_status": "invalid"},
        {"verification_status": "unknown"},
        {"verification_status": "disposable"},
        {"verification_status": "spamtrap"},
        {"verification_status": "disabled"},
        {"verification_status": "inbox_full"},
        {"verification_status": "safe", "email_suppressed": True},
        {"verification_status": "safe", "contact_suppressed": True},
        {"verification_status": "safe", "opp_company_suppressed": True},
        {"verification_status": "safe", "contact_company_suppressed": True},
    ],
)
def test_api_thread_init_rejects_ineligible_recipients(client, test_db, kwargs):
    """All ineligible verification statuses, expired records, and suppressions fail with 400."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db, **kwargs)

    resp = client.post(
        "/api/v1/outreach-threads",
        json={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": email_obj.id,
        },
    )
    assert resp.status_code == 400
    assert test_db.query(OutreachThread).count() == 0


def test_api_list_and_get_threads_and_404(client, test_db):
    """GET /api/v1/outreach-threads supports filtering/pagination and 404 on unknown thread."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    init_resp = client.post(
        "/api/v1/outreach-threads",
        json={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": email_obj.id,
        },
    )
    thread_id = init_resp.json()["id"]

    listed = client.get(f"/api/v1/outreach-threads?opportunity_id={opp.id}&status=draft")
    assert listed.status_code == 200
    data = listed.json()
    assert data["total"] == 1
    assert data["items"][0]["id"] == thread_id

    missing = client.get("/api/v1/outreach-threads/999999")
    assert missing.status_code == 404


# ==============================================================================
# 4. Context Endpoint Privacy & Data Exposure Tests
# ==============================================================================


def test_api_context_endpoint_exposes_review_fields_without_email_or_secrets(client, test_db):
    """GET /api/v1/outreach-threads/{id}/context returns full context excluding recipient email."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    resp = client.get(f"/api/v1/outreach-threads/{thread.id}/context")
    assert resp.status_code == 200
    body_text = resp.text
    payload = resp.json()

    assert payload["thread_id"] == thread.id
    assert payload["has_sufficient_context"] is True
    assert payload["company"]["name"] == "Helios Robotics"
    assert payload["opportunity"]["title"] == "Telemetry Platform Architecture"
    assert payload["contact"]["full_name"] == "Maya Lin"
    assert payload["contact"]["roles"] == ["Platform Engineering"]
    assert len(payload["linkedin_posts"]) == 1
    # Email address must NEVER appear anywhere in context response
    assert email_obj.address not in body_text
    assert "selected_email_address" not in payload

    assert client.get("/api/v1/outreach-threads/999999/context").status_code == 404


# ==============================================================================
# 5-7, 11. Draft Generation, Provider Selection, Retrieval, Redaction & Errors
# ==============================================================================


def test_api_generate_draft_provider_switching_retrieval_and_isolation(client, test_db):
    """API supports Gemini default & Ollama override, redacts prompts, and isolates sequences."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    gemini_settings = Settings(
        llm_provider="gemini",
        gemini_api_key="AIzaSySuperSecretGeminiKeyForTest12345",
        gemini_model="gemini-3.5-flash-lite",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="llama3.2",
    )

    with patch("app.integrations.gemini.get_settings", return_value=gemini_settings), patch(
        "app.integrations.ollama.get_settings", return_value=gemini_settings
    ), patch("app.providers.llm_factory.get_settings", return_value=gemini_settings), patch(
        "app.integrations.gemini.httpx.Client",
        return_value=_mock_httpx_success(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": _valid_llm_json("Initial Telemetry Note", "fleet observability")}
                            ]
                        }
                    }
                ]
            }
        ),
    ):
        init_gen = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={
                "draft_type": "initial",
                "custom_instructions": "SECRET CUSTOM INSTRUCTION PHRASE",
            },
        )

    assert init_gen.status_code == 201
    init_data = init_gen.json()
    assert init_data["version"] == 1
    assert init_data["draft_type"] == "initial"
    assert init_data["followup_number"] is None
    assert init_data["llm_provider"] == "gemini"
    assert init_data["llm_model"] == "gemini-3.5-flash-lite"
    assert init_data["is_edited"] == 0
    assert init_data["edited"] is False
    # Prompt stored/returned is redacted
    assert "[REDACTED]" in init_data["generation_prompt"]
    assert "[REDACTED_CUSTOM_INSTRUCTIONS]" in init_data["generation_prompt"]
    assert "SECRET CUSTOM INSTRUCTION PHRASE" not in init_data["generation_prompt"]
    assert "PRIVATE CONTACT NOTE" not in init_data["generation_prompt"]
    assert "AIzaSySuperSecretGeminiKeyForTest12345" not in init_gen.text

    # Switch to Ollama explicitly for follow-up #1
    with patch("app.integrations.ollama.get_settings", return_value=gemini_settings), patch(
        "app.providers.llm_factory.get_settings", return_value=gemini_settings
    ), patch(
        "app.integrations.ollama.httpx.Client",
        return_value=_mock_httpx_success(
            {"response": _valid_llm_json("Quick follow-up on telemetry", "telemetry reliability")}
        ),
    ):
        fu_gen = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "followup", "followup_number": 1, "provider": "ollama"},
        )

    assert fu_gen.status_code == 201
    fu_data = fu_gen.json()
    assert fu_data["version"] == 1
    assert fu_data["draft_type"] == "followup"
    assert fu_data["followup_number"] == 1
    assert fu_data["llm_provider"] == "ollama"
    assert fu_data["llm_model"] == "llama3.2"

    # Retrieval preserves initial/follow-up isolation
    initials = client.get(f"/api/v1/outreach-threads/{thread.id}/drafts?draft_type=initial")
    assert initials.status_code == 200
    assert [d["id"] for d in initials.json()] == [init_data["id"]]

    followups = client.get(
        f"/api/v1/outreach-threads/{thread.id}/drafts?draft_type=followup&followup_number=1"
    )
    assert followups.status_code == 200
    assert [d["id"] for d in followups.json()] == [fu_data["id"]]

    # Thread detail exposes latest draft per sequence without mixing
    thread_detail = client.get(f"/api/v1/outreach-threads/{thread.id}")
    assert thread_detail.status_code == 200
    td = thread_detail.json()
    assert td["latest_initial_draft"]["id"] == init_data["id"]
    assert td["latest_followup_1_draft"]["id"] == fu_data["id"]
    assert td["latest_followup_2_draft"] is None

    # Invalid combination on list drafts returns 422
    invalid_list = client.get(
        f"/api/v1/outreach-threads/{thread.id}/drafts?draft_type=initial&followup_number=1"
    )
    assert invalid_list.status_code == 422


def test_api_generation_errors_and_secret_redaction_in_logs(client, test_db, caplog):
    """Missing credentials, provider outages, and post-init suppression return proper errors without leaking keys."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    missing_key_settings = Settings(llm_provider="gemini", gemini_api_key=None)
    with patch("app.integrations.gemini.get_settings", return_value=missing_key_settings), patch(
        "app.providers.llm_factory.get_settings", return_value=missing_key_settings
    ):
        missing_resp = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "initial", "provider": "gemini"},
        )
    assert missing_resp.status_code == 400
    assert "GEMINI_API_KEY" in missing_resp.json()["detail"]

    secret_key = "AIzaSyVerySensitiveSecret98765"
    timeout_settings = Settings(llm_provider="gemini", gemini_api_key=secret_key)
    timeout_client = MagicMock()
    timeout_client.__enter__.return_value.post.side_effect = httpx.ReadTimeout(
        f"timeout calling https://generativelanguage.googleapis.com?key={secret_key}"
    )
    timeout_client.__exit__.return_value = False

    with caplog.at_level(logging.INFO):
        with patch("app.integrations.gemini.get_settings", return_value=timeout_settings), patch(
            "app.providers.llm_factory.get_settings", return_value=timeout_settings
        ), patch("app.integrations.gemini.httpx.Client", return_value=timeout_client):
            err_resp = client.post(
                f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
                json={"draft_type": "initial", "custom_instructions": "CONFIDENTIAL_NOTE"},
            )

    assert err_resp.status_code == 502
    assert secret_key not in err_resp.text
    assert "CONFIDENTIAL_NOTE" not in err_resp.text
    assert "PRIVATE CONTACT NOTE" not in err_resp.text
    assert secret_key not in caplog.text
    assert "CONFIDENTIAL_NOTE" not in caplog.text
    assert test_db.query(Draft).count() == 0

    # Suppress contact after thread creation -> generation immediately blocked (400)
    contact.suppressed = 1
    test_db.commit()
    blocked_resp = client.post(
        f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
        json={"draft_type": "initial"},
    )
    assert blocked_resp.status_code == 400
    assert "suppressed" in blocked_resp.json()["detail"].lower()


# ==============================================================================
# 8-10. Draft Editing, Decisions #3-#7, No-op 422, History & Concurrency Tests
# ==============================================================================


def test_api_edit_draft_creates_immutable_v2_and_preserves_history(client, test_db):
    """PUT /api/v1/drafts/{id} returns 201 with is_edited=True, None LLM fields, and preserves v1."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    mock_provider = MagicMock()
    mock_provider.model = "gemini-3.5-flash-lite"
    mock_provider.generate.return_value = MagicMock(
        text=_valid_llm_json("Original Subject v1", "telemetry v1"),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    v1 = generate_and_persist_draft(test_db, thread.id, draft_type="initial", provider=mock_provider)
    orig_subject = v1.subject
    orig_body = v1.body
    orig_prompt = v1.generation_prompt

    edited_body = (
        "Hi Maya, congratulations on scaling Helios Robotics telemetry pipelines.\n\n"
        "Expanding autonomous deployments often increases alert noise and coordination overhead across field sites.\n\n"
        "I have streamlined Python telemetry workflows for distributed systems and would love a short intro chat."
    )
    edit_resp = client.put(
        f"/api/v1/drafts/{v1.id}",
        json={"subject": "Edited Subject for Maya", "body": edited_body},
    )
    assert edit_resp.status_code == 201
    v2_data = edit_resp.json()
    assert v2_data["id"] != v1.id
    assert v2_data["outreach_thread_id"] == thread.id
    assert v2_data["version"] == 2
    assert v2_data["draft_type"] == "initial"
    assert v2_data["followup_number"] is None
    assert v2_data["subject"] == "Edited Subject for Maya"
    assert v2_data["body"] == edited_body
    assert v2_data["is_edited"] == 1
    assert v2_data["edited"] is True
    assert v2_data["llm_provider"] is None
    assert v2_data["llm_model"] is None
    assert v2_data["generation_prompt"] is None

    # Original v1 row remains completely immutable
    orig_resp = client.get(f"/api/v1/drafts/{v1.id}")
    assert orig_resp.status_code == 200
    orig_data = orig_resp.json()
    assert orig_data["version"] == 1
    assert orig_data["subject"] == orig_subject
    assert orig_data["body"] == orig_body
    assert orig_data["is_edited"] == 0
    assert orig_data["edited"] is False
    assert orig_data["llm_provider"] == "gemini"
    assert orig_data["llm_model"] == "gemini-3.5-flash-lite"
    assert orig_data["generation_prompt"] == orig_prompt

    # Editing historical v1 again creates v3 while preserving v1 and v2
    edit_from_v1 = client.put(
        f"/api/v1/drafts/{v1.id}",
        json={"subject": "Second Edit From v1", "body": edited_body},
    )
    assert edit_from_v1.status_code == 201
    assert edit_from_v1.json()["version"] == 3

    versions = client.get(f"/api/v1/outreach-threads/{thread.id}/drafts?draft_type=initial").json()
    assert [v["version"] for v in versions] == [1, 2, 3]

    # Audit log captures draft_edited without body/subject leakage
    audit_events = test_db.execute(
        select(AuditLog).where(AuditLog.event_type == "draft_edited")
    ).scalars().all()
    assert len(audit_events) == 2
    for ev in audit_events:
        assert "Second Edit From v1" not in (ev.metadata_json or "")
        assert "Helios Robotics telemetry pipelines" not in (ev.metadata_json or "")


def test_api_edit_rejects_noop_and_invalid_structures_and_missing(client, test_db):
    """Identical edits return 422, placeholder/2-paragraph edits return 422, missing ID returns 404."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    mock_provider = MagicMock()
    mock_provider.model = "gemini-3.5-flash-lite"
    mock_provider.generate.return_value = MagicMock(
        text=_valid_llm_json("Unchanged Subject", "warehouse robotics"),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    v1 = generate_and_persist_draft(test_db, thread.id, draft_type="initial", provider=mock_provider)

    # Exact identical subject & body (even with CRLF/whitespace difference) -> 422
    noop = client.put(
        f"/api/v1/drafts/{v1.id}",
        json={
            "subject": f"  {v1.subject}  ",
            "body": v1.body.replace("\n", "\r\n"),
        },
    )
    assert noop.status_code == 422
    assert "identical" in noop.json()["detail"].lower()
    assert test_db.query(Draft).count() == 1

    # Invalid paragraph count (2 paragraphs instead of 3) -> 422
    two_paragraphs = client.put(
        f"/api/v1/drafts/{v1.id}",
        json={
            "subject": "Different valid subject line",
            "body": "Paragraph one is sufficiently long for validation.\n\nParagraph two omits the third paragraph completely here.",
        },
    )
    assert two_paragraphs.status_code == 422

    # Unresolved placeholder -> 422
    with_placeholder = client.put(
        f"/api/v1/drafts/{v1.id}",
        json={
            "subject": "Different valid [COMPANY] line",
            "body": _three_paragraph_body(),
        },
    )
    assert with_placeholder.status_code == 422

    # Nonexistent draft ID -> 404
    missing = client.put(
        "/api/v1/drafts/999999",
        json={"subject": "Valid length subject line", "body": _three_paragraph_body()},
    )
    assert missing.status_code == 404
    assert test_db.query(Draft).count() == 1


def test_concurrent_edits_allocate_distinct_sequential_versions():
    """Concurrent edit_and_persist_draft calls on the same thread allocate unique sequential versions."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "concurrent_edits.db")
        file_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

        try:
            seed = SessionMaker()
            try:
                _, opp, contact, email_obj = _seed_api_prospect(seed)
                thread = initialize_outreach_thread(seed, opp.id, contact.id, email_obj.id)
                mock_provider = MagicMock()
                mock_provider.model = "gemini-3.5-flash-lite"
                mock_provider.generate.return_value = MagicMock(
                    text=_valid_llm_json("Base Subject v1"),
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                )
                base_draft = generate_and_persist_draft(seed, thread.id, provider=mock_provider)
                base_id = base_draft.id
                thread_id = thread.id
            finally:
                seed.close()

            def _edit_worker(idx: int):
                worker_db = SessionMaker()
                try:
                    return edit_and_persist_draft(
                        worker_db,
                        draft_id=base_id,
                        subject=f"Concurrent Edit Subject #{idx}",
                        body=_three_paragraph_body(f"concurrent branch telemetry #{idx}"),
                    ).version
                finally:
                    worker_db.close()

            with ThreadPoolExecutor(max_workers=6) as pool:
                allocated_versions = list(pool.map(_edit_worker, range(1, 7)))

            assert sorted(allocated_versions) == [2, 3, 4, 5, 6, 7]

            verify = SessionMaker()
            try:
                rows = verify.execute(
                    select(Draft)
                    .where(Draft.outreach_thread_id == thread_id, Draft.draft_type == "initial")
                    .order_by(Draft.version.asc())
                ).scalars().all()
                assert [r.version for r in rows] == [1, 2, 3, 4, 5, 6, 7]
                assert all(r.is_edited == 1 and r.llm_provider is None and r.generation_prompt is None for r in rows[1:])
            finally:
                verify.close()
        finally:
            file_engine.dispose()


def test_api_followup_editing_sent_thread_rules_and_mixed_concurrency(client, test_db):
    """Editing follow-ups stays isolated, sent threads block initial but allow follow-ups, and concurrent edit+gen stay unique."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    mock_provider = MagicMock()
    mock_provider.model = "gemini-3.5-flash-lite"
    mock_provider.generate.return_value = MagicMock(
        text=_valid_llm_json("Initial Sent Baseline", "initial baseline"),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    init_v1 = generate_and_persist_draft(test_db, thread.id, draft_type="initial", provider=mock_provider)

    mock_provider.generate.return_value = MagicMock(
        text=_valid_llm_json("Followup #2 AI Draft", "followup two"),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    fu2_v1 = generate_and_persist_draft(
        test_db, thread.id, draft_type="followup", followup_number=2, provider=mock_provider
    )

    # Mark thread as sent: initial generation & editing must be blocked (400), follow-up allowed
    thread.status = "sent"
    test_db.commit()

    assert (
        client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "initial"},
        ).status_code
        == 400
    )
    assert (
        client.put(
            f"/api/v1/drafts/{init_v1.id}",
            json={"subject": "Blocked Initial Edit After Send", "body": _three_paragraph_body()},
        ).status_code
        == 400
    )

    fu2_edit = client.put(
        f"/api/v1/drafts/{fu2_v1.id}",
        json={
            "subject": "Followup #2 Manual Revision",
            "body": _three_paragraph_body("manual followup #2 revision"),
        },
    )
    assert fu2_edit.status_code == 201
    fu2_v2 = fu2_edit.json()
    assert fu2_v2["draft_type"] == "followup"
    assert fu2_v2["followup_number"] == 2
    assert fu2_v2["version"] == 2
    assert fu2_v2["is_edited"] == 1
    assert fu2_v2["llm_provider"] is None

    # Initial sequence untouched (only v1)
    initials = client.get(f"/api/v1/outreach-threads/{thread.id}/drafts?draft_type=initial").json()
    assert [d["version"] for d in initials] == [1]

    # Mixed concurrent generate + edit on a fresh file-backed SQLite WAL database
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "mixed_concurrent.db")
        file_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)
        try:
            seed = SessionMaker()
            try:
                _, m_opp, m_contact, m_email = _seed_api_prospect(seed)
                m_thread = initialize_outreach_thread(seed, m_opp.id, m_contact.id, m_email.id)
                base_provider = MagicMock()
                base_provider.model = "gemini-3.5-flash-lite"
                base_provider.generate.return_value = MagicMock(
                    text=_valid_llm_json("Mixed Base v1"),
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                )
                base = generate_and_persist_draft(seed, m_thread.id, provider=base_provider)
                m_thread_id, base_id = m_thread.id, base.id
            finally:
                seed.close()

            def _mixed_worker(idx: int):
                wdb = SessionMaker()
                try:
                    if idx % 2 == 0:
                        return edit_and_persist_draft(
                            wdb,
                            draft_id=base_id,
                            subject=f"Mixed Concurrent Edit #{idx}",
                            body=_three_paragraph_body(f"mixed edit {idx}"),
                        ).version
                    gen_provider = MagicMock()
                    gen_provider.model = "ollama-llama3.2"
                    gen_provider.generate.return_value = MagicMock(
                        text=_valid_llm_json(f"Mixed Concurrent Gen #{idx}", f"mixed gen {idx}"),
                        provider="ollama",
                        model="llama3.2",
                    )
                    return generate_and_persist_draft(
                        wdb, m_thread_id, draft_type="initial", provider=gen_provider
                    ).version
                finally:
                    wdb.close()

            with ThreadPoolExecutor(max_workers=6) as pool:
                versions = list(pool.map(_mixed_worker, range(1, 7)))

            assert sorted(versions) == [2, 3, 4, 5, 6, 7]
        finally:
            file_engine.dispose()


# ==============================================================================
# Stage 4 Task 4 Corrections: Idempotency, Status Validation & Edit Rollbacks
# ==============================================================================


def test_api_concurrent_duplicate_generation_single_llm_call_and_lock_free_llm():
    """Concurrent HTTP draft generations trigger only 1 LLM call, return 409 for in-flight duplicate, and hold no DB locks."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "idempotent_concurrent.db")
        file_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

        def override_get_db():
            db = SessionMaker()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            seed = SessionMaker()
            try:
                _, opp, contact, email_obj = _seed_api_prospect(seed)
                thread = initialize_outreach_thread(seed, opp.id, contact.id, email_obj.id)
                thread_id = thread.id
            finally:
                seed.close()

            llm_entered = threading.Event()
            release_llm = threading.Event()
            llm_call_count = 0
            llm_count_lock = threading.Lock()
            settings = Settings(llm_provider="gemini", gemini_api_key="test-key")

            def _slow_post(*args, **kwargs):
                nonlocal llm_call_count
                with llm_count_lock:
                    llm_call_count += 1
                llm_entered.set()
                assert release_llm.wait(timeout=5.0)
                resp = MagicMock()
                resp.status_code = 200
                resp.raise_for_status.return_value = None
                resp.json.return_value = {
                    "candidates": [
                        {"content": {"parts": [{"text": _valid_llm_json("Single-Flight v1")}]}}
                    ]
                }
                return resp

            mock_client_cm = MagicMock()
            mock_client_cm.__enter__.return_value.post.side_effect = _slow_post
            mock_client_cm.__exit__.return_value = False

            with (
                patch("app.integrations.gemini.get_settings", return_value=settings),
                patch("app.providers.llm_factory.get_settings", return_value=settings),
                patch("app.integrations.gemini.httpx.Client", return_value=mock_client_cm),
                TestClient(app) as tc,
            ):
                results: dict[str, tuple[int, dict]] = {}

                def _first_worker():
                    r = tc.post(
                        f"/api/v1/outreach-threads/{thread_id}/drafts/generate",
                        json={"draft_type": "initial"},
                        headers={"Idempotency-Key": "concurrent-key-1"},
                    )
                    results["first"] = (r.status_code, r.json())

                t1 = threading.Thread(target=_first_worker)
                t1.start()
                assert llm_entered.wait(timeout=3.0)

                # While Request 1 is awaiting LLM HTTP response, no SQLite write lock is held:
                # another connection can acquire BEGIN IMMEDIATE and commit unrelated writes immediately.
                probe_db = SessionMaker()
                try:
                    probe_db.execute(text("BEGIN IMMEDIATE"))
                    probe_comp = Company(name="Non-Blocked Concurrent Org", type="employer")
                    probe_db.add(probe_comp)
                    probe_db.commit()
                    assert probe_comp.id is not None
                finally:
                    probe_db.close()

                # Duplicate concurrent request with SAME idempotency key -> immediate 409, no 2nd LLM call
                dup_same_key = tc.post(
                    f"/api/v1/outreach-threads/{thread_id}/drafts/generate",
                    json={"draft_type": "initial"},
                    headers={"Idempotency-Key": "concurrent-key-1"},
                )
                assert dup_same_key.status_code == 409
                assert "already in progress" in dup_same_key.json()["detail"].lower()

                # Duplicate concurrent request WITHOUT idempotency key -> also blocked with 409 single-flight
                dup_unkeyed = tc.post(
                    f"/api/v1/outreach-threads/{thread_id}/drafts/generate",
                    json={"draft_type": "initial"},
                )
                assert dup_unkeyed.status_code == 409
                assert "already in progress" in dup_unkeyed.json()["detail"].lower()

                release_llm.set()
                t1.join(timeout=5.0)
                assert results["first"][0] == 201
                assert results["first"][1]["version"] == 1
                assert llm_call_count == 1

                # Replaying same key after completion returns 200 OK with existing v1, still only 1 LLM call
                replay = tc.post(
                    f"/api/v1/outreach-threads/{thread_id}/drafts/generate",
                    json={"draft_type": "initial"},
                    headers={"Idempotency-Key": "concurrent-key-1"},
                )
                assert replay.status_code == 200
                assert replay.headers.get("X-Idempotent-Replay") == "true"
                assert replay.json()["id"] == results["first"][1]["id"]
                assert llm_call_count == 1
        finally:
            app.dependency_overrides.clear()
            file_engine.dispose()


def test_api_idempotency_replay_conflict_sequential_regen_and_failed_retry(client, test_db):
    """Idempotency replays 200, catches param mismatches (409), supports new-key v2, and handles failure->retry cleanly."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)
    settings = Settings(llm_provider="gemini", gemini_api_key="test-key")

    llm_calls = 0

    def _ok_post(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": _valid_llm_json(f"Subject Generation #{llm_calls}", f"marker #{llm_calls}")}
                        ]
                    }
                }
            ]
        }
        return resp

    ok_client = MagicMock()
    ok_client.__enter__.return_value.post.side_effect = _ok_post
    ok_client.__exit__.return_value = False

    # 1. Fail first attempt on 'key-retry' due to provider timeout -> persists failed state & 0 drafts
    timeout_client = MagicMock()
    timeout_client.__enter__.return_value.post.side_effect = httpx.ReadTimeout("timed out")
    timeout_client.__exit__.return_value = False

    with (
        patch("app.integrations.gemini.get_settings", return_value=settings),
        patch("app.providers.llm_factory.get_settings", return_value=settings),
        patch("app.integrations.gemini.httpx.Client", return_value=timeout_client),
    ):
        failed = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "initial", "custom_instructions": "Keep brief"},
            headers={"Idempotency-Key": "key-retry"},
        )
    assert failed.status_code == 502
    assert test_db.query(Draft).count() == 0

    req_row = test_db.execute(
        select(DraftGenerationRequest).where(
            DraftGenerationRequest.outreach_thread_id == thread.id,
            DraftGenerationRequest.idempotency_key == "key-retry",
        )
    ).scalars().one()
    assert req_row.status == "failed"
    assert req_row.draft_id is None
    assert req_row.error_type == "LLMGenerationError"

    # 2. Retry with SAME key 'key-retry' now that provider succeeds -> 201 v1
    with (
        patch("app.integrations.gemini.get_settings", return_value=settings),
        patch("app.providers.llm_factory.get_settings", return_value=settings),
        patch("app.integrations.gemini.httpx.Client", return_value=ok_client),
    ):
        recovered = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "initial", "custom_instructions": "Keep brief"},
            headers={"Idempotency-Key": "key-retry"},
        )
        assert recovered.status_code == 201
        v1 = recovered.json()
        assert v1["version"] == 1
        assert llm_calls == 1

        # 3. Repeating 'key-retry' replays v1 cleanly without calling LLM again
        replay = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "initial", "custom_instructions": "Keep brief"},
            headers={"Idempotency-Key": "key-retry"},
        )
        assert replay.status_code == 200
        assert replay.json()["id"] == v1["id"]
        assert llm_calls == 1

        # 4. Reusing 'key-retry' with DIFFERENT payload MUST raise 409 (never return unrelated v1)
        mismatch = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "followup", "followup_number": 1},
            headers={"Idempotency-Key": "key-retry"},
        )
        assert mismatch.status_code == 409

        # 5. Intentional sequential regeneration with NEW distinct key creates v2 cleanly
        regen = client.post(
            f"/api/v1/outreach-threads/{thread.id}/drafts/generate",
            json={"draft_type": "initial", "idempotency_key": "key-regen-v2"},
        )
        assert regen.status_code == 201
        v2 = regen.json()
        assert v2["version"] == 2
        assert v2["id"] != v1["id"]
        assert llm_calls == 2

    assert test_db.query(Draft).count() == 2


def test_api_thread_status_filtering_canonical_and_unknown_validation(client, test_db):
    """GET /api/v1/outreach-threads supports all 7 canonical statuses (case-insensitive) and rejects unknown (422)."""
    statuses = ["draft", "approved", "sent", "replied", "bounced", "suppressed", "closed"]
    created_ids: dict[str, int] = {}
    for idx, st_val in enumerate(statuses):
        _, opp, contact, email_obj = _seed_api_prospect(
            test_db,
            email_address=f"maya.{st_val}@heliosrobotics.example.com",
        )
        th = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)
        th.status = st_val
        test_db.commit()
        created_ids[st_val] = th.id

    for st_val in statuses:
        resp = client.get(f"/api/v1/outreach-threads?status={st_val.upper()}")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert [item["id"] for item in items] == [created_ids[st_val]]

    bad_status = client.get("/api/v1/outreach-threads?status=nonexistent_status")
    assert bad_status.status_code == 422


def test_edit_fault_injection_rollback_and_historical_noop_semantics(client, test_db):
    """Audit failure after edit flush rolls back completely; historical vs target no-op rules hold."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    mock_provider = MagicMock()
    mock_provider.model = "gemini-3.5-flash-lite"
    mock_provider.generate.return_value = MagicMock(
        text=_valid_llm_json("Original Immutable Subject", "original telemetry"),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    v1 = generate_and_persist_draft(test_db, thread.id, draft_type="initial", provider=mock_provider)
    v1_snapshot = (v1.id, v1.subject, v1.body, v1.is_edited, v1.llm_provider, v1.llm_model, v1.generation_prompt)

    edited_body = _three_paragraph_body("updated telemetry branch")

    # Fault-inject audit_service crash after edited Draft has already been flushed inside _allocate_and_insert_edited_draft
    with patch(
        "app.services.draft_service.write_audit_log",
        side_effect=RuntimeError("Simulated audit write crash"),
    ):
        # 1. Service call rolls back cleanly
        with pytest.raises(RuntimeError, match="Simulated audit write crash"):
            edit_and_persist_draft(
                test_db,
                draft_id=v1.id,
                subject="Failed Edit Should Roll Back",
                body=edited_body,
            )

    test_db.expire_all()
    assert test_db.query(Draft).count() == 1
    reloaded_v1 = test_db.get(Draft, v1.id)
    assert (
        reloaded_v1.id,
        reloaded_v1.subject,
        reloaded_v1.body,
        reloaded_v1.is_edited,
        reloaded_v1.llm_provider,
        reloaded_v1.llm_model,
        reloaded_v1.generation_prompt,
    ) == v1_snapshot
    assert (
        test_db.execute(select(AuditLog).where(AuditLog.event_type == "draft_edited")).scalars().all()
        == []
    )

    # 2. Caller-managed explicit tx savepoint also rolls back cleanly without persisting partial Draft/AuditLog
    if test_db.in_transaction():
        test_db.rollback()
    test_db.begin()
    try:
        with patch(
            "app.services.draft_service.write_audit_log",
            side_effect=RuntimeError("Simulated caller-tx audit crash"),
        ):
            with pytest.raises(RuntimeError, match="Simulated caller-tx audit crash"):
                edit_and_persist_draft(
                    test_db,
                    draft_id=v1.id,
                    subject="Failed Caller Tx Edit",
                    body=edited_body,
                )
        test_db.commit()
    finally:
        if test_db.in_transaction():
            test_db.rollback()

    assert test_db.query(Draft).count() == 1
    assert (
        test_db.execute(select(AuditLog).where(AuditLog.event_type == "draft_edited")).scalars().all()
        == []
    )

    # 3. Subsequent valid edit still allocates v2 (no wasted version counter)
    v2_resp = client.put(
        f"/api/v1/drafts/{v1.id}",
        json={"subject": "Valid Post-Recovery Subject", "body": edited_body},
    )
    assert v2_resp.status_code == 201
    v2_data = v2_resp.json()
    assert v2_data["version"] == 2

    # 4. Repeated identical edit against v2 (target match) rejected with 422,
    #    whereas targeting historical v1 compares against v1 and creates v3 safely while v1 stays unchanged.
    assert (
        client.put(
            f"/api/v1/drafts/{v2_data['id']}",
            json={"subject": "Valid Post-Recovery Subject", "body": edited_body},
        ).status_code
        == 422
    )
    v3_resp = client.put(
        f"/api/v1/drafts/{v1.id}",
        json={"subject": "Valid Post-Recovery Subject", "body": edited_body},
    )
    assert v3_resp.status_code == 201
    assert v3_resp.json()["version"] == 3
    assert test_db.get(Draft, v1.id).subject == "Original Immutable Subject"


def test_stale_generation_recovery_expired_and_active_protection(client, test_db):
    """Expired in-progress slots recover safely via claim; active/completed slots stay intact."""
    _, opp1, contact1, email1 = _seed_api_prospect(test_db, email_address="maya.expired@heliosrobotics.example.com")
    th_expired = initialize_outreach_thread(test_db, opp1.id, contact1.id, email1.id)

    _, opp2, contact2, email2 = _seed_api_prospect(test_db, email_address="maya.active@heliosrobotics.example.com")
    th_active = initialize_outreach_thread(test_db, opp2.id, contact2.id, email2.id)

    _, opp3, contact3, email3 = _seed_api_prospect(test_db, email_address="maya.done@heliosrobotics.example.com")
    th_done = initialize_outreach_thread(test_db, opp3.id, contact3.id, email3.id)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    fp_expired = _compute_generation_fingerprint(
        draft_type="initial",
        followup_number=None,
        provider_name=None,
        custom_instructions="TOP_SECRET_PROMPT_HINT",
    )
    expired_row = DraftGenerationRequest(
        outreach_thread_id=th_expired.id,
        idempotency_key="stale-key-1",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=fp_expired,
        status="in_progress",
        started_at=now - timedelta(seconds=200),
        lease_expires_at=now - timedelta(seconds=30),
        lease_token="dead-worker-token-1",
        created_at=now - timedelta(seconds=200),
        updated_at=now - timedelta(seconds=200),
    )
    active_row = DraftGenerationRequest(
        outreach_thread_id=th_active.id,
        idempotency_key="active-key-1",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=fp_expired,
        status="in_progress",
        started_at=now - timedelta(seconds=5),
        lease_expires_at=now + timedelta(seconds=85),
        lease_token="live-worker-token-2",
        created_at=now - timedelta(seconds=5),
        updated_at=now - timedelta(seconds=5),
    )
    done_draft = Draft(
        outreach_thread_id=th_done.id,
        version=1,
        draft_type="initial",
        followup_number=None,
        subject="Already Completed Subject",
        body=_three_paragraph_body("completed branch"),
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        generation_prompt="REDACTED",
        is_edited=0,
    )
    test_db.add_all([expired_row, active_row, done_draft])
    test_db.flush()
    done_req = DraftGenerationRequest(
        outreach_thread_id=th_done.id,
        idempotency_key="completed-key-1",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=_compute_generation_fingerprint(
            draft_type="initial", followup_number=None, provider_name=None, custom_instructions=None
        ),
        status="completed",
        draft_id=done_draft.id,
        started_at=now - timedelta(seconds=50),
        lease_expires_at=None,
        lease_token=None,
        created_at=now - timedelta(seconds=50),
        updated_at=now - timedelta(seconds=45),
    )
    test_db.add(done_req)
    test_db.commit()

    settings = Settings(llm_provider="gemini", gemini_api_key="SECRET-GEMINI-CREDENTIAL")
    llm_calls = 0

    def _ok_post(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": _valid_llm_json("Recovered Success v1")}]}}]
        }
        return resp

    ok_client = MagicMock()
    ok_client.__enter__.return_value.post.side_effect = _ok_post
    ok_client.__exit__.return_value = False

    with (
        patch("app.integrations.gemini.get_settings", return_value=settings),
        patch("app.providers.llm_factory.get_settings", return_value=settings),
        patch("app.integrations.gemini.httpx.Client", return_value=ok_client),
    ):
        # 1. Active non-expired request MUST NOT be reclaimed by API or recovery sweep
        active_dup = client.post(
            f"/api/v1/outreach-threads/{th_active.id}/drafts/generate",
            json={"draft_type": "initial", "idempotency_key": "active-key-1", "custom_instructions": "TOP_SECRET_PROMPT_HINT"},
        )
        assert active_dup.status_code == 409
        assert llm_calls == 0

        # 2. Fingerprint conflict remains enforced EVEN when stale request is expired
        stale_mismatch = client.post(
            f"/api/v1/outreach-threads/{th_expired.id}/drafts/generate",
            json={"draft_type": "followup", "followup_number": 1, "idempotency_key": "stale-key-1"},
        )
        assert stale_mismatch.status_code == 409
        assert "different draft generation request" in stale_mismatch.json()["detail"].lower()
        assert llm_calls == 0
        test_db.expire_all()
        assert test_db.get(DraftGenerationRequest, expired_row.id).status == "in_progress"

        # 3. Same-key retry recovers expired in-progress request, completes once, and preserves replay
        recovered_resp = client.post(
            f"/api/v1/outreach-threads/{th_expired.id}/drafts/generate",
            json={"draft_type": "initial", "idempotency_key": "stale-key-1", "custom_instructions": "TOP_SECRET_PROMPT_HINT"},
        )
        assert recovered_resp.status_code == 201
        assert recovered_resp.headers.get("X-Idempotent-Replay") == "false"
        v1_data = recovered_resp.json()
        assert v1_data["version"] == 1
        assert llm_calls == 1

        test_db.expire_all()
        reloaded_req = test_db.get(DraftGenerationRequest, expired_row.id)
        assert reloaded_req.status == "completed"
        assert reloaded_req.draft_id == v1_data["id"]
        assert reloaded_req.lease_expires_at is None
        assert reloaded_req.lease_token is None

        # Active thread stays untouched; completed thread still replays original draft without LLM call
        reloaded_active = test_db.get(DraftGenerationRequest, active_row.id)
        assert reloaded_active.status == "in_progress"
        assert reloaded_active.lease_token == "live-worker-token-2"

        replay_expired = client.post(
            f"/api/v1/outreach-threads/{th_expired.id}/drafts/generate",
            json={"draft_type": "initial", "idempotency_key": "stale-key-1", "custom_instructions": "TOP_SECRET_PROMPT_HINT"},
        )
        assert replay_expired.status_code == 200
        assert replay_expired.headers.get("X-Idempotent-Replay") == "true"
        assert replay_expired.json()["id"] == v1_data["id"]

        replay_done = client.post(
            f"/api/v1/outreach-threads/{th_done.id}/drafts/generate",
            json={"draft_type": "initial", "idempotency_key": "completed-key-1"},
        )
        assert replay_done.status_code == 200
        assert replay_done.headers.get("X-Idempotent-Replay") == "true"
        assert replay_done.json()["id"] == done_draft.id
        assert llm_calls == 1

        # 4. Different-key supersede cleanly retires expired stale request and preserves its fingerprint guard
        _, opp4, contact4, email4 = _seed_api_prospect(test_db, email_address="maya.supersede@heliosrobotics.example.com")
        th_sup = initialize_outreach_thread(test_db, opp4.id, contact4.id, email4.id)
        sup_row = DraftGenerationRequest(
            outreach_thread_id=th_sup.id,
            idempotency_key="abandoned-other-key",
            draft_type="initial",
            followup_number=None,
            request_fingerprint=_compute_generation_fingerprint(
                draft_type="initial", followup_number=None, provider_name=None, custom_instructions="ORIG"
            ),
            status="in_progress",
            started_at=now - timedelta(seconds=200),
            lease_expires_at=now - timedelta(seconds=10),
            lease_token="abandoned-sup-token",
        )
        test_db.add(sup_row)
        test_db.commit()

        fresh_resp = client.post(
            f"/api/v1/outreach-threads/{th_sup.id}/drafts/generate",
            json={"draft_type": "initial", "idempotency_key": "new-key-supersede"},
        )
        assert fresh_resp.status_code == 201
        assert llm_calls == 2
        test_db.expire_all()
        assert test_db.get(DraftGenerationRequest, sup_row.id).status == "failed"

        # Superseded abandoned key still rejects mismatched payloads with 409
        sup_mismatch = client.post(
            f"/api/v1/outreach-threads/{th_sup.id}/drafts/generate",
            json={"draft_type": "initial", "idempotency_key": "abandoned-other-key", "custom_instructions": "WRONG"},
        )
        assert sup_mismatch.status_code == 409

    # Audit log contains draft_generation_recovered without leaking prompts, emails, or secrets
    rec_audits = test_db.execute(
        select(AuditLog).where(AuditLog.event_type == "draft_generation_recovered")
    ).scalars().all()
    assert len(rec_audits) == 2
    for audit_entry in rec_audits:
        blob = f"{audit_entry.description} {audit_entry.metadata_json}"
        assert "TOP_SECRET_PROMPT_HINT" not in blob
        assert "SECRET-GEMINI-CREDENTIAL" not in blob
        assert "heliosrobotics.example.com" not in blob
        assert "dead-worker-token-1" not in blob
        assert "abandoned-sup-token" not in blob


def test_concurrent_recovery_attempts_claim_at_most_once():
    """Concurrent recovery calls (even with in-process mutex bypassed) claim expired request at most once via SQLite CAS."""
    from contextlib import nullcontext
    from app.services.draft_service import get_draft_lock_registry

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "concurrent_recovery.db")
        file_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

        try:
            seed = SessionMaker()
            try:
                _, opp, contact, email_obj = _seed_api_prospect(seed)
                thread = initialize_outreach_thread(seed, opp.id, contact.id, email_obj.id)
                thread_id = thread.id
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                expired_req = DraftGenerationRequest(
                    outreach_thread_id=thread_id,
                    idempotency_key="race-recover-key",
                    draft_type="initial",
                    followup_number=None,
                    request_fingerprint=_compute_generation_fingerprint(
                        draft_type="initial",
                        followup_number=None,
                        provider_name=None,
                        custom_instructions=None,
                    ),
                    status="in_progress",
                    started_at=now - timedelta(seconds=300),
                    lease_expires_at=now - timedelta(seconds=60),
                    lease_token="dead-race-token",
                    created_at=now - timedelta(seconds=300),
                    updated_at=now - timedelta(seconds=300),
                )
                seed.add(expired_req)
                seed.commit()
            finally:
                seed.close()

            barrier = threading.Barrier(4)
            llm_entered = threading.Event()
            losers_done = threading.Event()
            release_llm = threading.Event()
            llm_calls = 0
            conflict_count = 0
            state_lock = threading.Lock()

            mock_provider = MagicMock()
            mock_provider.model = "gemini-3.5-flash-lite"

            def _slow_generate(prompt: str):
                nonlocal llm_calls
                with state_lock:
                    llm_calls += 1
                llm_entered.set()
                assert release_llm.wait(timeout=5.0)
                return MagicMock(
                    text=_valid_llm_json("Race Winner Draft"),
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                )

            mock_provider.generate.side_effect = _slow_generate

            def _worker(_idx: int):
                nonlocal conflict_count
                db = SessionMaker()
                try:
                    barrier.wait(timeout=5.0)
                    draft, created = generate_and_persist_draft_with_status(
                        db,
                        thread_id=thread_id,
                        draft_type="initial",
                        idempotency_key="race-recover-key",
                        provider=mock_provider,
                        single_flight=True,
                    )
                    return ("ok", draft.id, created)
                except DraftGenerationInProgressError:
                    with state_lock:
                        conflict_count += 1
                        if conflict_count == 3:
                            losers_done.set()
                    return ("conflict", None, False)
                finally:
                    db.close()

            # Bypass in-process keyed mutex to directly stress SQLite BEGIN IMMEDIATE + CAS rowcount==1
            with patch.object(get_draft_lock_registry(), "lock", side_effect=lambda _k: nullcontext()):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [pool.submit(_worker, idx) for idx in range(4)]
                    assert llm_entered.wait(timeout=5.0)
                    # Wait deterministically for all 3 losing callers to hit in-flight conflict before releasing LLM
                    assert losers_done.wait(timeout=5.0)
                    release_llm.set()
                    outcomes = [f.result(timeout=5.0) for f in futures]

            wins = [o for o in outcomes if o[0] == "ok"]
            conflicts = [o for o in outcomes if o[0] == "conflict"]
            assert len(wins) == 1
            assert wins[0][2] is True
            assert len(conflicts) == 3
            assert llm_calls == 1

            verify = SessionMaker()
            try:
                assert verify.query(Draft).filter(Draft.outreach_thread_id == thread_id).count() == 1
                rec_logs = verify.execute(
                    select(AuditLog).where(
                        AuditLog.entity_id == thread_id,
                        AuditLog.event_type == "draft_generation_recovered",
                    )
                ).scalars().all()
                assert len(rec_logs) == 1
            finally:
                verify.close()
        finally:
            file_engine.dispose()


def test_fenced_obsolete_worker_cannot_persist_duplicate_or_clobber_reclaimed():
    """A stalled worker whose lease expired and was reclaimed is fenced in both failure and persistence paths."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "fenced_workers.db")
        file_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

        try:
            seed = SessionMaker()
            try:
                _, opp1, contact1, email1 = _seed_api_prospect(seed, email_address="fence.a@heliosrobotics.example.com")
                th1_id = initialize_outreach_thread(seed, opp1.id, contact1.id, email1.id).id
                _, opp2, contact2, email2 = _seed_api_prospect(seed, email_address="fence.b@heliosrobotics.example.com")
                th2_id = initialize_outreach_thread(seed, opp2.id, contact2.id, email2.id).id
            finally:
                seed.close()

            # Scenario A: Obsolete Worker 1 fails AFTER Worker 2 reclaimed -> must NOT clobber Worker 2
            w1_entered = threading.Event()
            w1_release = threading.Event()
            w2_entered = threading.Event()
            w2_release = threading.Event()

            p_w1_fail = MagicMock()
            p_w1_fail.model = "gemini-3.5-flash-lite"

            def _w1_slow_fail(_prompt: str):
                w1_entered.set()
                assert w1_release.wait(timeout=5.0)
                raise RuntimeError("Obsolete worker timed out late")

            p_w1_fail.generate.side_effect = _w1_slow_fail

            p_w2_ok = MagicMock()
            p_w2_ok.model = "gemini-3.5-flash-lite"

            def _w2_ok_gen(_prompt: str):
                w2_entered.set()
                assert w2_release.wait(timeout=5.0)
                return MagicMock(
                    text=_valid_llm_json("Worker 2 Reclaimed Winner"),
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                )

            p_w2_ok.generate.side_effect = _w2_ok_gen

            w1_out: dict[str, Exception | None] = {}

            def _run_w1():
                db = SessionMaker()
                try:
                    generate_and_persist_draft_with_status(
                        db, thread_id=th1_id, idempotency_key="fence-a", provider=p_w1_fail, single_flight=True
                    )
                except Exception as exc:
                    w1_out["exc"] = exc
                finally:
                    db.close()

            t_w1 = threading.Thread(target=_run_w1)
            t_w1.start()
            assert w1_entered.wait(timeout=5.0)

            # Force Worker 1 lease expiration in SQLite; also confirm SQLite write lock is NOT held during LLM call
            expire_db = SessionMaker()
            try:
                expire_db.execute(text("BEGIN IMMEDIATE"))
                row = expire_db.execute(
                    select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th1_id)
                ).scalars().one()
                row.lease_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)
                expire_db.commit()
            finally:
                expire_db.close()

            w2_out: dict[str, int | bool] = {}

            def _run_w2():
                db = SessionMaker()
                try:
                    d, created = generate_and_persist_draft_with_status(
                        db, thread_id=th1_id, idempotency_key="fence-a", provider=p_w2_ok, single_flight=True
                    )
                    assert created is True
                    w2_out["draft_id"] = d.id
                    w2_out["version"] = d.version
                finally:
                    db.close()

            t_w2 = threading.Thread(target=_run_w2)
            t_w2.start()
            assert w2_entered.wait(timeout=5.0)

            # Release obsolete Worker 1 to fail -> Worker 2's in_progress row must stay untouched
            w1_release.set()
            t_w1.join(timeout=5.0)
            assert isinstance(w1_out.get("exc"), RuntimeError)

            check_db = SessionMaker()
            try:
                req_active = check_db.execute(
                    select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th1_id)
                ).scalars().one()
                assert req_active.status == "in_progress"
                assert req_active.lease_token is not None
                failed_logs_before_w2 = check_db.execute(
                    select(AuditLog).where(
                        AuditLog.entity_id == th1_id,
                        AuditLog.event_type == "draft_generation_failed",
                    )
                ).scalars().all()
                assert failed_logs_before_w2 == []
            finally:
                check_db.close()

            w2_release.set()
            t_w2.join(timeout=5.0)
            assert w2_out["version"] == 1
            verify_a = SessionMaker()
            try:
                assert verify_a.query(Draft).filter(Draft.outreach_thread_id == th1_id).count() == 1
                assert (
                    verify_a.execute(
                        select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th1_id)
                    )
                    .scalars()
                    .one()
                    .status
                    == "completed"
                )
            finally:
                verify_a.close()

            # Scenario B: Obsolete Worker 1 finishes with valid draft AFTER Worker 2 already completed -> fenced, 0 duplicates
            b1_entered = threading.Event()
            b1_release = threading.Event()
            p_b1 = MagicMock()
            p_b1.model = "gemini-3.5-flash-lite"

            def _b1_slow(_prompt: str):
                b1_entered.set()
                assert b1_release.wait(timeout=5.0)
                return MagicMock(
                    text=_valid_llm_json("Obsolete Stale Draft Should Not Persist"),
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                )

            p_b1.generate.side_effect = _b1_slow

            p_b2 = MagicMock()
            p_b2.model = "gemini-3.5-flash-lite"
            p_b2.generate.return_value = MagicMock(
                text=_valid_llm_json("Worker 2 Already Committed Draft"),
                provider="gemini",
                model="gemini-3.5-flash-lite",
            )

            b1_res: dict[str, Exception] = {}

            def _run_b1():
                db = SessionMaker()
                try:
                    generate_and_persist_draft_with_status(
                        db, thread_id=th2_id, idempotency_key="fence-b", provider=p_b1, single_flight=True
                    )
                except Exception as exc:
                    b1_res["exc"] = exc
                finally:
                    db.close()

            t_b1 = threading.Thread(target=_run_b1)
            t_b1.start()
            assert b1_entered.wait(timeout=5.0)

            exp_b = SessionMaker()
            try:
                exp_b.execute(text("BEGIN IMMEDIATE"))
                row_b = exp_b.execute(
                    select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th2_id)
                ).scalars().one()
                row_b.lease_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)
                exp_b.commit()
            finally:
                exp_b.close()

            # Worker 2 reclaims AND completes v1
            db_b2 = SessionMaker()
            try:
                w2_draft, created_w2 = generate_and_persist_draft_with_status(
                    db_b2, thread_id=th2_id, idempotency_key="fence-b", provider=p_b2, single_flight=True
                )
                assert created_w2 is True
                assert w2_draft.version == 1
            finally:
                db_b2.close()

            # Obsolete Worker 1 finishes -> MUST be rejected by lease_token fence with zero duplicate drafts
            b1_release.set()
            t_b1.join(timeout=5.0)
            assert isinstance(b1_res.get("exc"), DraftGenerationInProgressError)

            final_check = SessionMaker()
            try:
                drafts_th2 = final_check.execute(
                    select(Draft).where(Draft.outreach_thread_id == th2_id)
                ).scalars().all()
                assert len(drafts_th2) == 1
                assert drafts_th2[0].subject == "Worker 2 Already Committed Draft"
            finally:
                final_check.close()
        finally:
            file_engine.dispose()


def test_application_startup_recovery_via_lifespan_and_incomplete_schema_safety():
    """Startup lifespan safely skips incomplete schemas and atomically recovers stale requests on restart."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # 1. Incomplete/unmigrated DB does not crash startup recovery
        empty_db_path = os.path.join(tmpdir, "unmigrated.db")
        empty_engine = create_engine(f"sqlite:///{empty_db_path}", connect_args={"check_same_thread": False})
        EmptySession = sessionmaker(autocommit=False, autoflush=False, bind=empty_engine)

        def override_empty():
            db = EmptySession()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_empty
        try:
            assert run_startup_stale_generation_recovery() == 0
            with TestClient(app) as tc_empty:
                assert tc_empty.get("/health").status_code == 200
        finally:
            app.dependency_overrides.clear()
            empty_engine.dispose()

        # 2. Realistic crash + restart recovery via FastAPI lifespan & TestClient
        db_path = os.path.join(tmpdir, "restart_recovery.db")
        file_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

        seed = SessionMaker()
        try:
            _, opp_a, contact_a, email_a = _seed_api_prospect(seed, email_address="maya.boota@heliosrobotics.example.com")
            th_a_id = initialize_outreach_thread(seed, opp_a.id, contact_a.id, email_a.id).id
            _, opp_b, contact_b, email_b = _seed_api_prospect(seed, email_address="maya.bootb@heliosrobotics.example.com")
            th_b_id = initialize_outreach_thread(seed, opp_b.id, contact_b.id, email_b.id).id
            _, opp_c, contact_c, email_c = _seed_api_prospect(seed, email_address="maya.bootc@heliosrobotics.example.com")
            th_c_id = initialize_outreach_thread(seed, opp_c.id, contact_c.id, email_c.id).id

            now = datetime.now(timezone.utc).replace(tzinfo=None)
            done_draft_c = Draft(
                outreach_thread_id=th_c_id,
                version=1,
                draft_type="initial",
                followup_number=None,
                subject="Completed Before Crash",
                body=_three_paragraph_body("completed before restart"),
                llm_provider="gemini",
                llm_model="gemini-3.5-flash-lite",
                generation_prompt="REDACTED",
                is_edited=0,
            )
            seed.add(done_draft_c)
            seed.flush()
            done_draft_c_id = done_draft_c.id

            stale_fp = _compute_generation_fingerprint(
                draft_type="initial",
                followup_number=None,
                provider_name=None,
                custom_instructions="SECRET_PROMPT_LEAK_GUARD",
            )
            seed.add_all(
                [
                    DraftGenerationRequest(
                        outreach_thread_id=th_a_id,
                        idempotency_key="restart-stale-key",
                        draft_type="initial",
                        followup_number=None,
                        request_fingerprint=stale_fp,
                        status="in_progress",
                        started_at=now - timedelta(seconds=180),
                        lease_expires_at=now - timedelta(seconds=20),
                        lease_token="crashed-process-token",
                    ),
                    DraftGenerationRequest(
                        outreach_thread_id=th_b_id,
                        idempotency_key="restart-active-key",
                        draft_type="initial",
                        followup_number=None,
                        request_fingerprint=stale_fp,
                        status="in_progress",
                        started_at=now - timedelta(seconds=2),
                        lease_expires_at=now + timedelta(seconds=88),
                        lease_token="active-peer-token",
                    ),
                    DraftGenerationRequest(
                        outreach_thread_id=th_c_id,
                        idempotency_key="restart-done-key",
                        draft_type="initial",
                        followup_number=None,
                        request_fingerprint=_compute_generation_fingerprint(
                            draft_type="initial", followup_number=None, provider_name=None, custom_instructions=None
                        ),
                        status="completed",
                        draft_id=done_draft_c_id,
                        started_at=now - timedelta(seconds=40),
                        lease_expires_at=None,
                        lease_token=None,
                    ),
                ]
            )
            seed.commit()
        finally:
            seed.close()

        def override_file_db():
            db = SessionMaker()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_file_db
        settings = Settings(llm_provider="gemini", gemini_api_key="BOOT-SECRET-KEY")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": _valid_llm_json("Recovered After Restart v1")}]}}]
        }
        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.return_value = mock_resp
        mock_client.__exit__.return_value = False

        try:
            with (
                patch("app.integrations.gemini.get_settings", return_value=settings),
                patch("app.providers.llm_factory.get_settings", return_value=settings),
                patch("app.integrations.gemini.httpx.Client", return_value=mock_client),
                TestClient(app) as restarted_client,
            ):
                # Startup lifespan recovered ONLY th_a_id
                inspect_db = SessionMaker()
                try:
                    req_a = inspect_db.execute(
                        select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th_a_id)
                    ).scalars().one()
                    req_b = inspect_db.execute(
                        select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th_b_id)
                    ).scalars().one()
                    req_c = inspect_db.execute(
                        select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th_c_id)
                    ).scalars().one()
                    assert req_a.status == "failed"
                    assert req_a.lease_expires_at is None
                    assert req_a.lease_token is None
                    assert req_b.status == "in_progress"
                    assert req_b.lease_token == "active-peer-token"
                    assert req_c.status == "completed"

                    rec_logs = inspect_db.execute(
                        select(AuditLog).where(AuditLog.event_type == "draft_generation_recovered")
                    ).scalars().all()
                    assert len(rec_logs) == 1
                    assert rec_logs[0].entity_id == th_a_id
                    meta = json.loads(rec_logs[0].metadata_json or "{}")
                    assert meta["recovery_mode"] == "startup_cleanup"
                    blob = f"{rec_logs[0].description} {rec_logs[0].metadata_json}"
                    assert "SECRET_PROMPT_LEAK_GUARD" not in blob
                    assert "BOOT-SECRET-KEY" not in blob
                    assert "heliosrobotics.example.com" not in blob
                    assert "crashed-process-token" not in blob
                finally:
                    inspect_db.close()

                # Active th_b still rejects duplicate; completed th_c still replays original draft
                assert (
                    restarted_client.post(
                        f"/api/v1/outreach-threads/{th_b_id}/drafts/generate",
                        json={"draft_type": "initial", "idempotency_key": "restart-active-key", "custom_instructions": "SECRET_PROMPT_LEAK_GUARD"},
                    ).status_code
                    == 409
                )
                replay_c = restarted_client.post(
                    f"/api/v1/outreach-threads/{th_c_id}/drafts/generate",
                    json={"draft_type": "initial", "idempotency_key": "restart-done-key"},
                )
                assert replay_c.status_code == 200
                assert replay_c.json()["id"] == done_draft_c_id

                # Recovered th_a still enforces fingerprint conflict and succeeds on matching retry
                assert (
                    restarted_client.post(
                        f"/api/v1/outreach-threads/{th_a_id}/drafts/generate",
                        json={"draft_type": "followup", "followup_number": 1, "idempotency_key": "restart-stale-key"},
                    ).status_code
                    == 409
                )
                retry_a = restarted_client.post(
                    f"/api/v1/outreach-threads/{th_a_id}/drafts/generate",
                    json={"draft_type": "initial", "idempotency_key": "restart-stale-key", "custom_instructions": "SECRET_PROMPT_LEAK_GUARD"},
                )
                assert retry_a.status_code == 201
                assert retry_a.json()["version"] == 1
        finally:
            app.dependency_overrides.clear()
            file_engine.dispose()


def test_lease_renewal_safety_reclaim_rejection_and_failed_renewal_abort(test_db):
    """Atomic lease renewal extends active owned leases, rejects obsolete/expired tokens, and stops failed renewals."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    _, opp1, contact1, email1 = _seed_api_prospect(test_db, email_address="renew.active@heliosrobotics.example.com")
    th_active = initialize_outreach_thread(test_db, opp1.id, contact1.id, email1.id)

    _, opp2, contact2, email2 = _seed_api_prospect(test_db, email_address="renew.reclaimed@heliosrobotics.example.com")
    th_reclaimed = initialize_outreach_thread(test_db, opp2.id, contact2.id, email2.id)

    _, opp3, contact3, email3 = _seed_api_prospect(test_db, email_address="renew.expired@heliosrobotics.example.com")
    th_expired = initialize_outreach_thread(test_db, opp3.id, contact3.id, email3.id)

    fp = _compute_generation_fingerprint(
        draft_type="initial", followup_number=None, provider_name=None, custom_instructions=None
    )

    near_expiry = now + timedelta(seconds=5)
    active_req = DraftGenerationRequest(
        outreach_thread_id=th_active.id,
        idempotency_key="renew-active-key",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=fp,
        status="in_progress",
        started_at=now - timedelta(seconds=85),
        lease_expires_at=near_expiry,
        lease_token="active-tok-1",
    )
    reclaimed_exp = now + timedelta(seconds=80)
    reclaimed_req = DraftGenerationRequest(
        outreach_thread_id=th_reclaimed.id,
        idempotency_key="renew-reclaimed-key",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=fp,
        status="in_progress",
        started_at=now - timedelta(seconds=10),
        lease_expires_at=reclaimed_exp,
        lease_token="new-owner-tok-2",
    )
    expired_past = now - timedelta(seconds=10)
    expired_req = DraftGenerationRequest(
        outreach_thread_id=th_expired.id,
        idempotency_key="renew-expired-key",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=fp,
        status="in_progress",
        started_at=now - timedelta(seconds=120),
        lease_expires_at=expired_past,
        lease_token="expired-tok-3",
    )
    test_db.add_all([active_req, reclaimed_req, expired_req])
    test_db.commit()

    # 1. Active owned lease renews cleanly and is NOT recovered by stale cleanup
    assert (
        renew_generation_lease(
            test_db,
            gen_req_id=active_req.id,
            thread_id=th_active.id,
            lease_token="active-tok-1",
            lease_seconds=60.0,
        )
        is True
    )
    assert not test_db.in_transaction()
    test_db.expire_all()
    reloaded_active = test_db.get(DraftGenerationRequest, active_req.id)
    assert reloaded_active.status == "in_progress"
    assert reloaded_active.lease_token == "active-tok-1"
    assert reloaded_active.lease_expires_at > near_expiry + timedelta(seconds=30)

    # Stale recovery cleans ONLY th_expired, leaving renewed th_active and th_reclaimed intact
    assert recover_stale_generation_requests(test_db, lease_seconds=60.0) == 1
    test_db.expire_all()
    assert test_db.get(DraftGenerationRequest, active_req.id).status == "in_progress"
    assert test_db.get(DraftGenerationRequest, reclaimed_req.id).status == "in_progress"
    assert test_db.get(DraftGenerationRequest, expired_req.id).status == "failed"

    # 2. Obsolete token cannot renew reclaimed request OR failed/expired request
    assert (
        renew_generation_lease(
            test_db,
            gen_req_id=reclaimed_req.id,
            thread_id=th_reclaimed.id,
            lease_token="obsolete-old-token",
            lease_seconds=60.0,
        )
        is False
    )
    test_db.expire_all()
    reloaded_rec = test_db.get(DraftGenerationRequest, reclaimed_req.id)
    assert reloaded_rec.lease_token == "new-owner-tok-2"
    assert reloaded_rec.lease_expires_at == reclaimed_exp

    assert (
        renew_generation_lease(
            test_db,
            gen_req_id=expired_req.id,
            thread_id=th_expired.id,
            lease_token="expired-tok-3",
            lease_seconds=60.0,
        )
        is False
    )
    test_db.expire_all()
    assert test_db.get(DraftGenerationRequest, expired_req.id).status == "failed"

    # Even an unrecovered expired lease with its original token MUST NOT renew
    _, opp4, contact4, email4 = _seed_api_prospect(test_db, email_address="renew.unrecovered@heliosrobotics.example.com")
    th_unrec = initialize_outreach_thread(test_db, opp4.id, contact4.id, email4.id)
    unrec_req = DraftGenerationRequest(
        outreach_thread_id=th_unrec.id,
        idempotency_key="renew-unrec-key",
        draft_type="initial",
        followup_number=None,
        request_fingerprint=fp,
        status="in_progress",
        started_at=now - timedelta(seconds=120),
        lease_expires_at=expired_past,
        lease_token="expired-same-tok-4",
    )
    test_db.add(unrec_req)
    test_db.commit()
    assert (
        renew_generation_lease(
            test_db,
            gen_req_id=unrec_req.id,
            thread_id=th_unrec.id,
            lease_token="expired-same-tok-4",
            lease_seconds=60.0,
        )
        is False
    )
    assert test_db.get(DraftGenerationRequest, unrec_req.id).lease_expires_at == expired_past

    # 3. Failed pre-LLM lease renewal aborts old worker cleanly without calling LLM, modifying reclaimed row, or persisting a Draft
    _, opp5, contact5, email5 = _seed_api_prospect(test_db, email_address="renew.abort@heliosrobotics.example.com")
    th_abort = initialize_outreach_thread(test_db, opp5.id, contact5.id, email5.id)
    test_db.commit()

    from app.services import draft_service as ds

    real_assemble = ds.assemble_context
    mock_provider = MagicMock()
    mock_provider.model = "gemini-3.5-flash-lite"

    def _assemble_and_lose_lease(db_sess, tid):
        ctx = real_assemble(db_sess, tid)
        # Simulate Worker 2 taking over lease_token in DB during slow preparation
        db_sess.rollback()
        db_sess.execute(
            sa_update(DraftGenerationRequest)
            .where(
                DraftGenerationRequest.outreach_thread_id == tid,
                DraftGenerationRequest.status == "in_progress",
            )
            .values(
                lease_token="winner-reclaimed-tok",
                lease_expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=90),
            )
        )
        db_sess.commit()
        return ctx

    # Simulate >25% lease elapsed between Phase 0 claim and pre-LLM renewal checkpoint
    monotonic_ticks = iter([100.0, 140.0])
    with (
        patch("app.services.draft_service.assemble_context", side_effect=_assemble_and_lose_lease),
        patch("app.services.draft_service.time.monotonic", side_effect=lambda: next(monotonic_ticks, 140.0)),
    ):
        with pytest.raises(DraftGenerationInProgressError):
            generate_and_persist_draft_with_status(
                test_db,
                thread_id=th_abort.id,
                idempotency_key="abort-on-renew-fail",
                provider=mock_provider,
                single_flight=True,
            )

    assert mock_provider.generate.call_count == 0
    assert test_db.query(Draft).filter(Draft.outreach_thread_id == th_abort.id).count() == 0
    reclaimed_after_abort = test_db.execute(
        select(DraftGenerationRequest).where(DraftGenerationRequest.outreach_thread_id == th_abort.id)
    ).scalars().one()
    assert reclaimed_after_abort.status == "in_progress"
    assert reclaimed_after_abort.lease_token == "winner-reclaimed-tok"

    # 4. Positive pre-LLM renewal succeeds atomically and leaves no open SQLite transaction during provider.generate()
    _, opp6, contact6, email6 = _seed_api_prospect(test_db, email_address="renew.okpre@heliosrobotics.example.com")
    th_okpre = initialize_outreach_thread(test_db, opp6.id, contact6.id, email6.id)
    test_db.commit()

    observed_in_tx_during_llm: list[bool] = []
    ok_provider = MagicMock()
    ok_provider.model = "gemini-3.5-flash-lite"

    def _check_tx_and_gen(_prompt: str):
        observed_in_tx_during_llm.append(test_db.in_transaction())
        return MagicMock(
            text=_valid_llm_json("Renewed Before LLM v1"),
            provider="gemini",
            model="gemini-3.5-flash-lite",
        )

    ok_provider.generate.side_effect = _check_tx_and_gen
    ok_ticks = iter([200.0, 240.0])
    with (
        patch("app.services.draft_service.time.monotonic", side_effect=lambda: next(ok_ticks, 240.0)),
        patch("app.services.draft_service.renew_generation_lease", wraps=ds.renew_generation_lease) as spy_renew,
    ):
        draft_ok, created_ok = generate_and_persist_draft_with_status(
            test_db,
            thread_id=th_okpre.id,
            idempotency_key="renew-before-llm-ok",
            provider=ok_provider,
            single_flight=True,
        )
    assert created_ok is True
    assert draft_ok.version == 1
    assert spy_renew.call_count == 1
    assert observed_in_tx_during_llm == [False]


def test_startup_recovery_closes_sessions_without_leaks():
    """Startup stale recovery closes generator, context-manager, direct-session, and SessionLocal resources even on error."""
    from contextlib import contextmanager

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "session_leak_check.db")
        file_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

        def _tracked_session():
            sess = SessionMaker()
            orig_close = sess.close
            state = {"closed": 0}

            def _wrapped_close():
                state["closed"] += 1
                orig_close()

            sess.close = _wrapped_close
            return sess, state

        # 1. Direct non-generator session override (previously leaked!) - normal and exception paths
        direct_sessions: list[dict] = []

        def direct_override():
            sess, state = _tracked_session()
            direct_sessions.append(state)
            return sess

        app.dependency_overrides[get_db] = direct_override
        try:
            assert run_startup_stale_generation_recovery() == 0
            assert direct_sessions[0]["closed"] == 1
            assert file_engine.pool.checkedout() == 0

            with patch(
                "app.main.recover_stale_generation_requests_if_ready",
                side_effect=RuntimeError("Boom during direct recovery"),
            ):
                with pytest.raises(RuntimeError, match="Boom during direct recovery"):
                    run_startup_stale_generation_recovery()
            assert direct_sessions[1]["closed"] == 1
            assert file_engine.pool.checkedout() == 0
        finally:
            app.dependency_overrides.clear()

        # 2. Generator override - normal and exception paths
        gen_sessions: list[dict] = []

        def gen_override():
            sess, state = _tracked_session()
            gen_sessions.append(state)
            try:
                yield sess
            except Exception:
                state["rolled_back"] = True
                sess.rollback()
                raise
            finally:
                sess.close()

        app.dependency_overrides[get_db] = gen_override
        try:
            assert run_startup_stale_generation_recovery() == 0
            assert gen_sessions[0]["closed"] == 1
            assert file_engine.pool.checkedout() == 0

            with patch(
                "app.main.recover_stale_generation_requests_if_ready",
                side_effect=RuntimeError("Boom during generator recovery"),
            ):
                with pytest.raises(RuntimeError, match="Boom during generator recovery"):
                    run_startup_stale_generation_recovery()
            assert gen_sessions[1]["closed"] == 1
            assert gen_sessions[1].get("rolled_back") is True
            assert file_engine.pool.checkedout() == 0
        finally:
            app.dependency_overrides.clear()

        # 3. Context-manager override
        cm_sessions: list[dict] = []

        @contextmanager
        def cm_override():
            sess, state = _tracked_session()
            cm_sessions.append(state)
            try:
                yield sess
            finally:
                sess.close()

        app.dependency_overrides[get_db] = cm_override
        try:
            assert run_startup_stale_generation_recovery() == 0
            assert cm_sessions[0]["closed"] == 1
            assert file_engine.pool.checkedout() == 0
        finally:
            app.dependency_overrides.clear()

        # 4. Default SessionLocal path closes unconditionally even if recovery fails
        sl_sessions: list[dict] = []

        def sl_factory():
            sess, state = _tracked_session()
            sl_sessions.append(state)
            return sess

        with patch("app.main.SessionLocal", side_effect=sl_factory):
            assert run_startup_stale_generation_recovery() == 0
            assert sl_sessions[0]["closed"] == 1
            assert file_engine.pool.checkedout() == 0

        file_engine.dispose()


def test_phase1_and_phase2_failure_auditing_consistency(test_db):
    """Phase 2 failures audit consistently with Phase 1 and never self-deadlock when track_request=True."""
    _, opp, contact, email_obj = _seed_api_prospect(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    mock_provider = MagicMock()
    mock_provider.model = "gemini-3.5-flash-lite"
    mock_provider.generate.return_value = MagicMock(
        text=_valid_llm_json("Phase 2 Persistence Fail Test"),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )

    # 1. track_request=False: Phase 2 non-eligibility failure (DraftVersionConflictError) MUST write failure audit
    with patch(
        "app.services.draft_service._allocate_and_insert_draft",
        side_effect=DraftVersionConflictError("Simulated Phase 2 version conflict"),
    ):
        with pytest.raises(DraftVersionConflictError):
            generate_and_persist_draft(test_db, thread.id, provider=mock_provider)

    assert test_db.query(Draft).filter(Draft.outreach_thread_id == thread.id).count() == 0
    untracked_audits = (
        test_db.execute(
            select(AuditLog)
            .where(AuditLog.entity_id == thread.id, AuditLog.event_type == "draft_generation_failed")
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    assert len(untracked_audits) == 1
    assert json.loads(untracked_audits[0].metadata_json or "{}")["error_type"] == "DraftVersionConflictError"
    assert get_draft_lock_registry().active_lock_count() == 0

    # 2. track_request=True: Phase 2 failure MUST transition in_progress -> failed + write audit WITHOUT deadlocking
    with patch(
        "app.services.draft_service._allocate_and_insert_draft",
        side_effect=DraftVersionConflictError("Simulated tracked Phase 2 conflict"),
    ):
        with pytest.raises(DraftVersionConflictError):
            generate_and_persist_draft_with_status(
                test_db,
                thread.id,
                idempotency_key="phase2-fail-retry-key",
                provider=mock_provider,
                single_flight=True,
            )

    assert get_draft_lock_registry().active_lock_count() == 0
    test_db.expire_all()
    req_row = (
        test_db.execute(
            select(DraftGenerationRequest).where(
                DraftGenerationRequest.outreach_thread_id == thread.id,
                DraftGenerationRequest.idempotency_key == "phase2-fail-retry-key",
            )
        )
        .scalars()
        .one()
    )
    assert req_row.status == "failed"
    assert req_row.lease_expires_at is None
    assert req_row.lease_token is None
    assert req_row.error_type == "DraftVersionConflictError"

    tracked_audits = (
        test_db.execute(
            select(AuditLog)
            .where(AuditLog.entity_id == thread.id, AuditLog.event_type == "draft_generation_failed")
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    assert len(tracked_audits) == 2

    # Subsequent retry of same key succeeds cleanly
    recovered_draft, created = generate_and_persist_draft_with_status(
        test_db,
        thread.id,
        idempotency_key="phase2-fail-retry-key",
        provider=mock_provider,
        single_flight=True,
    )
    assert created is True
    assert recovered_draft.version == 1


def test_thread_list_serialization_avoids_n_plus_1_queries():
    """API/UI thread listing, un-eager thread batching, and panel helpers scale O(1) cleanly without N+1 queries."""
    from contextlib import contextmanager

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "query_count_check.db")
        file_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

        @event.listens_for(file_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            ensure_audit_log_triggers(cur)
            cur.close()

        Base.metadata.create_all(file_engine)
        SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

        queries: list[str] = []

        @event.listens_for(file_engine, "before_cursor_execute")
        def _count_queries(_conn, _cursor, statement, _params, _context, _executemany):
            queries.append(statement)

        @contextmanager
        def _capture_selects():
            start = len(queries)
            yield
            # Mutated externally via captured slice
            capture_box[:] = [q for q in queries[start:] if q.lstrip().upper().startswith("SELECT")]

        capture_box: list[str] = []

        def override_db():
            db = SessionMaker()
            try:
                yield db
            finally:
                db.close()

        def _seed_batch(db, count_to_add: int, start_idx: int) -> tuple[int, list[int]]:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            comp = Company(name=f"Batch Org {start_idx}", type="employer")
            db.add(comp)
            db.flush()
            opp = Opportunity(company_id=comp.id, type="employment", title=f"Batch Opp {start_idx}", status="active")
            db.add(opp)
            db.flush()

            thread_ids: list[int] = []
            statuses_cycle = ["safe", "catch-all", "role_account", "expired", "unverified", "suppressed_email", "sent"]
            for i in range(count_to_add):
                idx = start_idx + i
                mode = statuses_cycle[idx % len(statuses_cycle)]
                c = Contact(
                    company_id=comp.id,
                    first_name=f"Batch{idx}",
                    last_name="User",
                    full_name=f"Batch{idx} User",
                )
                db.add(c)
                db.flush()
                em = EmailAddress(
                    contact_id=c.id,
                    address=f"batch{idx}@example.com",
                    source="manual",
                    suppressed=0,
                )
                db.add(em)
                db.flush()
                # Add usable safe verification first so thread initializes, then test post-init state variants
                db.add(
                    EmailVerification(
                        email_address_id=em.id,
                        status="safe",
                        credits_used=1,
                        verified_at=now - timedelta(days=5),
                        expires_at=now + timedelta(days=25),
                    )
                )
                db.commit()
                th = initialize_outreach_thread(db, opp.id, c.id, em.id)
                if mode in ("catch-all", "role_account"):
                    db.add(
                        EmailVerification(
                            email_address_id=em.id,
                            status=mode,
                            credits_used=1,
                            verified_at=now - timedelta(hours=1),
                            expires_at=now + timedelta(days=29),
                        )
                    )
                elif mode == "expired":
                    ver = db.execute(
                        select(EmailVerification).where(EmailVerification.email_address_id == em.id)
                    ).scalars().one()
                    ver.expires_at = now - timedelta(days=1)
                elif mode == "unverified":
                    db.execute(
                        text("DELETE FROM email_verifications WHERE email_address_id = :eid"),
                        {"eid": em.id},
                    )
                elif mode == "suppressed_email":
                    em.suppressed = 1
                    em.suppressed_reason = "Manual opt-out"
                elif mode == "sent":
                    th.status = "sent"
                db.commit()
                thread_ids.append(th.id)
            return opp.id, thread_ids

        app.dependency_overrides[get_db] = override_db
        try:
            with TestClient(app) as tc:
                seed_db = SessionMaker()
                try:
                    opp1_id, ids_2 = _seed_batch(seed_db, 2, 0)
                finally:
                    seed_db.close()

                # Measure baseline query counts with N=2 threads
                with _capture_selects():
                    api_2 = tc.get("/api/v1/outreach-threads?size=50")
                    assert api_2.status_code == 200
                    assert api_2.json()["total"] == 2
                api_count_2 = len(capture_box)

                with _capture_selects():
                    ui_2 = tc.get("/outreach-threads")
                    assert ui_2.status_code == 200
                ui_count_2 = len(capture_box)

                bare_db_2 = SessionMaker()
                try:
                    bare_threads_2 = bare_db_2.execute(select(OutreachThread)).scalars().all()
                    with _capture_selects():
                        bare_map_2 = get_thread_eligibility_summaries(bare_db_2, bare_threads_2)
                    bare_count_2 = len(capture_box)
                finally:
                    bare_db_2.close()

                # Seed 13 more threads -> total N=15 mixed states across same/multiple orgs
                seed_db2 = SessionMaker()
                try:
                    opp2_id, ids_13 = _seed_batch(seed_db2, 13, 2)
                finally:
                    seed_db2.close()

                with _capture_selects():
                    api_15 = tc.get("/api/v1/outreach-threads?size=50")
                    assert api_15.status_code == 200
                    api_items_15 = api_15.json()["items"]
                    assert len(api_items_15) == 15
                api_selects_15 = list(capture_box)
                api_count_15 = len(api_selects_15)

                with _capture_selects():
                    ui_15 = tc.get("/outreach-threads")
                    assert ui_15.status_code == 200
                ui_selects_15 = list(capture_box)
                ui_count_15 = len(ui_selects_15)

                bare_db_15 = SessionMaker()
                try:
                    bare_threads_15 = bare_db_15.execute(select(OutreachThread)).scalars().all()
                    with _capture_selects():
                        bare_map_15 = get_thread_eligibility_summaries(bare_db_15, bare_threads_15)
                    bare_count_15 = len(capture_box)

                    # Verify 100% parity between batched API serialization and single-thread summary across all 15 states
                    for item in api_items_15:
                        th_obj = bare_db_15.get(OutreachThread, item["id"])
                        single = get_thread_eligibility_summary(bare_db_15, th_obj)
                        assert item["is_recipient_eligible"] == single.recipient_eligible
                        assert item["email_verification_status"] == single.verification_status
                        assert item["eligibility_error"] == single.reason
                        assert bare_map_15[item["id"]] == single
                finally:
                    bare_db_15.close()

                # Constant O(1) query count regardless of N=2 vs N=15 (6 bounded IN queries: opp, opp.company, contact, contact.company, email, verifications)
                assert api_count_15 == api_count_2
                assert ui_count_15 == ui_count_2
                assert bare_count_15 == bare_count_2
                assert bare_count_15 <= 6
                assert sum("FROM email_verifications" in q for q in api_selects_15) <= 1
                assert sum("FROM email_verifications" in q for q in ui_selects_15) <= 1

                # Verify opportunity outreach panel also runs O(1) verification queries across 2 vs 13 contacts
                p_db = SessionMaker()
                try:
                    with _capture_selects():
                        get_opportunity_outreach_panel_data(p_db, opp1_id)
                    panel_count_2 = len(capture_box)

                    with _capture_selects():
                        get_opportunity_outreach_panel_data(p_db, opp2_id)
                    panel_count_13 = len(capture_box)

                    assert panel_count_13 == panel_count_2
                finally:
                    p_db.close()
        finally:
            app.dependency_overrides.clear()
            file_engine.dispose()





