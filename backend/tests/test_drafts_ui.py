"""Automated UI, Security, XSS, and CSP Compliance Tests for Stage 4 Task 4."""

from datetime import datetime, timedelta, timezone
import json
import re
from unittest.mock import MagicMock, patch

import pytest

from app.config import Settings
from app.models.capture import Capture
from app.models.company import Company
from app.models.contact import Contact
from app.models.draft import Draft
from app.models.email_address import EmailAddress
from app.models.email_verification import EmailVerification
from app.models.linkedin_post import LinkedInPost
from app.models.opportunity import Opportunity
from app.models.opportunity_contact import OpportunityContact
from app.services.draft_service import generate_and_persist_draft, initialize_outreach_thread


def _three_paragraph_body(marker: str = "real-time telemetry pipelines") -> str:
    return (
        f"Hi Maya, your engineering team's work on {marker} caught my attention.\n\n"
        "As connected fleets grow across multiple sites, preserving reliable data ingestion can become difficult.\n\n"
        "I specialize in resilient Python systems and would welcome a brief conversation."
    )


def _mock_httpx_success(payload: dict) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = payload
    mock_resp.raise_for_status.return_value = None
    mock_client_cm = MagicMock()
    mock_client_cm.__enter__.return_value.post.return_value = mock_resp
    mock_client_cm.__exit__.return_value = False
    return mock_client_cm


def _seed_ui_scenario(
    db,
    *,
    verification_status: str = "safe",
    suppressed_contact: bool = False,
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    comp = Company(
        name="Vertex Robotics",
        industry="Automation",
        website="https://vertexrobotics.example.com",
        description="Industrial vision and robotic fulfillment systems.",
    )
    db.add(comp)
    db.flush()

    opp = Opportunity(
        company_id=comp.id,
        type="employment",
        title="Staff Automation Engineer",
        description="Own multi-warehouse telemetry and coordination services.",
        source_url="https://vertexrobotics.example.com/careers/staff-automation",
        status="active",
    )
    db.add(opp)
    db.flush()

    contact = Contact(
        company_id=comp.id,
        first_name="Maya",
        last_name="Patel",
        full_name="Maya Patel",
        headline="Director of Robotics",
        notes="Interested in local-first observability tooling.",
        suppressed=1 if suppressed_contact else 0,
    )
    db.add(contact)
    db.flush()

    db.add(OpportunityContact(opportunity_id=opp.id, contact_id=contact.id))

    email_obj = EmailAddress(
        contact_id=contact.id,
        address="maya.patel@vertexrobotics.example.com",
        source="manual",
        is_primary=1,
    )
    db.add(email_obj)
    db.flush()

    if verification_status is not None:
        db.add(
            EmailVerification(
                email_address_id=email_obj.id,
                status=verification_status,
                credits_used=1,
                verified_at=now - timedelta(days=1),
                expires_at=now + timedelta(days=30),
            )
        )

    capture = Capture(
        capture_type="linkedin_post",
        page_type="linkedin_post",
        source_url="https://www.linkedin.com/posts/maya-patel-vertex",
        raw_payload="{}",
        company_id=comp.id,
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
            post_url="https://www.linkedin.com/posts/maya-patel-vertex",
            author_headline="Director of Robotics",
            post_text="Scaling warehouse telemetry pipelines this quarter.",
        )
    )
    db.commit()
    return comp, opp, contact, email_obj


def _assert_csp_compliant_html(html: str) -> None:
    """Assert Task 4 views contain no inline <script> blocks, inline styles, or inline event handlers."""
    scripts = re.findall(r"<script\b([^>]*)>", html, flags=re.IGNORECASE)
    for attrs in scripts:
        assert 'src="/static/js/outreach.js"' in attrs, f"Disallowed script tag found: <script {attrs}>"
    # No inline JavaScript between <script ...> and </script>
    for match in re.finditer(r"<script\b[^>]*>(.*?)</script>", html, flags=re.IGNORECASE | re.DOTALL):
        assert match.group(1).strip() == "", f"Inline script body detected: {match.group(1)!r}"
    # No inline CSS style="..." attributes or inline event handlers on Task 4 pages
    assert not re.search(r"\bstyle\s*=", html, flags=re.IGNORECASE)
    assert not re.search(r"\bon[a-z]+\s*=", html, flags=re.IGNORECASE)


