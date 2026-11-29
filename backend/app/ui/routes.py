"""Server-Rendered Local Web UI Routes."""

import logging
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse
import uuid
from fastapi import APIRouter, Depends, Form, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.config import MissingCredentialError, get_settings
from app.models.company import Company
from app.models.opportunity import Opportunity
from app.models.contact import Contact
from app.models.draft import Draft
from app.models.email_address import EmailAddress
from app.models.outreach_thread import OutreachThread
from app.models.phone_number import PhoneNumber
from app.models.audit_log import AuditLog
from app.models.send_attempt import SendAttempt
from app.models.app_config import AppConfig
from app.providers.llm_interface import LLMGenerationError

from app.schemas.company import CompanyCreate
from app.schemas.opportunity import OpportunityCreate
from app.schemas.contact import (
    ContactCreate,
    EmailAddressCreate,
    PhoneNumberCreate,
)
from app.services.organization_service import (
    create_company,
    get_company,
    list_companies,
    set_company_suppression,
    create_opportunity,
    get_opportunity,
    list_opportunities,
)
from app.services.contact_service import (
    create_contact,
    get_contact,
    list_contacts,
    set_contact_suppression,
    add_email_address,
    set_email_suppression,
    add_phone_number,
)
from app.services.verification_service import (
    verify_email_address,
    approve_catch_all,
    get_verification_stats,
)
from app.services.draft_service import (
    BODY_MAX_LENGTH,
    BODY_MIN_LENGTH,
    CANONICAL_THREAD_STATUSES,
    REQUIRED_PARAGRAPH_COUNT,
    SUBJECT_MAX_LENGTH,
    SUBJECT_MIN_LENGTH,
    DraftGenerationInProgressError,
    DraftIdempotencyConflictError,
    DraftValidationError,
    DraftVersionConflictError,
    InvalidThreadStatusError,
    OutreachEligibilityError,
    ThreadConflictError,
    assemble_context,
    count_outreach_threads,
    edit_and_persist_draft,
    generate_and_persist_draft_with_status,
    get_contact_outreach_panel_data,
    get_draft,
    get_opportunity_outreach_panel_data,
    get_outreach_thread,
    get_thread_eligibility_summaries,
    get_thread_eligibility_summary,
    initialize_outreach_thread_with_status,
    list_draft_versions,
    list_outreach_threads,
    normalize_thread_status_filter,
)

logger = logging.getLogger(__name__)

templates_path = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(templates_path))


def _safe_http_url(url: str | None) -> str | None:
    """Allow only http:// and https:// URLs in template anchor href attributes."""
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    try:
        parsed = urlparse(cleaned)
    except Exception:
        return None
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return cleaned
    return None


templates.env.filters["safe_http_url"] = _safe_http_url

router = APIRouter(include_in_schema=False)


def _sanitize_ui_error(message: str) -> str:
    """Remove control characters from domain exception text rendered in alerts."""
    return " ".join(str(message).replace("\r", " ").replace("\n", " ").split())[:500]


def _build_ui_notice(
    notice_key: str | None,
    *,
    draft_type: str | None = None,
    version: int | None = None,
) -> tuple[str, str] | None:
    """Resolve an allowlisted notice banner tuple (level, message) from fixed server copy."""
    if not notice_key:
        return None
    if notice_key == "thread_created":
        return ("success", "Outreach thread initialized and recipient email locked.")
    if notice_key == "thread_exists":
        return ("info", "Opened existing outreach thread for this opportunity and contact.")
    if notice_key == "draft_generated":
        type_label = "follow-up" if draft_type == "followup" else "initial"
        if version is not None and version >= 1:
            return ("success", f"Generated new {type_label} draft version v{version}.")
        return ("success", f"Generated new {type_label} AI draft version.")
    if notice_key == "draft_replayed":
        type_label = "follow-up" if draft_type == "followup" else "initial"
        if version is not None and version >= 1:
            return (
                "info",
                f"Returned existing {type_label} draft version v{version} (duplicate submission prevented).",
            )
        return ("info", f"Returned existing {type_label} AI draft version (duplicate submission prevented).")
    if notice_key == "draft_edited":
        if version is not None and version >= 1:
            return ("success", f"Saved manual edit as immutable draft version v{version}.")
        return ("success", "Saved manual edit as a new immutable draft version.")
    if notice_key == "thread_not_found":
        return ("danger", "Requested outreach thread was not found.")
    if notice_key == "draft_not_found":
        return ("danger", "Requested draft version was not found.")
    return None


def _parse_ui_followup_number(draft_type: str, raw_followup: str | None) -> int | None:
    """Validate draft_type and optional form followup_number safely."""
    clean_type = (draft_type or "initial").strip().lower()
    if clean_type not in ("initial", "followup"):
        raise DraftValidationError("Draft type must be either 'initial' or 'followup'.")

    clean_raw = (raw_followup or "").strip()
    if clean_type == "initial":
        if clean_raw:
            raise DraftValidationError("Initial drafts cannot specify a follow-up number.")
        return None

    try:
        parsed = int(clean_raw)
    except ValueError as exc:
        raise DraftValidationError("Follow-up drafts require a follow-up number (1, 2, or 3).") from exc

    if parsed not in (1, 2, 3):
        raise DraftValidationError("Follow-up number must be 1, 2, or 3.")
    return parsed


