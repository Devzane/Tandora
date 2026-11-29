"""Outreach Thread and AI Draft Generation REST API Router."""

import logging
from math import ceil
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.config import MissingCredentialError
from app.database import get_db
from app.models.draft import Draft
from app.models.outreach_thread import OutreachThread
from app.providers.llm_interface import LLMGenerationError
from app.schemas.common import PaginatedResponse
from app.schemas.draft import (
    AssembledContextResponse,
    DraftEditRequest,
    DraftGenerateRequest,
    DraftResponse,
    OutreachThreadCreate,
    OutreachThreadResponse,
)
from app.services.draft_service import (
    DraftGenerationInProgressError,
    DraftIdempotencyConflictError,
    DraftValidationError,
    DraftVersionConflictError,
    InvalidThreadStatusError,
    OutreachEligibilityError,
    ThreadConflictError,
    ThreadEligibilitySummary,
    assemble_context,
    edit_and_persist_draft,
    generate_and_persist_draft_with_status,
    get_draft,
    get_outreach_thread,
    get_thread_eligibility_summaries,
    get_thread_eligibility_summary,
    initialize_outreach_thread_with_status,
    list_draft_versions,
    list_outreach_threads,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Outreach & Drafts"])


def _sanitize_error_detail(message: str) -> str:
    """Strip control characters from sanitized domain errors before returning via HTTP."""
    return " ".join(str(message).replace("\r", " ").replace("\n", " ").split())[:500]


def _pick_latest_drafts(drafts: list[Draft]) -> dict[tuple[str, int | None], Draft]:
    """Select the highest-version draft for each (draft_type, followup_number) slot."""
    latest: dict[tuple[str, int | None], Draft] = {}
    for draft in drafts:
        key = (draft.draft_type, draft.followup_number)
        current = latest.get(key)
        if current is None or (draft.version, draft.id) > (current.version, current.id):
            latest[key] = draft
    return latest


def _serialize_thread(
    db: Session,
    thread: OutreachThread,
    *,
    eligibility: ThreadEligibilitySummary | None = None,
) -> OutreachThreadResponse:
    """Serialize an OutreachThread ORM model into a read-only summary response."""
    resolved_eligibility = eligibility if eligibility is not None else get_thread_eligibility_summary(db, thread)
    latest_map = _pick_latest_drafts(list(thread.drafts or []))

    company_name: str | None = None
    if thread.opportunity and thread.opportunity.company:
        company_name = thread.opportunity.company.name
    elif thread.contact and thread.contact.company:
        company_name = thread.contact.company.name

    def _to_draft_response(d: Draft | None) -> DraftResponse | None:
        return DraftResponse.model_validate(d) if d is not None else None

    return OutreachThreadResponse(
        id=thread.id,
        external_id=thread.external_id,
        opportunity_id=thread.opportunity_id,
        contact_id=thread.contact_id,
        selected_email_address_id=thread.selected_email_address_id,
        status=thread.status,
        created_at=thread.created_at,
        updated_at=thread.updated_at,
        opportunity_title=thread.opportunity.title if thread.opportunity else None,
        company_name=company_name,
        contact_name=thread.contact.full_name if thread.contact else None,
        selected_email_address=(
            thread.selected_email_address.address if thread.selected_email_address else None
        ),
        email_verification_status=resolved_eligibility.verification_status,
        is_recipient_eligible=resolved_eligibility.recipient_eligible,
        eligibility_error=resolved_eligibility.reason,
        latest_initial_draft=_to_draft_response(latest_map.get(("initial", None))),
        latest_followup_1_draft=_to_draft_response(latest_map.get(("followup", 1))),
        latest_followup_2_draft=_to_draft_response(latest_map.get(("followup", 2))),
        latest_followup_3_draft=_to_draft_response(latest_map.get(("followup", 3))),
    )


@router.post(
    "/outreach-threads",
    response_model=OutreachThreadResponse,
    status_code=status.HTTP_201_CREATED,
)
def initialize_thread_endpoint(
    payload: OutreachThreadCreate,
    response: Response,
    db: Session = Depends(get_db),
):
    """Initialize an outreach thread or idempotently return the matching existing thread."""
    try:
        thread, created = initialize_outreach_thread_with_status(
            db,
            opportunity_id=payload.opportunity_id,
            contact_id=payload.contact_id,
            selected_email_address_id=payload.selected_email_address_id,
        )
        if db.in_transaction():
            db.commit()
        hydrated = get_outreach_thread(db, thread.id) or thread
        response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return _serialize_thread(db, hydrated)
    except ThreadConflictError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except OutreachEligibilityError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except ValueError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except Exception as exc:
        if db.in_transaction():
            db.rollback()
        logger.error("Unexpected error initializing outreach thread (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal error initializing outreach thread.",
        ) from None


@router.get(
    "/outreach-threads",
    response_model=PaginatedResponse[OutreachThreadResponse],
    status_code=status.HTTP_200_OK,
)
def list_threads_endpoint(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=100),
    opportunity_id: int | None = Query(None, ge=1),
    contact_id: int | None = Query(None, ge=1),
    status_filter: str | None = Query(None, alias="status"),
    db: Session = Depends(get_db),
):
    """List outreach threads with validated status filtering and pagination."""
    skip = (page - 1) * size
    try:
        items, total = list_outreach_threads(
            db,
            skip=skip,
            limit=size,
            opportunity_id=opportunity_id,
            contact_id=contact_id,
            status=status_filter,
        )
    except InvalidThreadStatusError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    eligibility_map = get_thread_eligibility_summaries(db, items)
    serialized = [
        _serialize_thread(db, item, eligibility=eligibility_map.get(item.id))
        for item in items
    ]
    pages = ceil(total / size) if size > 0 else 0
    return PaginatedResponse(items=serialized, total=total, page=page, size=size, pages=pages)