def test_ui_navigation_and_outreach_threads_index(client, test_db):
    """Dashboard and nav link to /outreach-threads; index lists and filters threads."""
    dash = client.get("/")
    assert dash.status_code == 200
    assert 'href="/outreach-threads"' in dash.text
    assert "Outreach Threads" in dash.text

    _, opp, contact, email_obj = _seed_ui_scenario(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    index_resp = client.get("/outreach-threads")
    assert index_resp.status_code == 200
    assert "Outreach Threads &amp; Draft Workspace" in index_resp.text
    assert "Staff Automation Engineer" in index_resp.text
    assert "Maya Patel" in index_resp.text
    assert "maya.patel@vertexrobotics.example.com" in index_resp.text
    assert f'/outreach-threads/{thread.id}"' in index_resp.text
    _assert_csp_compliant_html(index_resp.text)

    # Filter by status works cleanly
    sent_filtered = client.get("/outreach-threads?status=sent")
    assert sent_filtered.status_code == 200
    assert "No outreach threads found." in sent_filtered.text


def test_ui_opportunity_and_contact_entry_points_and_thread_init(client, test_db):
    """Opportunity and contact pages expose eligible emails, initialize threads, and guard conflicts."""
    _, opp, contact, email_obj = _seed_ui_scenario(test_db)

    alt_email = EmailAddress(
        contact_id=contact.id,
        address="maya.alt@vertexrobotics.example.com",
        source="manual",
        is_primary=0,
    )
    test_db.add(alt_email)
    test_db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    test_db.add(
        EmailVerification(
            email_address_id=alt_email.id,
            status="safe",
            credits_used=1,
            verified_at=now,
            expires_at=now + timedelta(days=30),
        )
    )
    test_db.commit()

    opp_page = client.get(f"/opportunities/{opp.id}")
    assert opp_page.status_code == 200
    assert "Outreach Threads &amp; Eligible Contacts" in opp_page.text
    assert "Start Outreach Thread" in opp_page.text

    contact_page = client.get(f"/contacts/{contact.id}")
    assert contact_page.status_code == 200
    assert "Start New Outreach Thread" in contact_page.text

    # Initialize from Opportunity UI form
    init_post = client.post(
        "/outreach-threads",
        data={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": email_obj.id,
            "source_page": "opportunity",
        },
        follow_redirects=False,
    )
    assert init_post.status_code == 303
    location = init_post.headers["location"]
    assert location.startswith("/outreach-threads/")
    assert "notice=thread_created" in location

    # Follow redirect into thread workspace
    ws = client.get(location)
    assert ws.status_code == 200
    assert "Outreach thread initialized and recipient email locked." in ws.text
    assert "Vertex Robotics" in ws.text
    assert "Industrial vision and robotic fulfillment systems." in ws.text
    _assert_csp_compliant_html(ws.text)

    # Attempting to initialize again with a DIFFERENT email shows 409 error alert without mutating recipient
    conflict_post = client.post(
        "/outreach-threads",
        data={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": alt_email.id,
            "source_page": "opportunity",
        },
        follow_redirects=False,
    )
    assert conflict_post.status_code == 409
    assert "Outreach Action Failed:" in conflict_post.text
    assert "already exists" in conflict_post.text


def test_ui_workspace_generation_error_preservation_and_manual_edit_workflow(client, test_db):
    """UI workspace generates AI drafts, preserves instructions on error, and edits create vN+1 immutably."""
    _, opp, contact, email_obj = _seed_ui_scenario(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    gemini_settings = Settings(
        llm_provider="gemini",
        gemini_api_key="test-key",
        gemini_model="gemini-3.5-flash-lite",
    )

    # 1. Failed generation returns error banner AND preserves entered custom instructions
    bad_settings = Settings(llm_provider="gemini", gemini_api_key=None)
    with patch("app.integrations.gemini.get_settings", return_value=bad_settings), patch(
        "app.providers.llm_factory.get_settings", return_value=bad_settings
    ):
        failed_gen = client.post(
            f"/outreach-threads/{thread.id}/drafts/generate",
            data={
                "draft_type": "initial",
                "followup_number": "",
                "provider": "gemini",
                "custom_instructions": "Keep tone direct and concise please",
            },
            follow_redirects=False,
        )
    assert failed_gen.status_code == 400
    assert "Generation / Eligibility Error:" in failed_gen.text
    assert "Keep tone direct and concise please" in failed_gen.text

    # 2. Successful AI draft generation from UI
    ai_json = json.dumps(
        {
            "subject": "Thoughts on warehouse telemetry at Vertex",
            "body": _three_paragraph_body("warehouse fulfillment telemetry"),
        }
    )
    with patch("app.integrations.gemini.get_settings", return_value=gemini_settings), patch(
        "app.providers.llm_factory.get_settings", return_value=gemini_settings
    ), patch(
        "app.integrations.gemini.httpx.Client",
        return_value=_mock_httpx_success(
            {"candidates": [{"content": {"parts": [{"text": ai_json}]}}]}
        ),
    ):
        gen_post = client.post(
            f"/outreach-threads/{thread.id}/drafts/generate",
            data={
                "draft_type": "initial",
                "followup_number": "",
                "provider": "",
                "custom_instructions": "Focus on warehouse fulfillment telemetry",
            },
            follow_redirects=False,
        )

    assert gen_post.status_code == 303
    assert "notice=draft_generated" in gen_post.headers["location"]

    ws_after_gen = client.get(gen_post.headers["location"])
    assert ws_after_gen.status_code == 200
    assert "Generated new initial draft version v1." in ws_after_gen.text
    assert "Thoughts on warehouse telemetry at Vertex" in ws_after_gen.text

    v1 = test_db.query(Draft).filter_by(outreach_thread_id=thread.id, version=1).one()
    detail_url = f"/outreach-threads/{thread.id}/drafts/{v1.id}"
    detail_page = client.get(detail_url)
    assert detail_page.status_code == 200
    assert "Redacted Prompt Metadata" in detail_page.text
    assert "Focus on warehouse fulfillment telemetry" not in detail_page.text
    _assert_csp_compliant_html(detail_page.text)

    # 3. Validation failure on edit (no-op identical edit & bad paragraph count) returns 422 & preserves user input
    noop_edit = client.post(
        f"{detail_url}/edit",
        data={"subject": v1.subject, "body": v1.body},
        follow_redirects=False,
    )
    assert noop_edit.status_code == 422
    assert "identical" in noop_edit.text.lower()

    bad_para_edit = client.post(
        f"{detail_url}/edit",
        data={
            "subject": "Preserved Edited Subject Line",
            "body": "Only one paragraph which is invalid even if it exceeds fifty characters total length.",
        },
        follow_redirects=False,
    )
    assert bad_para_edit.status_code == 422
    assert "Preserved Edited Subject Line" in bad_para_edit.text
    assert "Only one paragraph which is invalid" in bad_para_edit.text

    # 4. Valid manual edit creates v2 with is_edited=1, null LLM metadata, and leaves v1 unchanged
    edited_body = (
        "Hi Maya, thank you for sharing Vertex Robotics updates on multi-site telemetry.\n\n"
        "Scaling coordination pipelines across regional hubs often raises reliability trade-offs.\n\n"
        "Happy to share patterns that have kept queue latency predictable for our teams."
    )
    valid_edit = client.post(
        f"{detail_url}/edit",
        data={"subject": "Following up on Vertex telemetry scale", "body": edited_body},
        follow_redirects=False,
    )
    assert valid_edit.status_code == 303
    v2_location = valid_edit.headers["location"]
    assert "notice=draft_edited" in v2_location

    v2_page = client.get(v2_location)
    assert v2_page.status_code == 200
    assert "MANUALLY EDITED" in v2_page.text
    assert "None (Manual Edit)" in v2_page.text
    assert "Following up on Vertex telemetry scale" in v2_page.text
    _assert_csp_compliant_html(v2_page.text)

    test_db.expire_all()
    reloaded_v1 = test_db.get(Draft, v1.id)
    assert reloaded_v1.subject == "Thoughts on warehouse telemetry at Vertex"
    assert reloaded_v1.is_edited == 0
    assert reloaded_v1.llm_provider == "gemini"


def test_ui_and_api_static_assets_csp_csrf_host_and_xss_protection(client, test_db):
    """Verify external CSS/JS assets, CSRF/Host rejection, no Stage 5 routes, and strict XSS escaping."""
    # External JS & CSS load cleanly with 200
    js_resp = client.get("/static/js/outreach.js")
    assert js_resp.status_code == 200
    assert "data-outreach-form" in js_resp.text

    css_resp = client.get("/static/css/style.css")
    assert css_resp.status_code == 200
    assert ".workspace-split" in css_resp.text

    # XSS payloads across context, draft content, and URL fields
    xss = "<script>alert('xss')</script>"
    js_url = "javascript:alert('xss')"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    comp = Company(
        name=f"Acme {xss}",
        website=js_url,
        description=f"Desc {xss}",
    )
    test_db.add(comp)
    test_db.flush()

    opp = Opportunity(
        company_id=comp.id,
        type="consulting",
        title=f"Lead {xss}",
        description=f"Scope {xss}",
        source_url=js_url,
        status="active",
    )
    test_db.add(opp)
    test_db.flush()

    contact = Contact(
        company_id=comp.id,
        first_name="Alice",
        last_name=xss,
        full_name=f"Alice {xss}",
        headline=xss,
        notes=f"Note {xss}",
    )
    test_db.add(contact)
    test_db.flush()

    email_obj = EmailAddress(contact_id=contact.id, address="alice@acme.example.com", source="manual")
    test_db.add(email_obj)
    test_db.flush()
    test_db.add(
        EmailVerification(
            email_address_id=email_obj.id,
            status="safe",
            credits_used=1,
            verified_at=now,
            expires_at=now + timedelta(days=30),
        )
    )
    xss_capture = Capture(
        capture_type="linkedin_post",
        page_type="linkedin_post",
        source_url="https://www.linkedin.com/feed/update/urn:li:activity:99",
        raw_payload="{}",
        company_id=comp.id,
        contact_id=contact.id,
        opportunity_id=opp.id,
        captured_at=now,
    )
    test_db.add(xss_capture)
    test_db.flush()

    test_db.add(
        LinkedInPost(
            capture_id=xss_capture.id,
            author_name=contact.full_name,
            author_contact_id=contact.id,
            opportunity_id=opp.id,
            post_url=js_url,
            author_headline=xss,
            post_text=f"Post {xss}",
        )
    )
    test_db.commit()

    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)
    mock_provider = MagicMock()
    mock_provider.model = "gemini-3.5-flash-lite"
    mock_provider.generate.return_value = MagicMock(
        text=json.dumps({"subject": f"Hello {xss}", "body": _three_paragraph_body(xss)}),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    draft = generate_and_persist_draft(test_db, thread.id, provider=mock_provider)

    # Check workspace XSS escaping & javascript: URL blocking
    ws = client.get(f"/outreach-threads/{thread.id}?notice=<script>alert(1)</script>")
    assert ws.status_code == 200
    assert xss not in ws.text
    assert "<script>alert(1)</script>" not in ws.text
    assert 'href="javascript:' not in ws.text.lower()
    assert "script-src 'self'" in ws.headers["Content-Security-Policy"]
    _assert_csp_compliant_html(ws.text)

    draft_view = client.get(f"/outreach-threads/{thread.id}/drafts/{draft.id}")
    assert draft_view.status_code == 200
    assert xss not in draft_view.text
    _assert_csp_compliant_html(draft_view.text)

    # CSRF & Host validation across API and UI mutation endpoints
    assert (
        client.get("/outreach-threads", headers={"Host": "evil.attacker.local"}).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/outreach-threads",
            json={
                "opportunity_id": opp.id,
                "contact_id": contact.id,
                "selected_email_address_id": email_obj.id,
            },
            headers={"Origin": "https://evil.example.com"},
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/v1/drafts/{draft.id}",
            json={"subject": "CSRF blocked subject", "body": _three_paragraph_body()},
            headers={"Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/outreach-threads/{thread.id}/drafts/{draft.id}/edit",
            data={"subject": "CSRF blocked form edit", "body": _three_paragraph_body()},
            headers={"Origin": "https://evil.example.com"},
        ).status_code
        == 403
    )

    # Out-of-scope Stage 5 actions do not exist in UI/API
    assert "Approved Draft" not in draft_view.text
    assert "Approve Draft" not in draft_view.text
    assert "Send Email" not in draft_view.text
    assert client.post(f"/api/v1/drafts/{draft.id}/approve").status_code == 404


def test_ui_threads_index_all_canonical_statuses_scope_preservation_and_counts(client, test_db):
    """UI threads index renders all 7 canonical filters, accurate All count, scope preservation, and 422 on unknown."""
    opp_a = Opportunity(
        company_id=None,
        type="consulting",
        title="Opp Alpha",
        status="active",
    )
    opp_b = Opportunity(
        company_id=None,
        type="employment",
        title="Opp Beta",
        status="active",
    )
    comp = Company(name="Status Filter Corp", type="employer")
    test_db.add(comp)
    test_db.flush()
    opp_a.company_id = comp.id
    opp_b.company_id = comp.id
    test_db.add_all([opp_a, opp_b])
    test_db.flush()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    statuses = ["draft", "approved", "sent", "replied", "bounced", "suppressed", "closed"]
    for idx, status_name in enumerate(statuses):
        c = Contact(
            company_id=comp.id,
            first_name=f"User{idx}",
            last_name="FilterTest",
            full_name=f"User{idx} FilterTest",
        )
        test_db.add(c)
        test_db.flush()
        em = EmailAddress(contact_id=c.id, address=f"user{idx}@filtertest.example.com", source="manual")
        test_db.add(em)
        test_db.flush()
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
        target_opp = opp_a if idx < 5 else opp_b
        th = initialize_outreach_thread(test_db, target_opp.id, c.id, em.id)
        th.status = status_name
        test_db.commit()

    # Check All canonical status buttons appear & All shows total (7)
    base_idx = client.get("/outreach-threads")
    assert base_idx.status_code == 200
    assert "All (7)" in base_idx.text
    for st_name in statuses:
        assert f'href="/outreach-threads?status={st_name}"' in base_idx.text
        assert f">{st_name.capitalize()}</a>" in base_idx.text
        assert f"badge-status-{st_name}" in base_idx.text

    # Filtering by a specific status MUST still keep All (7) unfiltered!
    for st_idx, st_name in enumerate(statuses):
        filtered = client.get(f"/outreach-threads?status={st_name}")
        assert filtered.status_code == 200
        assert "All (7)" in filtered.text
        assert f"User{st_idx} FilterTest" in filtered.text
        for other_idx, _ in enumerate(statuses):
            if other_idx != st_idx:
                assert f"User{other_idx} FilterTest" not in filtered.text
        _assert_csp_compliant_html(filtered.text)

    # Preserves opportunity_id across all status links and shows accurate opportunity-scoped All count (5)
    scoped = client.get(f"/outreach-threads?opportunity_id={opp_a.id}&status=bounced")
    assert scoped.status_code == 200
    assert "All (5)" in scoped.text
    assert "Clear Scope Filters (7 total)" in scoped.text
    assert "User4 FilterTest" in scoped.text
    assert "User5 FilterTest" not in scoped.text
    assert f'href="/outreach-threads?status=replied&amp;opportunity_id={opp_a.id}"' in scoped.text

    # Preserves contact_id filter as well
    first_contact_id = test_db.query(Contact).filter_by(first_name="User0").one().id
    contact_scoped = client.get(f"/outreach-threads?contact_id={first_contact_id}&status=DRAFT")
    assert contact_scoped.status_code == 200
    assert "All (1)" in contact_scoped.text
    assert f'href="/outreach-threads?status=approved&amp;contact_id={first_contact_id}"' in contact_scoped.text

    # Reject unsupported status cleanly with HTTP 422 alert banner
    bad = client.get("/outreach-threads?status=not_valid_status")
    assert bad.status_code == 422
    assert "Unsupported outreach thread status" in bad.text


def test_ui_idempotency_key_replay_and_sequential_regeneration(client, test_db):
    """UI hidden idempotency_key prevents duplicate versions on double-POST and allows sequential v2."""
    _, opp, contact, email_obj = _seed_ui_scenario(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    ws1 = client.get(f"/outreach-threads/{thread.id}")
    assert ws1.status_code == 200
    match = re.search(r'<input type="hidden" name="idempotency_key" value="([^"]+)"', ws1.text)
    assert match is not None
    key_1 = match.group(1)

    settings = Settings(llm_provider="gemini", gemini_api_key="test-key")
    llm_calls = 0

    def _post(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        r = MagicMock()
        r.status_code = 200
        r.raise_for_status.return_value = None
        r.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": json.dumps({"subject": f"UI Keyed Draft {llm_calls}", "body": _three_paragraph_body(f"ui marker {llm_calls}")})}]}}
            ]
        }
        return r

    cm = MagicMock()
    cm.__enter__.return_value.post.side_effect = _post
    cm.__exit__.return_value = False

    with (
        patch("app.integrations.gemini.get_settings", return_value=settings),
        patch("app.providers.llm_factory.get_settings", return_value=settings),
        patch("app.integrations.gemini.httpx.Client", return_value=cm),
    ):
        first_submit = client.post(
            f"/outreach-threads/{thread.id}/drafts/generate",
            data={
                "draft_type": "initial",
                "followup_number": "",
                "provider": "gemini",
                "custom_instructions": "",
                "idempotency_key": key_1,
            },
            follow_redirects=False,
        )
        assert first_submit.status_code == 303
        assert "notice=draft_generated" in first_submit.headers["location"]
        assert llm_calls == 1

        # Replaying same form key_1 returns existing v1 without extra LLM call or version
        dup_submit = client.post(
            f"/outreach-threads/{thread.id}/drafts/generate",
            data={
                "draft_type": "initial",
                "followup_number": "",
                "provider": "gemini",
                "custom_instructions": "",
                "idempotency_key": key_1,
            },
            follow_redirects=False,
        )
        assert dup_submit.status_code == 303
        assert "notice=draft_replayed" in dup_submit.headers["location"]
        assert llm_calls == 1

        # Loading workspace issues a NEW idempotency key for intentional sequential v2 regeneration
        ws2 = client.get(dup_submit.headers["location"])
        assert ws2.status_code == 200
        assert "duplicate submission prevented" in ws2.text
        match_2 = re.search(r'<input type="hidden" name="idempotency_key" value="([^"]+)"', ws2.text)
        assert match_2 is not None
        key_2 = match_2.group(1)
        assert key_2 != key_1

        second_submit = client.post(
            f"/outreach-threads/{thread.id}/drafts/generate",
            data={
                "draft_type": "initial",
                "followup_number": "",
                "provider": "gemini",
                "custom_instructions": "",
                "idempotency_key": key_2,
            },
            follow_redirects=False,
        )
        assert second_submit.status_code == 303
        assert "version=2" in second_submit.headers["location"]
        assert llm_calls == 2

    assert test_db.query(Draft).filter_by(outreach_thread_id=thread.id).count() == 2


def test_ui_contact_entry_followup_generation_and_suppressed_block_states(client, test_db):
    """Contact entry init, Ollama follow-up UI generation, and suppressed workspace disabling work cleanly."""
    _, opp, contact, email_obj = _seed_ui_scenario(test_db)

    # Initialize outreach thread from the Contact Detail page
    init_resp = client.post(
        "/outreach-threads",
        data={
            "opportunity_id": opp.id,
            "contact_id": contact.id,
            "selected_email_address_id": email_obj.id,
            "source_page": "contact",
        },
        follow_redirects=False,
    )
    assert init_resp.status_code == 303
    ws_url = init_resp.headers["location"].split("?")[0]
    thread_id = int(ws_url.split("/")[-1])

    # Generate Follow-up #1 using Ollama provider selector in UI
    settings = Settings(llm_provider="gemini", ollama_base_url="http://127.0.0.1:11434", ollama_model="llama3.2")
    fu_json = json.dumps(
        {
            "subject": "Quick follow-up regarding Vertex automation",
            "body": _three_paragraph_body("follow-up telemetry reliability"),
        }
    )
    with patch("app.integrations.ollama.get_settings", return_value=settings), patch(
        "app.providers.llm_factory.get_settings", return_value=settings
    ), patch(
        "app.integrations.ollama.httpx.Client",
        return_value=_mock_httpx_success({"response": fu_json}),
    ):
        fu_post = client.post(
            f"/outreach-threads/{thread_id}/drafts/generate",
            data={
                "draft_type": "followup",
                "followup_number": "1",
                "provider": "ollama",
                "custom_instructions": "",
            },
            follow_redirects=False,
        )
    assert fu_post.status_code == 303
    assert "draft_type=followup" in fu_post.headers["location"]
    assert "version=1" in fu_post.headers["location"]

    ws_after_fu = client.get(fu_post.headers["location"])
    assert ws_after_fu.status_code == 200
    assert "Generated new follow-up draft version v1." in ws_after_fu.text
    assert "Quick follow-up regarding Vertex automation" in ws_after_fu.text
    _assert_csp_compliant_html(ws_after_fu.text)

    # Suppress contact -> workspace shows BLOCKED banner and disables generation & editing
    contact.suppressed = 1
    test_db.commit()

    blocked_ws = client.get(f"/outreach-threads/{thread_id}")
    assert blocked_ws.status_code == 200
    assert "BLOCKED" in blocked_ws.text
    assert "suppressed from outreach" in blocked_ws.text.lower()
    assert 'data-loading-label="Generating AI Draft..."' in blocked_ws.text

    fu_draft = test_db.query(Draft).filter_by(outreach_thread_id=thread_id, draft_type="followup").one()
    blocked_detail = client.get(f"/outreach-threads/{thread_id}/drafts/{fu_draft.id}")
    assert blocked_detail.status_code == 200
    assert "Editing Blocked:" in blocked_detail.text


def test_ui_malicious_draft_content_escaped_across_all_templates(client, test_db):
    """Malicious HTML/script/attribute/SSTI payloads inside draft subject/body escape safely across all templates."""
    _, opp, contact, email_obj = _seed_ui_scenario(test_db)
    thread = initialize_outreach_thread(test_db, opp.id, contact.id, email_obj.id)

    malicious_subject = '"><svg/onload=alert(1)><img src=x onerror=alert(2)> Telemetry'
    malicious_body = (
        "Hi Maya, check this edge payload <img src=x onerror=alert(3)> for telemetry.\n\n"
        "Testing breakout </textarea><script>alert('xss_body')</script> plus \" autofocus onfocus=\"alert(4).\n\n"
        'Click <a href="javascript:alert(5)">here</a> regarding telemetry pipeline reliability.'
    )

    # Create AI-generated v1 + follow-up #1 through full service validation
    ai_provider = MagicMock()
    ai_provider.model = "gemini-3.5-flash-lite"
    ai_provider.generate.return_value = MagicMock(
        text=json.dumps({"subject": malicious_subject, "body": malicious_body}),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    v1 = generate_and_persist_draft(test_db, thread.id, draft_type="initial", provider=ai_provider)

    # Also test follow-up slot and raw persisted SSTI-like draft row (bypassing placeholder filter)
    fu_subject = '" autofocus onfocus="alert(99) </textarea> Followup Check'
    fu_body = (
        "Hi Maya, follow-up <script>alert('fu1')</script> payload check.\n\n"
        "Paragraph two tests <svg/onload=alert(88)> and quote breakout '\"'> handling.\n\n"
        "Closing paragraph verifying structural escaping across follow-up slots."
    )
    ai_provider.generate.return_value = MagicMock(
        text=json.dumps({"subject": fu_subject, "body": fu_body}),
        provider="gemini",
        model="gemini-3.5-flash-lite",
    )
    fu1 = generate_and_persist_draft(
        test_db, thread.id, draft_type="followup", followup_number=1, provider=ai_provider
    )

    ssti_draft = Draft(
        outreach_thread_id=thread.id,
        version=2,
        draft_type="initial",
        followup_number=None,
        subject='Attr " onmouseover="alert(11) {{1337*7331}}',
        body="Paragraph one {{1337*7331}} <script>alert(12)</script>.\n\nParagraph two </textarea><img src=x onerror=alert(13)>.\n\nParagraph three safely closes.",
        llm_provider=None,
        llm_model=None,
        generation_prompt=None,
        is_edited=1,
    )
    test_db.add(ssti_draft)
    test_db.commit()

    def _assert_safe_escaped_payloads(html: str) -> None:
        # Must never emit unescaped HTML elements or break <textarea>/<script> boundaries
        for raw_tag in ("<svg", "<img", "<script>alert", "</textarea><script", '<a href="javascript:'):
            assert raw_tag.lower() not in html.lower()
        assert "&lt;img src=x onerror=alert(" in html or "&lt;svg/onload=alert(" in html
        # Jinja2 must NOT evaluate SSTI expressions in draft text (1337 * 7331 = 9801547)
        assert "9801547" not in html
        assert "{{1337*7331}}" in html

    # 1. Threads index (threads.html)
    idx_resp = client.get("/outreach-threads")
    assert idx_resp.status_code == 200
    assert "script-src 'self'" in idx_resp.headers["Content-Security-Policy"]
    assert "<svg" not in idx_resp.text.lower()
    assert "<img" not in idx_resp.text.lower()

    # 2. Thread workspace (thread_detail.html)
    ws_resp = client.get(f"/outreach-threads/{thread.id}")
    assert ws_resp.status_code == 200
    assert "script-src 'self'" in ws_resp.headers["Content-Security-Policy"]
    _assert_safe_escaped_payloads(ws_resp.text)
    assert "&lt;/textarea&gt;&lt;img src=x onerror=alert(13)&gt;" in ws_resp.text
    assert "&lt;svg/onload=alert(1)&gt;" in ws_resp.text
    assert "&lt;script&gt;alert(&#39;fu1&#39;)&lt;/script&gt;" in ws_resp.text

    # 3. Draft detail & editor (draft_detail.html) on both v1 and SSTI edited v2
    detail_v1 = client.get(f"/outreach-threads/{thread.id}/drafts/{v1.id}")
    assert detail_v1.status_code == 200
    assert "script-src 'self'" in detail_v1.headers["Content-Security-Policy"]
    assert '&#34;&gt;&lt;svg/onload=alert(1)&gt;' in detail_v1.text
    assert "&lt;/textarea&gt;&lt;script&gt;alert(&#39;xss_body&#39;)&lt;/script&gt;" in detail_v1.text

    detail_v2 = client.get(f"/outreach-threads/{thread.id}/drafts/{ssti_draft.id}")
    assert detail_v2.status_code == 200
    _assert_safe_escaped_payloads(detail_v2.text)

    # 4. Validation-error form re-render (422) preserves malicious user form inputs safely escaped
    submitted_bad_subject = '" onmouseover="alert(9) {{1337*7331}}'
    submitted_bad_body = "Single paragraph without blank lines </textarea><script>alert('rerender')</script>"
    bad_edit = client.post(
        f"/outreach-threads/{thread.id}/drafts/{fu1.id}/edit",
        data={"subject": submitted_bad_subject, "body": submitted_bad_body},
        follow_redirects=False,
    )
    assert bad_edit.status_code == 422
    assert "</textarea><script>" not in bad_edit.text.lower()
    assert "&lt;/textarea&gt;&lt;script&gt;alert(&#39;rerender&#39;)&lt;/script&gt;" in bad_edit.text
    assert 'value="&#34; onmouseover=&#34;alert(9) {{1337*7331}}"' in bad_edit.text
    assert "9801547" not in bad_edit.text