def _latest_draft_map(drafts: list[Draft]) -> dict[tuple[str, int | None], Draft]:
    """Compute highest-version draft per (draft_type, followup_number) for index tables."""
    latest: dict[tuple[str, int | None], Draft] = {}
    for draft in drafts:
        key = (draft.draft_type, draft.followup_number)
        current = latest.get(key)
        if current is None or (draft.version, draft.id) > (current.version, current.id):
            latest[key] = draft
    return latest


# --- Dashboard ---

@router.get("/", response_class=HTMLResponse)
def dashboard_view(request: Request, db: Session = Depends(get_db)):
    """Render dashboard overview."""
    settings = get_settings()

    total_contacts = db.scalar(select(func.count()).select_from(Contact)) or 0
    total_companies = db.scalar(select(func.count()).select_from(Company)) or 0
    total_opportunities = db.scalar(
        select(func.count()).select_from(Opportunity).where(Opportunity.status == "active")
    ) or 0

    # Count candidate duplicates
    duplicate_count = db.scalar(
        select(func.count()).select_from(Contact).where(Contact.duplicate_flag == 1)
    ) or 0

    # Sends today count
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    daily_sends = db.scalar(
        select(func.count())
        .select_from(SendAttempt)
        .where(
            SendAttempt.status.in_(["sent", "sending"]),
            SendAttempt.created_at >= today_start,
        )
    ) or 0

    # Sending paused state
    config_paused = db.get(AppConfig, "sending_paused")
    sending_paused = config_paused.value.lower() == "true" if config_paused else False

    # Verification statistics
    verification_stats = get_verification_stats(db)

    # Outreach thread summary count
    total_threads = db.scalar(select(func.count()).select_from(OutreachThread)) or 0

    # Recent audit logs
    audit_logs = db.execute(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(8)
    ).scalars().all()

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "active_tab": "dashboard",
            "total_contacts": total_contacts,
            "total_companies": total_companies,
            "total_opportunities": total_opportunities,
            "total_threads": total_threads,
            "duplicate_count": duplicate_count,
            "daily_sends_today": daily_sends,
            "daily_limit": settings.daily_sending_limit,
            "sending_paused": sending_paused,
            "dry_run": settings.dry_run,
            "unapproved_catchalls": 0,
            "suppressed_by_verification": verification_stats["suppressed_by_verification"],
            "approved_active_count": verification_stats["approved_active_count"],
            "total_credits_used": verification_stats["total_credits_used"],
            "audit_logs": audit_logs,
        },
    )


# --- Organizations ---

@router.get("/organizations", response_class=HTMLResponse)
def organizations_list_view(
    request: Request,
    type: str | None = None,
    suppressed: int | None = None,
    db: Session = Depends(get_db),
):
    """List organizations."""
    companies, _ = list_companies(db, skip=0, limit=100, type=type, suppressed=suppressed)
    return templates.TemplateResponse(
        request=request,
        name="organizations.html",
        context={
            "active_tab": "organizations",
            "companies": companies,
            "current_type": type,
            "current_suppressed": suppressed,
        },
    )


@router.get("/organizations/new", response_class=HTMLResponse)
def organization_new_view(request: Request):
    """Form to create a new organization."""
    return templates.TemplateResponse(
        request=request,
        name="organization_new.html",
        context={"active_tab": "organizations"},
    )