@router.get(
    "/outreach-threads/{thread_id}",
    response_model=OutreachThreadResponse,
    status_code=status.HTTP_200_OK,
)
def get_thread_endpoint(thread_id: int, db: Session = Depends(get_db)):
    """Retrieve details and latest draft versions for a single outreach thread."""
    thread = get_outreach_thread(db, thread_id)
    if thread is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Outreach thread {thread_id} not found.",
        )
    return _serialize_thread(db, thread)


@router.get(
    "/outreach-threads/{thread_id}/context",
    response_model=AssembledContextResponse,
    status_code=status.HTTP_200_OK,
)
def get_thread_context_endpoint(thread_id: int, db: Session = Depends(get_db)):
    """Return structured prompt context assembled for human review (excluding recipient emails)."""
    try:
        context = assemble_context(db, thread_id)
        return AssembledContextResponse(
            **context.to_dict(),
            has_sufficient_context=context.has_sufficient_context,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_sanitize_error_detail(str(exc)),
        ) from None


@router.post(
    "/outreach-threads/{thread_id}/drafts/generate",
    response_model=DraftResponse,
    status_code=status.HTTP_201_CREATED,
)
def generate_draft_endpoint(
    thread_id: int,
    payload: DraftGenerateRequest,
    response: Response,
    idempotency_key_header: str | None = Header(None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    """Generate and persist an AI draft version (or replay completed idempotent request)."""
    try:
        if idempotency_key_header is not None and not idempotency_key_header.strip():
            raise DraftValidationError("Idempotency-Key header must not be empty.")
        if payload.idempotency_key is not None and not payload.idempotency_key.strip():
            raise DraftValidationError("idempotency_key must not be empty.")

        clean_header = idempotency_key_header.strip() if idempotency_key_header else None
        clean_body_key = payload.idempotency_key.strip() if payload.idempotency_key else None
        if clean_header and clean_body_key and clean_header != clean_body_key:
            raise DraftValidationError(
                "Conflicting Idempotency-Key header and request body idempotency_key."
            )
        effective_key = clean_header or clean_body_key

        # Ensure any clean read transaction is cleared before short Phase 0 claim
        tx = db.get_transaction()
        if tx is not None and not (db.new or db.dirty or db.deleted):
            db.rollback()

        draft, created = generate_and_persist_draft_with_status(
            db,
            thread_id=thread_id,
            draft_type=payload.draft_type,
            followup_number=payload.followup_number,
            custom_instructions=payload.custom_instructions,
            provider_name=payload.provider,
            idempotency_key=effective_key,
            single_flight=True,
        )
        if db.in_transaction():
            db.commit()
        response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        response.headers["X-Idempotent-Replay"] = "false" if created else "true"
        return DraftResponse.model_validate(draft)
    except (DraftGenerationInProgressError, DraftIdempotencyConflictError) as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except OutreachEligibilityError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except DraftVersionConflictError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except DraftValidationError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except MissingCredentialError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except LLMGenerationError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except ValueError as exc:
        if db.in_transaction():
            db.rollback()
        msg = _sanitize_error_detail(str(exc))
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in msg.lower()
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        )
        raise HTTPException(status_code=code, detail=msg) from None
    except Exception as exc:
        if db.in_transaction():
            db.rollback()
        logger.error("Unexpected error generating draft for thread %d (%s)", thread_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal error generating outreach draft.",
        ) from None


@router.get(
    "/outreach-threads/{thread_id}/drafts",
    response_model=list[DraftResponse],
    status_code=status.HTTP_200_OK,
)
def list_thread_drafts_endpoint(
    thread_id: int,
    draft_type: str = Query("initial", description="Filter by 'initial' or 'followup'"),
    followup_number: int | None = Query(None, ge=1, le=3),
    db: Session = Depends(get_db),
):
    """List immutable draft versions for an outreach thread separated by draft type."""
    thread = get_outreach_thread(db, thread_id)
    if thread is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Outreach thread {thread_id} not found.",
        )
    try:
        drafts = list_draft_versions(
            db,
            thread_id=thread_id,
            draft_type=draft_type,
            followup_number=followup_number,
        )
        return [DraftResponse.model_validate(d) for d in drafts]
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_sanitize_error_detail(str(exc)),
        ) from None


@router.get(
    "/drafts/{draft_id}",
    response_model=DraftResponse,
    status_code=status.HTTP_200_OK,
)
def get_draft_endpoint(draft_id: int, db: Session = Depends(get_db)):
    """Retrieve a single immutable draft version including redacted prompt metadata."""
    draft = get_draft(db, draft_id)
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Draft {draft_id} not found.",
        )
    return DraftResponse.model_validate(draft)


@router.put(
    "/drafts/{draft_id}",
    response_model=DraftResponse,
    status_code=status.HTTP_201_CREATED,
)
def edit_draft_endpoint(
    draft_id: int,
    payload: DraftEditRequest,
    db: Session = Depends(get_db),
):
    """Persist a manual edit as a new immutable draft version (vN+1) without modifying history."""
    try:
        new_draft = edit_and_persist_draft(
            db,
            draft_id=draft_id,
            subject=payload.subject,
            body=payload.body,
        )
        if db.in_transaction():
            db.commit()
        return DraftResponse.model_validate(new_draft)
    except DraftValidationError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except OutreachEligibilityError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except DraftVersionConflictError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except ValueError as exc:
        if db.in_transaction():
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_sanitize_error_detail(str(exc)),
        ) from None
    except Exception as exc:
        if db.in_transaction():
            db.rollback()
        logger.error("Unexpected error editing draft %d (%s)", draft_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal error saving edited draft version.",
        ) from None
