"""Outreach Thread, Context Review, and Draft Pydantic Schemas."""

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class OutreachThreadCreate(BaseModel):
    opportunity_id: int = Field(..., ge=1)
    contact_id: int = Field(..., ge=1)
    selected_email_address_id: int = Field(..., ge=1)


class DraftResponse(BaseModel):
    id: int
    outreach_thread_id: int
    version: int
    draft_type: str
    followup_number: int | None = None
    subject: str
    body: str
    llm_provider: str | None = None
    llm_model: str | None = None
    generation_prompt: str | None = None
    is_edited: int
    created_at: datetime

    @computed_field
    @property
    def edited(self) -> bool:
        return bool(self.is_edited)

    model_config = ConfigDict(from_attributes=True)


class DraftGenerateRequest(BaseModel):
    draft_type: Literal["initial", "followup"] = "initial"
    followup_number: Literal[1, 2, 3] | None = None
    custom_instructions: str | None = Field(default=None, max_length=2000)
    provider: Literal["gemini", "ollama"] | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_draft_target(self) -> "DraftGenerateRequest":
        if self.draft_type == "initial" and self.followup_number is not None:
            raise ValueError("Initial drafts must not specify followup_number.")
        if self.draft_type == "followup" and self.followup_number is None:
            raise ValueError("Follow-up drafts require followup_number (1, 2, or 3).")
        return self


class DraftEditRequest(BaseModel):
    subject: str = Field(..., min_length=5, max_length=150)
    body: str = Field(..., min_length=50, max_length=2500)


class CompanyContextSchema(BaseModel):
    name: str
    description: str | None = None
    industry: str | None = None
    website: str | None = None


class OpportunityContextSchema(BaseModel):
    title: str
    type: str
    description: str | None = None
    source_url: str | None = None


class ContactContextSchema(BaseModel):
    full_name: str
    first_name: str
    headline: str | None = None
    notes: str | None = None
    roles: list[str] = Field(default_factory=list)


class LinkedInEvidenceSchema(BaseModel):
    post_text: str
    post_url: str
    author_headline: str | None = None


class AssembledContextResponse(BaseModel):
    """Structured reviewable context (explicitly excludes recipient email addresses)."""

    thread_id: int
    opportunity: OpportunityContextSchema
    contact: ContactContextSchema
    company: CompanyContextSchema | None = None
    linkedin_posts: list[LinkedInEvidenceSchema] = Field(default_factory=list)
    has_sufficient_context: bool


class OutreachThreadResponse(BaseModel):
    id: int
    external_id: str
    opportunity_id: int
    contact_id: int
    selected_email_address_id: int
    status: str
    created_at: datetime
    updated_at: datetime
    opportunity_title: str | None = None
    company_name: str | None = None
    contact_name: str | None = None
    selected_email_address: str | None = None
    email_verification_status: str | None = None
    is_recipient_eligible: bool = False
    eligibility_error: str | None = None
    latest_initial_draft: DraftResponse | None = None
    latest_followup_1_draft: DraftResponse | None = None
    latest_followup_2_draft: DraftResponse | None = None
    latest_followup_3_draft: DraftResponse | None = None

    model_config = ConfigDict(from_attributes=True)