@router.post("/organizations/new")
def organization_create_action(
    name: str = Form(...),
    type: str = Form("employer"),
    industry: str | None = Form(None),
    website: str | None = Form(None),
    source_url: str | None = Form(None),
    description: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Handle new organization submission."""
    data = CompanyCreate(
        name=name,
        type=type,
        industry=industry or None,
        website=website or None,
        source_url=source_url or None,
        description=description or None,
    )
    comp = create_company(db, data)
    db.commit()
    return RedirectResponse(url=f"/organizations/{comp.id}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/organizations/{company_id}", response_class=HTMLResponse)
def organization_detail_view(company_id: int, request: Request, db: Session = Depends(get_db)):
    """Display company details, opportunities, and employed contacts."""
    company = get_company(db, company_id)
    if not company:
        return RedirectResponse(url="/organizations", status_code=status.HTTP_303_SEE_OTHER)

    opportunities, _ = list_opportunities(db, company_id=company_id, limit=50)
    contacts, _ = list_contacts(db, company_id=company_id, limit=50)

    return templates.TemplateResponse(
        request=request,
        name="organization_detail.html",
        context={
            "active_tab": "organizations",
            "company": company,
            "opportunities": opportunities,
            "contacts": contacts,
        },
    )


@router.post("/organizations/{company_id}/suppress")
def organization_suppress_action(
    company_id: int,
    suppressed: int = Form(...),
    reason: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Toggle organization suppression."""
    set_company_suppression(db, company_id, bool(suppressed), reason)
    db.commit()
    return RedirectResponse(url=f"/organizations/{company_id}", status_code=status.HTTP_303_SEE_OTHER)


# --- Opportunities ---

@router.get("/opportunities", response_class=HTMLResponse)
def opportunities_list_view(request: Request, db: Session = Depends(get_db)):
    """List opportunities."""
    opportunities, _ = list_opportunities(db, skip=0, limit=100)
    return templates.TemplateResponse(
        request=request,
        name="opportunities.html",
        context={
            "active_tab": "opportunities",
            "opportunities": opportunities,
        },
    )


@router.get("/opportunities/new", response_class=HTMLResponse)
def opportunity_new_view(
    request: Request,
    company_id: int | None = None,
    db: Session = Depends(get_db),
):
    """Form to create an opportunity."""
    companies, _ = list_companies(db, skip=0, limit=200)
    return templates.TemplateResponse(
        request=request,
        name="opportunity_new.html",
        context={
            "active_tab": "opportunities",
            "companies": companies,
            "selected_company_id": company_id,
        },
    )


@router.post("/opportunities/new")
def opportunity_create_action(
    company_id: int = Form(...),
    title: str = Form(...),
    type: str = Form("employment"),
    status_val: str = Form("active", alias="status"),
    source_url: str | None = Form(None),
    description: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Handle new opportunity submission."""
    data = OpportunityCreate(
        company_id=company_id,
        title=title,
        type=type,
        status=status_val,
        source_url=source_url or None,
        description=description or None,
    )
    opp = create_opportunity(db, data)
    db.commit()
    return RedirectResponse(url=f"/opportunities/{opp.id}", status_code=status.HTTP_303_SEE_OTHER)


def _render_opportunity_detail(
    request: Request,
    db: Session,
    opp: Opportunity,
    *,
    outreach_error: str | None = None,
    http_status: int = status.HTTP_200_OK,
) -> HTMLResponse:
    """Render opportunity detail page with outreach threads and candidate contacts."""
    existing_threads, candidate_contacts = get_opportunity_outreach_panel_data(db, opp.id)
    thread_latest_drafts = {t.id: _latest_draft_map(list(t.drafts or [])) for t in existing_threads}
    return templates.TemplateResponse(
        request=request,
        name="opportunity_detail.html",
        context={
            "active_tab": "opportunities",
            "opportunity": opp,
            "outreach_threads": existing_threads,
            "candidate_contacts": candidate_contacts,
            "thread_latest_drafts": thread_latest_drafts,
            "outreach_error": outreach_error,
        },
        status_code=http_status,
    )


@router.get("/opportunities/{opportunity_id}", response_class=HTMLResponse)
def opportunity_detail_view(opportunity_id: int, request: Request, db: Session = Depends(get_db)):
    """Display opportunity details and outreach entry points."""
    opp = get_opportunity(db, opportunity_id)
    if not opp:
        return RedirectResponse(url="/opportunities", status_code=status.HTTP_303_SEE_OTHER)
    return _render_opportunity_detail(request, db, opp)


# --- Contacts ---

@router.get("/contacts", response_class=HTMLResponse)
def contacts_list_view(
    request: Request,
    duplicate_flag: int | None = None,
    suppressed: int | None = None,
    search: str | None = None,
    db: Session = Depends(get_db),
):
    """List contacts with filters."""
    contacts, _ = list_contacts(
        db,
        skip=0,
        limit=100,
        duplicate_flag=duplicate_flag,
        suppressed=suppressed,
        search=search,
    )
    dup_count = db.scalar(
        select(func.count()).select_from(Contact).where(Contact.duplicate_flag == 1)
    ) or 0

    return templates.TemplateResponse(
        request=request,
        name="contacts.html",
        context={
            "active_tab": "contacts",
            "contacts": contacts,
            "current_dup": duplicate_flag,
            "current_suppressed": suppressed,
            "duplicate_count": dup_count,
            "search": search,
        },
    )


@router.get("/contacts/new", response_class=HTMLResponse)
def contact_new_view(
    request: Request,
    company_id: int | None = None,
    db: Session = Depends(get_db),
):
    """Form to create a new contact."""
    companies, _ = list_companies(db, skip=0, limit=200)
    return templates.TemplateResponse(
        request=request,
        name="contact_new.html",
        context={
            "active_tab": "contacts",
            "companies": companies,
            "selected_company_id": company_id,
        },
    )


@router.post("/contacts/new")
def contact_create_action(
    first_name: str = Form(...),
    last_name: str | None = Form(None),
    company_id: int | None = Form(None),
    headline: str | None = Form(None),
    linkedin_url: str | None = Form(None),
    email_address: str | None = Form(None),
    email_source: str = Form("manual"),
    phone_number: str | None = Form(None),
    phone_source: str = Form("manual"),
    notes: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Handle new contact submission."""
    emails = []
    if email_address and email_address.strip():
        emails.append(EmailAddressCreate(address=email_address.strip(), is_primary=1, source=email_source))

    phones = []
    if phone_number and phone_number.strip():
        phones.append(PhoneNumberCreate(number=phone_number.strip(), is_primary=1, source=phone_source))

    data = ContactCreate(
        first_name=first_name,
        last_name=last_name or None,
        company_id=company_id or None,
        headline=headline or None,
        linkedin_url=linkedin_url or None,
        emails=emails,
        phones=phones,
        notes=notes or None,
    )
    contact, _ = create_contact(db, data)
    db.commit()
    return RedirectResponse(url=f"/contacts/{contact.id}", status_code=status.HTTP_303_SEE_OTHER)


def _render_contact_detail(
    request: Request,
    db: Session,
    contact: Contact,
    *,
    outreach_error: str | None = None,
    http_status: int = status.HTTP_200_OK,
) -> HTMLResponse:
    """Render contact detail page with profile, provenance, and outreach panel."""
    candidate = None
    if contact.duplicate_flag and contact.duplicate_of_contact_id:
        candidate = get_contact(db, contact.duplicate_of_contact_id)

    email_verifications = {}
    if contact.emails:
        for em in contact.emails:
            latest = (
                sorted(em.verifications, key=lambda v: v.verified_at, reverse=True)
                if em.verifications
                else []
            )
            email_verifications[em.id] = latest[0] if latest else None

    outreach_threads, email_eligibility_options, candidate_opportunities = (
        get_contact_outreach_panel_data(db, contact.id)
    )
    thread_latest_drafts = {t.id: _latest_draft_map(list(t.drafts or [])) for t in outreach_threads}

    return templates.TemplateResponse(
        request=request,
        name="contact_detail.html",
        context={
            "active_tab": "contacts",
            "contact": contact,
            "candidate_contact": candidate,
            "email_verifications": email_verifications,
            "outreach_threads": outreach_threads,
            "email_eligibility_options": email_eligibility_options,
            "candidate_opportunities": candidate_opportunities,
            "thread_latest_drafts": thread_latest_drafts,
            "outreach_error": outreach_error,
        },
        status_code=http_status,
    )


@router.get("/contacts/{contact_id}", response_class=HTMLResponse)
def contact_detail_view(contact_id: int, request: Request, db: Session = Depends(get_db)):
    """Display contact profile, emails, phones, duplicate review notice, and outreach threads."""
    contact = get_contact(db, contact_id)
    if not contact:
        return RedirectResponse(url="/contacts", status_code=status.HTTP_303_SEE_OTHER)
    return _render_contact_detail(request, db, contact)


@router.post("/contacts/{contact_id}/suppress")
def contact_suppress_action(
    contact_id: int,
    suppressed: int = Form(...),
    reason: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Toggle contact-level suppression."""
    set_contact_suppression(db, contact_id, bool(suppressed), reason)
    db.commit()
    return RedirectResponse(url=f"/contacts/{contact_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/contacts/{contact_id}/emails")
def contact_add_email_action(
    contact_id: int,
    address: str = Form(...),
    source: str = Form("manual"),
    db: Session = Depends(get_db),
):
    """Add email address to contact with provenance."""
    data = EmailAddressCreate(address=address, source=source)
    add_email_address(db, contact_id, data)
    db.commit()
    return RedirectResponse(url=f"/contacts/{contact_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/contacts/{contact_id}/emails/{email_id}/suppress")
def contact_email_suppress_action(
    contact_id: int,
    email_id: int,
    suppressed: int = Form(...),
    reason: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Toggle email address suppression."""
    set_email_suppression(db, email_id, bool(suppressed), reason)
    db.commit()
    return RedirectResponse(url=f"/contacts/{contact_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/contacts/{contact_id}/emails/{email_id}/verify")
def contact_email_verify_action(
    contact_id: int,
    email_id: int,
    force: int = Form(0),
    db: Session = Depends(get_db),
):
    """Trigger Reoon verification or cache refresh for an email address."""
    try:
        verify_email_address(db, email_id, force=bool(force))
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error("Error verifying email %d from UI: %s", email_id, e)
    return RedirectResponse(url=f"/contacts/{contact_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/contacts/{contact_id}/emails/{email_id}/approve-catchall")
def contact_email_approve_catchall_action(
    contact_id: int,
    email_id: int,
    db: Session = Depends(get_db),
):
    """Manually approve a verified catch-all address from UI."""
    try:
        approve_catch_all(db, email_id)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error("Error approving catch-all for email %d from UI: %s", email_id, e)
    return RedirectResponse(url=f"/contacts/{contact_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/contacts/{contact_id}/phones")
def contact_add_phone_action(
    contact_id: int,
    number: str = Form(...),
    type: str = Form("mobile"),
    source: str = Form("manual"),
    db: Session = Depends(get_db),
):
    """Add phone number with provenance."""
    data = PhoneNumberCreate(number=number, type=type, source=source)
    add_phone_number(db, contact_id, data)
    db.commit()
    return RedirectResponse(url=f"/contacts/{contact_id}", status_code=status.HTTP_303_SEE_OTHER)


# --- Multi-Level Suppressions View ---

@router.get("/suppressions", response_class=HTMLResponse)
def suppressions_view(request: Request, db: Session = Depends(get_db)):
    """Central view of all multi-level suppressed entities."""
    suppressed_companies = db.execute(
        select(Company).where(Company.suppressed == 1).order_by(Company.suppressed_at.desc())
    ).scalars().all()

    suppressed_contacts = db.execute(
        select(Contact)
        .options(selectinload(Contact.company))
        .where(Contact.suppressed == 1)
        .order_by(Contact.suppressed_at.desc())
    ).scalars().all()

    suppressed_emails = db.execute(
        select(EmailAddress)
        .options(selectinload(EmailAddress.contact))
        .where(EmailAddress.suppressed == 1)
        .order_by(EmailAddress.suppressed_at.desc())
    ).scalars().all()

    return templates.TemplateResponse(
        request=request,
        name="suppressions.html",
        context={
            "active_tab": "suppressions",
            "suppressed_companies": suppressed_companies,
            "suppressed_contacts": suppressed_contacts,
            "suppressed_emails": suppressed_emails,
        },
    )


# --- Outreach Threads & AI Draft Workspace (Stage 4 Task 4) ---

def _build_thread_workspace_context(
    db: Session,
    thread: OutreachThread,
    *,
    notice: tuple[str, str] | None = None,
    error_message: str | None = None,
    form_draft_type: str | None = None,
    form_followup_number: str | None = None,
    form_provider: str = "",
    form_custom_instructions: str = "",
    generation_idempotency_key: str | None = None,
) -> dict:
    """Build template context dictionary for outreach thread workspace views."""
    context_data = assemble_context(db, thread.id)
    eligibility = get_thread_eligibility_summary(db, thread)

    initial_versions = list_draft_versions(db, thread.id, "initial")
    followup_1_versions = list_draft_versions(db, thread.id, "followup", followup_number=1)
    followup_2_versions = list_draft_versions(db, thread.id, "followup", followup_number=2)
    followup_3_versions = list_draft_versions(db, thread.id, "followup", followup_number=3)

    default_draft_type = (
        "followup"
        if (not eligibility.can_generate_initial and eligibility.can_generate_followup)
        else "initial"
    )
    resolved_draft_type = form_draft_type or default_draft_type
    resolved_followup = (
        form_followup_number
        if form_followup_number is not None
        else ("1" if resolved_draft_type == "followup" else "")
    )

    return {
        "active_tab": "outreach",
        "thread": thread,
        "context_data": context_data,
        "eligibility": eligibility,
        "initial_versions": initial_versions,
        "followup_1_versions": followup_1_versions,
        "followup_2_versions": followup_2_versions,
        "followup_3_versions": followup_3_versions,
        "latest_initial": initial_versions[-1] if initial_versions else None,
        "latest_followup_1": followup_1_versions[-1] if followup_1_versions else None,
        "latest_followup_2": followup_2_versions[-1] if followup_2_versions else None,
        "latest_followup_3": followup_3_versions[-1] if followup_3_versions else None,
        "configured_provider": get_settings().llm_provider,
        "notice": notice,
        "error_message": error_message,
        "form_draft_type": resolved_draft_type,
        "form_followup_number": resolved_followup,
        "form_provider": form_provider,
        "form_custom_instructions": form_custom_instructions,
        "generation_idempotency_key": generation_idempotency_key or str(uuid.uuid4()),
    }


def _build_draft_detail_context(
    db: Session,
    thread: OutreachThread,
    draft: Draft,
    *,
    notice: tuple[str, str] | None = None,
    error_message: str | None = None,
    form_subject: str | None = None,
    form_body: str | None = None,
) -> dict:
    """Build template context dictionary for individual draft detail and editing views."""
    sequence_versions = list_draft_versions(
        db,
        thread.id,
        draft.draft_type,
        followup_number=draft.followup_number,
    )
    eligibility = get_thread_eligibility_summary(db, thread)
    return {
        "active_tab": "outreach",
        "thread": thread,
        "draft": draft,
        "sequence_versions": sequence_versions,
        "eligibility": eligibility,
        "notice": notice,
        "error_message": error_message,
        "form_subject": draft.subject if form_subject is None else form_subject,
        "form_body": draft.body if form_body is None else form_body,
        "subject_min": SUBJECT_MIN_LENGTH,
        "subject_max": SUBJECT_MAX_LENGTH,
        "body_min": BODY_MIN_LENGTH,
        "body_max": BODY_MAX_LENGTH,
        "required_paragraphs": REQUIRED_PARAGRAPH_COUNT,
    }


_THREAD_STATUS_BADGE_CLASSES = {
    "draft": "badge-status-draft",
    "approved": "badge-status-approved",
    "sending": "badge-status-sending",
    "sent": "badge-status-sent",
    "replied": "badge-status-replied",
    "bounced": "badge-status-bounced",
    "suppressed": "badge-status-suppressed",
    "closed": "badge-status-closed",
}


def _thread_status_badge_class(thread_status: str) -> str:
    """Return a semantically distinct CSS badge class for an outreach thread status."""
    return _THREAD_STATUS_BADGE_CLASSES.get((thread_status or "").strip().lower(), "badge-neutral")


def _build_threads_filter_url(
    *,
    status_val: str | None = None,
    opportunity_id: int | None = None,
    contact_id: int | None = None,
) -> str:
    """Construct /outreach-threads URL preserving active scope filters cleanly."""
    params: list[tuple[str, str]] = []
    if status_val:
        params.append(("status", status_val))
    if opportunity_id is not None:
        params.append(("opportunity_id", str(opportunity_id)))
    if contact_id is not None:
        params.append(("contact_id", str(contact_id)))
    return f"/outreach-threads?{urlencode(params)}" if params else "/outreach-threads"


def _render_threads_index(
    request: Request,
    db: Session,
    *,
    status_filter: str | None = None,
    opportunity_id: int | None = None,
    contact_id: int | None = None,
    notice: tuple[str, str] | None = None,
    error_message: str | None = None,
    http_status: int = status.HTTP_200_OK,
) -> HTMLResponse:
    """Render outreach threads index panel with all canonical status filters and accurate counts."""
    resolved_status: str | None = None
    active_error = error_message
    active_http_status = http_status

    try:
        resolved_status = normalize_thread_status_filter(status_filter)
    except InvalidThreadStatusError as exc:
        resolved_status = None
        active_error = _sanitize_ui_error(str(exc))
        active_http_status = status.HTTP_422_UNPROCESSABLE_ENTITY

    threads, filtered_total = list_outreach_threads(
        db,
        skip=0,
        limit=100,
        opportunity_id=opportunity_id,
        contact_id=contact_id,
        status=resolved_status,
    )
    if resolved_status is None:
        all_threads_count = filtered_total
    else:
        all_threads_count = count_outreach_threads(
            db,
            opportunity_id=opportunity_id,
            contact_id=contact_id,
            status=None,
        )

    if opportunity_id is None and contact_id is None:
        global_threads_count = all_threads_count
    else:
        global_threads_count = count_outreach_threads(db, status=None)

    status_filter_links = [
        {
            "value": s,
            "label": s.capitalize(),
            "url": _build_threads_filter_url(
                status_val=s,
                opportunity_id=opportunity_id,
                contact_id=contact_id,
            ),
            "active": resolved_status == s,
        }
        for s in CANONICAL_THREAD_STATUSES
    ]
    all_filter_url = _build_threads_filter_url(
        status_val=None,
        opportunity_id=opportunity_id,
        contact_id=contact_id,
    )

    thread_latest_drafts = {t.id: _latest_draft_map(list(t.drafts or [])) for t in threads}
    thread_eligibilities = get_thread_eligibility_summaries(db, threads)
    thread_status_badges = {t.id: _thread_status_badge_class(t.status) for t in threads}
    return templates.TemplateResponse(
        request=request,
        name="threads.html",
        context={
            "active_tab": "outreach",
            "threads": threads,
            "total_threads": filtered_total,
            "all_threads_count": all_threads_count,
            "global_threads_count": global_threads_count,
            "current_status": resolved_status,
            "all_filter_url": all_filter_url,
            "status_filter_links": status_filter_links,
            "filter_opportunity_id": opportunity_id,
            "filter_contact_id": contact_id,
            "thread_latest_drafts": thread_latest_drafts,
            "thread_eligibilities": thread_eligibilities,
            "thread_status_badges": thread_status_badges,
            "notice": notice,
            "error_message": active_error,
        },
        status_code=active_http_status,
    )


@router.get("/outreach-threads", response_class=HTMLResponse)
def outreach_threads_list_view(
    request: Request,
    status_filter: str | None = Query(None, alias="status"),
    opportunity_id: int | None = None,
    contact_id: int | None = None,
    notice: str | None = None,
    db: Session = Depends(get_db),
):
    """Display filterable outreach threads index."""
    banner = _build_ui_notice(notice)
    return _render_threads_index(
        request,
        db,
        status_filter=status_filter,
        opportunity_id=opportunity_id,
        contact_id=contact_id,
        notice=banner,
    )


@router.post("/outreach-threads")
def outreach_thread_initialize_action(
    request: Request,
    opportunity_id: int = Form(...),
    contact_id: int = Form(...),
    selected_email_address_id: int | None = Form(None),
    source_page: str = Form("threads"),
    db: Session = Depends(get_db),
):
    """Initialize an outreach thread from Opportunity/Contact UI forms without modifying existing recipients."""
    error_status = status.HTTP_400_BAD_REQUEST
    error_message: str | None = None

    try:
        if selected_email_address_id is None:
            raise OutreachEligibilityError(
                "Please select an eligible, verified email address to initialize this outreach thread."
            )
        thread, created = initialize_outreach_thread_with_status(
            db,
            opportunity_id=opportunity_id,
            contact_id=contact_id,
            selected_email_address_id=selected_email_address_id,
        )
        if db.in_transaction():
            db.commit()
        notice_flag = "thread_created" if created else "thread_exists"
        return RedirectResponse(
            url=f"/outreach-threads/{thread.id}?notice={notice_flag}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except ThreadConflictError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_409_CONFLICT
        error_message = _sanitize_ui_error(str(exc))
    except OutreachEligibilityError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_400_BAD_REQUEST
        error_message = _sanitize_ui_error(str(exc))
    except ValueError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_404_NOT_FOUND
        error_message = _sanitize_ui_error(str(exc))
    except Exception as exc:
        if db.in_transaction():
            db.rollback()
        logger.error("Unexpected UI error initializing outreach thread (%s)", type(exc).__name__)
        error_status = status.HTTP_500_INTERNAL_SERVER_ERROR
        error_message = "An unexpected error occurred while initializing the outreach thread."

    if source_page == "opportunity":
        opp = get_opportunity(db, opportunity_id)
        if opp is not None:
            return _render_opportunity_detail(
                request,
                db,
                opp,
                outreach_error=error_message,
                http_status=error_status,
            )

    if source_page == "contact":
        contact = get_contact(db, contact_id)
        if contact is not None:
            return _render_contact_detail(
                request,
                db,
                contact,
                outreach_error=error_message,
                http_status=error_status,
            )

    return _render_threads_index(
        request,
        db,
        error_message=error_message,
        http_status=error_status,
    )


@router.get("/outreach-threads/{thread_id}", response_class=HTMLResponse)
def outreach_thread_detail_view(
    thread_id: int,
    request: Request,
    notice: str | None = None,
    draft_type: str | None = None,
    version: int | None = None,
    db: Session = Depends(get_db),
):
    """Display outreach thread workspace with context review, draft generator, and version history."""
    thread = get_outreach_thread(db, thread_id)
    if thread is None:
        return _render_threads_index(
            request,
            db,
            error_message=f"Outreach thread #{thread_id} was not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    banner = _build_ui_notice(notice, draft_type=draft_type, version=version)
    ctx = _build_thread_workspace_context(db, thread, notice=banner)
    return templates.TemplateResponse(
        request=request,
        name="thread_detail.html",
        context=ctx,
    )


@router.post("/outreach-threads/{thread_id}/drafts/generate")
def outreach_thread_generate_draft_action(
    thread_id: int,
    request: Request,
    draft_type: str = Form("initial"),
    followup_number: str | None = Form(None),
    provider: str = Form(""),
    custom_instructions: str | None = Form(None),
    idempotency_key: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Generate a new AI draft version from the workspace UI and redirect or display clear error."""
    thread = get_outreach_thread(db, thread_id)
    if thread is None:
        return _render_threads_index(
            request,
            db,
            error_message=f"Outreach thread #{thread_id} was not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    # Clear the read-only AUTOBEGIN transaction before entering idempotent Phase 0 claim
    tx = db.get_transaction()
    if tx is not None and not (db.new or db.dirty or db.deleted):
        db.rollback()

    clean_provider = (provider or "").strip().lower()
    clean_idem_key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    selected_provider: str | None = None
    error_status = status.HTTP_500_INTERNAL_SERVER_ERROR
    error_message: str | None = None

    try:
        parsed_followup = _parse_ui_followup_number(draft_type, followup_number)
        if clean_provider:
            if clean_provider not in ("gemini", "ollama"):
                raise DraftValidationError(
                    f"Unsupported provider '{clean_provider}'. Choose 'gemini' or 'ollama'."
                )
            selected_provider = clean_provider

        draft, created = generate_and_persist_draft_with_status(
            db,
            thread_id=thread_id,
            draft_type=draft_type.strip().lower(),
            followup_number=parsed_followup,
            custom_instructions=custom_instructions,
            provider_name=selected_provider,
            idempotency_key=clean_idem_key,
            single_flight=True,
        )
        if db.in_transaction():
            db.commit()
        notice_flag = "draft_generated" if created else "draft_replayed"
        return RedirectResponse(
            url=(
                f"/outreach-threads/{thread_id}?notice={notice_flag}"
                f"&draft_type={draft.draft_type}&version={draft.version}"
            ),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except (DraftGenerationInProgressError, DraftIdempotencyConflictError) as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_409_CONFLICT
        error_message = _sanitize_ui_error(str(exc))
    except OutreachEligibilityError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_400_BAD_REQUEST
        error_message = _sanitize_ui_error(str(exc))
    except DraftVersionConflictError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_409_CONFLICT
        error_message = _sanitize_ui_error(str(exc))
    except DraftValidationError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_422_UNPROCESSABLE_ENTITY
        error_message = _sanitize_ui_error(str(exc))
    except MissingCredentialError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_400_BAD_REQUEST
        error_message = _sanitize_ui_error(str(exc))
    except LLMGenerationError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_502_BAD_GATEWAY
        error_message = _sanitize_ui_error(str(exc))
    except ValueError as exc:
        if db.in_transaction():
            db.rollback()
        msg = _sanitize_ui_error(str(exc))
        error_status = (
            status.HTTP_404_NOT_FOUND
            if "not found" in msg.lower()
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        )
        error_message = msg
    except Exception as exc:
        if db.in_transaction():
            db.rollback()
        logger.error("Unexpected UI error generating draft for thread %d (%s)", thread_id, type(exc).__name__)
        error_status = status.HTTP_500_INTERNAL_SERVER_ERROR
        error_message = "An unexpected internal error occurred while generating the draft."

    refreshed_thread = get_outreach_thread(db, thread_id) or thread
    ctx = _build_thread_workspace_context(
        db,
        refreshed_thread,
        error_message=error_message,
        form_draft_type=(draft_type or "initial").strip().lower(),
        form_followup_number=(followup_number or "").strip(),
        form_provider=clean_provider,
        form_custom_instructions=custom_instructions or "",
        generation_idempotency_key=clean_idem_key,
    )
    return templates.TemplateResponse(
        request=request,
        name="thread_detail.html",
        context=ctx,
        status_code=error_status,
    )


@router.get("/outreach-threads/{thread_id}/drafts/{draft_id}", response_class=HTMLResponse)
def draft_detail_view(
    thread_id: int,
    draft_id: int,
    request: Request,
    notice: str | None = None,
    version: int | None = None,
    db: Session = Depends(get_db),
):
    """Display an immutable draft version, redacted prompt details, and manual edit form."""
    thread = get_outreach_thread(db, thread_id)
    draft = get_draft(db, draft_id)
    if thread is None or draft is None or draft.outreach_thread_id != thread.id:
        return _render_threads_index(
            request,
            db,
            error_message=f"Draft #{draft_id} on outreach thread #{thread_id} was not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    banner = _build_ui_notice(notice, version=version or draft.version)
    ctx = _build_draft_detail_context(db, thread, draft, notice=banner)
    return templates.TemplateResponse(
        request=request,
        name="draft_detail.html",
        context=ctx,
    )


@router.post("/outreach-threads/{thread_id}/drafts/{draft_id}/edit")
def draft_edit_action(
    thread_id: int,
    draft_id: int,
    request: Request,
    subject: str = Form(...),
    body: str = Form(...),
    db: Session = Depends(get_db),
):
    """Persist a manual draft edit as a new immutable version (vN+1) without modifying history."""
    thread = get_outreach_thread(db, thread_id)
    draft = get_draft(db, draft_id)
    if thread is None or draft is None or draft.outreach_thread_id != thread.id:
        return _render_threads_index(
            request,
            db,
            error_message=f"Draft #{draft_id} on outreach thread #{thread_id} was not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    error_status = status.HTTP_500_INTERNAL_SERVER_ERROR
    error_message: str | None = None

    try:
        new_draft = edit_and_persist_draft(
            db,
            draft_id=draft.id,
            subject=subject,
            body=body,
        )
        if db.in_transaction():
            db.commit()
        return RedirectResponse(
            url=f"/outreach-threads/{thread.id}/drafts/{new_draft.id}?notice=draft_edited&version={new_draft.version}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except DraftValidationError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_422_UNPROCESSABLE_ENTITY
        error_message = _sanitize_ui_error(str(exc))
    except OutreachEligibilityError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_400_BAD_REQUEST
        error_message = _sanitize_ui_error(str(exc))
    except DraftVersionConflictError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_409_CONFLICT
        error_message = _sanitize_ui_error(str(exc))
    except ValueError as exc:
        if db.in_transaction():
            db.rollback()
        error_status = status.HTTP_404_NOT_FOUND
        error_message = _sanitize_ui_error(str(exc))
    except Exception as exc:
        if db.in_transaction():
            db.rollback()
        logger.error("Unexpected UI error editing draft %d (%s)", draft_id, type(exc).__name__)
        error_status = status.HTTP_500_INTERNAL_SERVER_ERROR
        error_message = "An unexpected internal error occurred while saving your draft edit."

    refreshed_thread = get_outreach_thread(db, thread_id) or thread
    refreshed_draft = get_draft(db, draft_id) or draft
    ctx = _build_draft_detail_context(
        db,
        refreshed_thread,
        refreshed_draft,
        error_message=error_message,
        form_subject=subject,
        form_body=body,
    )
    return templates.TemplateResponse(
        request=request,
        name="draft_detail.html",
        context=ctx,
        status_code=error_status,
    )
