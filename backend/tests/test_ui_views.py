"""Tests for server-rendered local web UI endpoints."""

from datetime import timedelta
import hashlib
import re

from app.database import utc_now_naive
from app.models.approval import Approval
from app.models.draft import Draft
from app.models.outreach_thread import OutreachThread
from app.models.send_attempt import SendAttempt
from app.schemas.company import CompanyCreate
from app.schemas.opportunity import OpportunityCreate
from app.schemas.contact import ContactCreate, EmailAddressCreate
from app.services.organization_service import create_company, create_opportunity
from app.services.contact_service import create_contact, add_email_address


def test_dashboard_view(client, test_db):
    """Verify GET / renders dashboard with 200 OK and expected content."""
    response = client.get("/")
    assert response.status_code == 200
    assert "Tandora" in response.text
    assert "Dashboard" in response.text
    assert "Total Contacts" in response.text
    assert "Daily Quota Used" in response.text


def test_organizations_views(client, test_db):
    """Verify organization list, new form, create action, detail, and suppression toggle."""
    # List view
    r = client.get("/organizations")
    assert r.status_code == 200
    assert "Organizations" in r.text

    # New form view
    r = client.get("/organizations/new")
    assert r.status_code == 200
    assert "Create New Organization" in r.text

    # Create submission
    r = client.post(
        "/organizations/new",
        data={
            "name": "Wayne Enterprises",
            "type": "employer",
            "industry": "Defense",
            "website": "https://waynecorp.com",
            "description": "Multinational conglomerate",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    redirect_url = r.headers["location"]

    # Detail view
    r = client.get(redirect_url)
    assert r.status_code == 200
    assert "Wayne Enterprises" in r.text
    assert "Defense" in r.text

    company_id = int(redirect_url.split("/")[-1])

    # Suppress action
    r = client.post(
        f"/organizations/{company_id}/suppress",
        data={"suppressed": 1, "reason": "Testing suppression"},
        follow_redirects=False,
    )
    assert r.status_code == 303

    # Check detail view after suppression
    r = client.get(f"/organizations/{company_id}")
    assert r.status_code == 200
    assert "Organization Suppressed" in r.text


def test_opportunities_views(client, test_db):
    """Verify opportunities list, new form, create action, and detail view."""
    comp = create_company(test_db, CompanyCreate(name="Stark Industries"))
    test_db.commit()

    # List view
    r = client.get("/opportunities")
    assert r.status_code == 200

    # New form view
    r = client.get("/opportunities/new")
    assert r.status_code == 200
    assert "Create New Opportunity" in r.text

    # Create submission
    r = client.post(
        "/opportunities/new",
        data={
            "company_id": comp.id,
            "title": "Lead Robotics Architect",
            "type": "employment",
            "status": "active",
            "description": "Building autonomous systems",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    redirect_url = r.headers["location"]

    # Detail view
    r = client.get(redirect_url)
    assert r.status_code == 200
    assert "Lead Robotics Architect" in r.text
    assert "Stark Industries" in r.text


def test_contacts_views_and_actions(client, test_db):
    """Verify contacts list, new form, create action, detail, sub-actions, and suppression."""
    comp = create_company(test_db, CompanyCreate(name="Cyberdyne Systems"))
    test_db.commit()

    # List view
    r = client.get("/contacts")
    assert r.status_code == 200
    assert "Contacts &amp; Decision-Makers" in r.text or "Contacts" in r.text

    # New form view
    r = client.get("/contacts/new")
    assert r.status_code == 200
    assert "Create New Contact" in r.text

    # Create submission with email and phone
    r = client.post(
        "/contacts/new",
        data={
            "first_name": "Miles",
            "last_name": "Dyson",
            "company_id": comp.id,
            "headline": "Director of Special Projects",
            "linkedin_url": "https://www.linkedin.com/in/miles-dyson",
            "email_address": "miles.dyson@cyberdyne.com",
            "email_source": "ContactOut",
            "phone_number": "+1-555-019-3333",
            "phone_source": "manual",
            "notes": "Key architect",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    contact_url = r.headers["location"]
    contact_id = int(contact_url.split("/")[-1])

    # Detail view
    r = client.get(contact_url)
    assert r.status_code == 200
    assert "Miles" in r.text
    assert "Dyson" in r.text
    assert "miles.dyson@cyberdyne.com" in r.text
    assert "ContactOut" in r.text

    # Add second email address
    r = client.post(
        f"/contacts/{contact_id}/emails",
        data={"address": "m.dyson@personal.net", "source": "Apollo"},
        follow_redirects=False,
    )
    assert r.status_code == 303

    # Add phone number
    r = client.post(
        f"/contacts/{contact_id}/phones",
        data={"number": "+1-555-999-0000", "type": "work", "source": "Apollo"},
        follow_redirects=False,
    )
    assert r.status_code == 303

    # Verify both added in detail view
    r = client.get(contact_url)
    assert "m.dyson@personal.net" in r.text
    assert "+1-555-999-0000" in r.text

    # Suppress contact
    r = client.post(
        f"/contacts/{contact_id}/suppress",
        data={"suppressed": 1, "reason": "No longer in role"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.get(contact_url)
    assert "Contact Suppressed" in r.text


def test_suppressions_view(client, test_db):
    """Verify central suppressions view renders suppressed organizations, contacts, and emails."""
    comp = create_company(test_db, CompanyCreate(name="Suppressed Corp"))
    contact, _ = create_contact(test_db, ContactCreate(first_name="Blocked", last_name="User"))
    email = add_email_address(test_db, contact.id, EmailAddressCreate(address="blocked@example.com"))
    test_db.commit()

    # Suppress them
    client.post(f"/organizations/{comp.id}/suppress", data={"suppressed": 1, "reason": "Org DNC"})
    client.post(f"/contacts/{contact.id}/suppress", data={"suppressed": 1, "reason": "Person opt-out"})
    client.post(f"/contacts/{contact.id}/emails/{email.id}/suppress", data={"suppressed": 1, "reason": "Bounced"})

    r = client.get("/suppressions")
    assert r.status_code == 200
    assert "Multi-Level Suppressions" in r.text
    assert "Suppressed Corp" in r.text
    assert "Blocked User" in r.text
    assert "blocked@example.com" in r.text


def test_dashboard_daily_sends_counts_accepted_and_sending_attempts(client, test_db):
    """Dashboard daily quota count includes today's 'accepted' and 'sending' attempts only."""
    comp = create_company(test_db, CompanyCreate(name="Quota Corp"))
    contact, _ = create_contact(test_db, ContactCreate(company_id=comp.id, first_name="Alex", last_name="Lee"))
    email = add_email_address(test_db, contact.id, EmailAddressCreate(address="alex@quotacorp.example"))

    now = utc_now_naive()
    # One attempt per thread because Stage 5 enforces one live active/accepted initial attempt per thread.
    cases = [
        ("accepted", "accepted", 1, now),                      # Counted
        ("sending", None, 1, now),                             # Counted
        ("pending", None, 0, now),                             # Excluded (status)
        ("failed", "failed", 1, now),                          # Excluded (status)
        ("accepted", "accepted", 1, now - timedelta(days=1)),  # Excluded (yesterday)
    ]

    for idx, (attempt_status, outcome, dispatch_started, created_at) in enumerate(cases, start=1):
        opp = create_opportunity(
            test_db,
            OpportunityCreate(company_id=comp.id, type="employment", title=f"Role {idx}"),
        )
        thread = OutreachThread(
            opportunity_id=opp.id,
            contact_id=contact.id,
            selected_email_address_id=email.id,
            status="draft",
        )
        test_db.add(thread)
        test_db.flush()

        draft = Draft(
            outreach_thread_id=thread.id,
            version=1,
            draft_type="initial",
            subject=f"Hello Alex {idx}",
            body="Paragraph one.\n\nParagraph two.\n\nParagraph three.",
            is_edited=0,
        )
        test_db.add(draft)
        test_db.flush()

        approval = Approval(
            draft_id=draft.id,
            outreach_thread_id=thread.id,
            selected_email_address_id=email.id,
            draft_type="initial",
            status="active",
            approved_content_hash=hashlib.sha256(f"approved-{idx}".encode("utf-8")).hexdigest(),
            recipient_address=email.address.lower(),
            subject_snapshot=draft.subject,
            body_snapshot=draft.body,
            approved_at=now,
        )
        test_db.add(approval)
        test_db.flush()

        test_db.add(
            SendAttempt(
                outreach_thread_id=thread.id,
                draft_id=draft.id,
                approval_id=approval.id,
                idempotency_key=hashlib.sha256(f"idem-{idx}".encode("utf-8")).hexdigest(),
                draft_type="initial",
                request_fingerprint=hashlib.sha256(f"fp-{idx}".encode("utf-8")).hexdigest(),
                provider="mock_live",
                status=attempt_status,
                delivery_outcome=outcome,
                dispatch_started=dispatch_started,
                attempt_number=1,
                recipient_address=email.address.lower(),
                dry_run=0,
                created_at=created_at,
            )
        )

    test_db.commit()

    response = client.get("/")
    assert response.status_code == 200
    assert re.search(r"Daily Quota Used</div>\s*<div class=\"value\">2 / 20</div>", response.text)
