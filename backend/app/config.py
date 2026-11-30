"""Centralized application configuration and on-demand credential validation."""

import re
import secrets
from functools import lru_cache
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CHROME_EXTENSION_ID_PATTERN = re.compile(r"^[a-p]{32}$")
DRAFT_GENERATION_LEASE_GRACE_SECONDS = 30.0
SEND_ATTEMPT_LEASE_GRACE_SECONDS = 30.0
MAX_DAILY_SENDING_LIMIT = 20


class MissingCredentialError(RuntimeError):
    """Raised when an unconfigured external service is invoked."""
    pass


class Settings(BaseSettings):
    # Application & Server Core Settings
    database_path: str = "./data/tandora.db"
    fastapi_host: str = "127.0.0.1"
    fastapi_port: int = 8000
    extension_api_secret: str = Field(
        default_factory=lambda: secrets.token_hex(32),
        description="Shared secret header for Chrome Extension API requests. Configurable via EXTENSION_API_SECRET.",
    )
    chrome_extension_id: str = "doaipkncpfpmingeoanfpealbjojkmlp"
    daily_sending_limit: int = 20
    dry_run: bool = True
    allow_live_sending: bool = False
    email_provider: str = "dry_run"
    delivery_timeout_seconds: float = Field(
        default=30.0,
        description="Timeout in seconds for a single outbound email delivery provider call.",
    )
    send_attempt_lease_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Lease duration in seconds before an abandoned 'pending' or 'sending' attempt "
            "becomes eligible for stale recovery. Defaults to delivery_timeout_seconds + 30.0; "
            "explicit values must be strictly greater than delivery_timeout_seconds."
        ),
    )

    @field_validator("daily_sending_limit", mode="after")
    @classmethod
    def validate_daily_sending_limit(cls, v: int) -> int:
        if v < 1 or v > MAX_DAILY_SENDING_LIMIT:
            raise ValueError(
                f"daily_sending_limit must be between 1 and {MAX_DAILY_SENDING_LIMIT} (got {v})."
            )
        return v

    @field_validator("email_provider", mode="after")
    @classmethod
    def validate_email_provider(cls, v: str) -> str:
        cleaned = (v or "").strip().lower()
        if not cleaned:
            raise ValueError("email_provider must not be empty.")
        return cleaned

    @field_validator("chrome_extension_id", mode="after")
    @classmethod
    def validate_chrome_extension_id(cls, v: str) -> str:
        cleaned = v.strip().lower() if v else ""
        if not CHROME_EXTENSION_ID_PATTERN.match(cleaned):
            raise ValueError(
                f"Invalid Chrome extension ID: '{v}'. Expected 32 lowercase characters between 'a' and 'p' (matching ^[a-p]{{32}}$)."
            )
        return cleaned

    # AI / LLM Configuration
    llm_provider: str = "gemini"
    gemini_api_key: str | None = None
    gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        description="Google Gemini model identifier for outreach draft generation (default: gemini-3.5-flash-lite; gemini-3.8-flash supported as higher-tier alternative).",
    )
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = Field(
        default="llama3.2",
        description="Local Ollama model identifier for offline draft generation.",
    )
    llm_timeout_seconds: float = Field(
        default=60.0,
        description=(
            "HTTPX client timeout in seconds applied per socket/transfer phase (connect, read, "
            "write, pool) for Gemini and Ollama calls; not a strict total wall-clock cap."
        ),
    )
    draft_generation_lease_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Lease duration in seconds before an abandoned 'in_progress' draft generation "
            "request becomes eligible for stale recovery. When unset, defaults to "
            "llm_timeout_seconds + 30s as an operational safety margin rather than a guaranteed "
            "maximum execution duration. Explicit values must be strictly greater than "
            "llm_timeout_seconds."
        ),
    )

    @model_validator(mode="after")
    def validate_generation_timeouts(self) -> "Settings":
        """Ensure configured lease durations stay strictly above their respective operation timeouts."""
        if self.llm_timeout_seconds <= 0:
            raise ValueError(
                f"llm_timeout_seconds must be positive (got {self.llm_timeout_seconds})."
            )
        if (
            self.draft_generation_lease_seconds is not None
            and self.draft_generation_lease_seconds <= self.llm_timeout_seconds
        ):
            raise ValueError(
                f"draft_generation_lease_seconds ({self.draft_generation_lease_seconds}s) must be "
                f"> llm_timeout_seconds ({self.llm_timeout_seconds}s) to provide a safety margin "
                "beyond single-phase HTTPX timeouts."
            )
        if self.delivery_timeout_seconds <= 0:
            raise ValueError(
                f"delivery_timeout_seconds must be positive (got {self.delivery_timeout_seconds})."
            )
        if (
            self.send_attempt_lease_seconds is not None
            and self.send_attempt_lease_seconds <= self.delivery_timeout_seconds
        ):
            raise ValueError(
                f"send_attempt_lease_seconds ({self.send_attempt_lease_seconds}s) must be "
                f"> delivery_timeout_seconds ({self.delivery_timeout_seconds}s) to provide a safety margin "
                "beyond provider delivery timeouts."
            )
        return self

    def effective_draft_generation_lease_seconds(self) -> float:
        """Return active draft-generation lease safety margin in seconds (> llm_timeout_seconds)."""
        if self.draft_generation_lease_seconds is not None:
            return float(self.draft_generation_lease_seconds)
        return float(self.llm_timeout_seconds) + DRAFT_GENERATION_LEASE_GRACE_SECONDS

    def effective_send_attempt_lease_seconds(self) -> float:
        """Return active send-attempt lease safety margin in seconds (> delivery_timeout_seconds)."""
        if self.send_attempt_lease_seconds is not None:
            return float(self.send_attempt_lease_seconds)
        return float(self.delivery_timeout_seconds) + SEND_ATTEMPT_LEASE_GRACE_SECONDS

    # Reoon Email Verification
    reoon_api_key: str | None = None
    reoon_timeout_seconds: float = Field(
        default=90.0,
        description="Timeout in seconds for Reoon Power Mode verification requests (Reoon recommends >=60s).",
    )

    # Zoho Mail (SMTP / IMAP)
    zoho_smtp_host: str = "smtp.zoho.com"
    zoho_smtp_port: int = 587
    zoho_smtp_username: str | None = None
    zoho_smtp_password: str | None = None
    zoho_sender_email: str | None = None
    zoho_imap_host: str = "imap.zoho.com"
    zoho_imap_port: int = 993

    # Google Sheets Integration
    google_credentials_path: str | None = None
    google_sheets_id: str | None = None

    # Pydantic v2 settings configuration
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    def validate_gemini_credentials(self) -> str:
        """Validate Gemini API key on-demand when drafting is invoked."""
        if not self.gemini_api_key or not self.gemini_api_key.strip():
            raise MissingCredentialError(
                "Gemini API key is unconfigured. Set GEMINI_API_KEY in your .env file."
            )
        return self.gemini_api_key

    def validate_reoon_credentials(self) -> str:
        """Validate Reoon API key on-demand when email verification is invoked."""
        if not self.reoon_api_key or not self.reoon_api_key.strip():
            raise MissingCredentialError(
                "Reoon API key is unconfigured. Set REOON_API_KEY in your .env file."
            )
        return self.reoon_api_key

    def validate_zoho_smtp_credentials(self) -> tuple[str, str, str]:
        """Validate Zoho SMTP credentials on-demand when live sending is initiated."""
        if not self.zoho_smtp_username or not self.zoho_smtp_password or not self.zoho_sender_email:
            raise MissingCredentialError(
                "Zoho SMTP credentials incomplete. Configure ZOHO_SMTP_USERNAME, "
                "ZOHO_SMTP_PASSWORD, and ZOHO_SENDER_EMAIL in .env."
            )
        return self.zoho_smtp_username, self.zoho_smtp_password, self.zoho_sender_email

    def validate_zoho_imap_credentials(self) -> tuple[str, str]:
        """Validate Zoho IMAP credentials on-demand when inbox polling is invoked."""
        if not self.zoho_smtp_username or not self.zoho_smtp_password:
            raise MissingCredentialError(
                "Zoho IMAP credentials incomplete. Configure ZOHO_SMTP_USERNAME and "
                "ZOHO_SMTP_PASSWORD in .env."
            )
        return self.zoho_smtp_username, self.zoho_smtp_password

    def validate_google_sheets_credentials(self) -> tuple[str, str]:
        """Validate Google Sheets credentials on-demand when sync is invoked."""
        if not self.google_credentials_path or not self.google_sheets_id:
            raise MissingCredentialError(
                "Google Sheets credentials incomplete. Configure GOOGLE_CREDENTIALS_PATH "
                "and GOOGLE_SHEETS_ID in .env."
            )
        return self.google_credentials_path, self.google_sheets_id


@lru_cache()
def get_settings() -> Settings:
    """Return cached application settings singleton."""
    return Settings()
