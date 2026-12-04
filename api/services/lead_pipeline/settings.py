"""Lead Pipeline settings, stored per organization (LEAD_PIPELINE_CONFIG).

These replace dograh_caller's .env / config.py values. Secrets (the streamer
token, an inline Gemini key) never leave the server unmasked.
"""

from __future__ import annotations

import os
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from api.enums import OrganizationConfigurationKey
from api.services.configuration.masking import is_mask_of, mask_key

VALID_THINKING_LEVELS = ("MINIMAL", "LOW", "MEDIUM", "HIGH")

DEFAULT_EXTRA_FIELDS = [
    "company",
    "company_name",
    "business_name",
    "contact_name",
    "contact_title",
    "category",
    "industry",
    "city",
    "state",
    "location",
    "lead_id",
]

DEFAULT_NOT_REACHED = [
    "busy",
    "no-answer",
    "no_answer",
    "failed",
    "error",
    "canceled",
    "cancelled",
    "voicemail",
    "voicemail_detected",
    "machine",
]

DEFAULT_TRANSFER_DISPOSITIONS = ["transfer_call", "call_transferred"]


class LeadRetryConfig(BaseModel):
    """Dograh's in-campaign quick retries (busy / no answer / voicemail)."""

    enabled: bool = True
    max_retries: int = Field(default=1, ge=0, le=10)
    retry_delay_seconds: int = Field(default=120, ge=30, le=3600)
    retry_on_busy: bool = True
    retry_on_no_answer: bool = True
    retry_on_voicemail: bool = False


class CallingHours(BaseModel):
    """When leads may be called, in each lead's own time zone.

    The calling course: call between 9 AM and 7 PM their time. Leads are
    grouped into one campaign per time zone so Dograh's campaign schedule
    holds each call until it is a decent hour where the contractor is.
    """

    enabled: bool = True
    start_time: str = "09:00"
    end_time: str = "19:00"
    # 0 = Monday ... 6 = Sunday
    days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])
    # Used when a number's time zone is unknown
    fallback_timezone: str = "America/New_York"

    @field_validator("start_time", "end_time")
    @classmethod
    def _hhmm(cls, value: str) -> str:
        value = (value or "").strip()
        try:
            hours, minutes = value.split(":")
            h, m = int(hours), int(minutes)
        except ValueError as exc:
            raise ValueError("times must look like 09:00") from exc
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("times must look like 09:00")
        return f"{h:02d}:{m:02d}"

    @field_validator("days")
    @classmethod
    def _days(cls, value: list[int]) -> list[int]:
        days = sorted({int(d) for d in value})
        if not days or any(d < 0 or d > 6 for d in days):
            raise ValueError("days must be 0 (Monday) to 6 (Sunday), at least one")
        return days

    @field_validator("fallback_timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo

        value = (value or "").strip()
        try:
            ZoneInfo(value)
        except Exception as exc:
            raise ValueError(f"Unknown time zone: {value}") from exc
        return value

    @model_validator(mode="after")
    def _window(self) -> CallingHours:
        if self.start_time >= self.end_time:
            raise ValueError("start_time must be before end_time")
        return self

    def zone_for(self, phone_timezone: str | None) -> str:
        from zoneinfo import ZoneInfo

        if phone_timezone:
            try:
                ZoneInfo(phone_timezone)
                return phone_timezone
            except Exception:  # noqa: BLE001 - unknown zone names fall back
                pass
        return self.fallback_timezone

    def schedule_config(self, zone: str) -> dict[str, Any]:
        """Dograh campaign ``schedule_config`` for one time zone."""
        return {
            "enabled": True,
            "timezone": zone,
            "slots": [
                {
                    "day_of_week": day,
                    "start_time": self.start_time,
                    "end_time": self.end_time,
                }
                for day in self.days
            ],
        }


class LeadPipelineSettings(BaseModel):
    # Lead streamer (scraper side, stays an external service)
    lead_source_url: str = "https://ai-sdr.grobots.ai"
    lead_source_token: str = ""
    lead_source_timeout_seconds: int = Field(default=180, ge=30, le=600)

    # Gemini scoring. Preferred: an org Google provider connection. Fallbacks:
    # an inline key here, then the server's GEMINI_API_KEY environment variable.
    gemini_provider_connection_uuid: str | None = None
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    gemini_thinking_level: str = "MEDIUM"
    gemini_timeout_seconds: int = Field(default=60, ge=5, le=600)
    gemini_max_attempts: int = Field(default=4, ge=1, le=10)
    decision_concurrency: int = Field(default=8, ge=1, le=32)
    interest_threshold: float = Field(default=0.80, gt=0, le=1)
    lead_max_field_chars: int = Field(default=2000, ge=100, le=30000)
    lead_max_state_chars: int = Field(default=12000, ge=500, le=100000)

    # Number checks
    allowed_phone_regions: list[str] = Field(default_factory=lambda: ["US"])
    skip_already_called: bool = True

    # Batches
    lead_batch_size: int = Field(default=300, ge=1, le=1000)
    retry_max_attempts: int = Field(default=3, ge=0, le=10)

    # What the calling agent receives
    send_all_fields: bool = False
    extra_fields: list[str] = Field(default_factory=lambda: list(DEFAULT_EXTRA_FIELDS))
    campaign_name_date_format: str = "%Y-%m-%d"

    # Campaigns
    telephony_configuration_id: int | None = None
    max_concurrency: int | None = Field(default=None, ge=1)
    rate_limit_per_second: int = Field(default=1, ge=1)
    retry_config: LeadRetryConfig = Field(default_factory=LeadRetryConfig)
    calling_hours: CallingHours = Field(default_factory=CallingHours)
    # The person the calling agent hands a warm lead to (named in the agent
    # scripts created from the standard templates).
    closer_name: str = Field(default="Ryan", min_length=1, max_length=60)
    # Optional destination number / SIP URI for live warm transfer tool calls.
    closer_phone: str = Field(default="", max_length=40)
    # User recorded as the creator of campaigns started by background jobs
    # (Dograh requires one). Defaults to the batch creator, then the first
    # member of the organization.
    campaign_user_id: int | None = None

    # Call outcome rules
    not_reached_dispositions: list[str] = Field(
        default_factory=lambda: list(DEFAULT_NOT_REACHED)
    )
    transfer_dispositions: list[str] = Field(
        default_factory=lambda: list(DEFAULT_TRANSFER_DISPOSITIONS)
    )

    @field_validator("gemini_thinking_level")
    @classmethod
    def _thinking(cls, value: str) -> str:
        value = (value or "").strip().upper()
        if value not in VALID_THINKING_LEVELS:
            raise ValueError(
                f"gemini_thinking_level must be one of {', '.join(VALID_THINKING_LEVELS)}"
            )
        return value

    @field_validator("allowed_phone_regions")
    @classmethod
    def _regions(cls, value: list[str]) -> list[str]:
        regions = [r.strip().upper() for r in value if r and r.strip()]
        if not regions:
            raise ValueError("allowed_phone_regions needs at least one region, e.g. US")
        return regions

    @field_validator(
        "extra_fields", "not_reached_dispositions", "transfer_dispositions"
    )
    @classmethod
    def _lower_list(cls, value: list[str]) -> list[str]:
        return [v.strip().lower() for v in value if v and v.strip()]

    @field_validator("lead_source_url")
    @classmethod
    def _url(cls, value: str) -> str:
        return (value or "").strip().rstrip("/")

    @field_validator("closer_phone")
    @classmethod
    def _closer_phone(cls, value: str) -> str:
        return (value or "").strip()

    def snapshot(self) -> dict[str, Any]:
        """What a batch freezes when it is created (no secrets)."""
        data = self.model_dump()
        for secret in ("lead_source_token", "gemini_api_key"):
            data.pop(secret, None)
        return data


SECRET_FIELDS = ("lead_source_token", "gemini_api_key")
CONFIG_KEY = OrganizationConfigurationKey.LEAD_PIPELINE_CONFIG.value


async def load_settings(db, organization_id: int) -> LeadPipelineSettings:
    raw = await db.get_configuration_value(organization_id, CONFIG_KEY, default=None)
    if not isinstance(raw, dict):
        return LeadPipelineSettings()
    try:
        return LeadPipelineSettings(**raw)
    except Exception:  # noqa: BLE001 - a bad stored value must not break the feature
        known = {k: v for k, v in raw.items() if k in LeadPipelineSettings.model_fields}
        try:
            return LeadPipelineSettings(**known)
        except Exception:  # noqa: BLE001
            return LeadPipelineSettings()


def masked_settings(settings: LeadPipelineSettings) -> dict[str, Any]:
    data = settings.model_dump()
    for name in SECRET_FIELDS:
        data[name] = mask_key(data[name]) if data.get(name) else ""
    return data


async def save_settings(
    db, organization_id: int, incoming: dict[str, Any]
) -> LeadPipelineSettings:
    """Validate and store settings. A masked secret sent back unchanged keeps
    the stored value."""
    current = await load_settings(db, organization_id)
    merged = current.model_dump()
    for key, value in incoming.items():
        if key in SECRET_FIELDS and isinstance(value, str):
            stored = getattr(current, key)
            if stored and value and is_mask_of(value, stored):
                continue
        merged[key] = value
    settings = LeadPipelineSettings(**merged)
    await db.upsert_configuration(organization_id, CONFIG_KEY, settings.model_dump())
    return settings


def _first_key(value: Any) -> str:
    if isinstance(value, list):
        return next((str(v) for v in value if v), "")
    return str(value or "")


async def resolve_gemini_auth(
    db, organization_id: int, settings: LeadPipelineSettings
) -> dict[str, Any] | None:
    """Resolve Google Gemini API key or Google Vertex credentials for this org."""
    if settings.gemini_provider_connection_uuid:
        connection = await db.get_provider_connection(
            organization_id, settings.gemini_provider_connection_uuid
        )
        if connection is not None:
            if connection.provider in ("google", "google_realtime"):
                key = _first_key((connection.credentials or {}).get("api_key"))
                if key:
                    return {"provider": "google", "api_key": key}
            elif connection.provider in ("google_vertex", "google_vertex_realtime"):
                conn_settings = connection.connection_settings or {}
                project_id = conn_settings.get("project_id")
                if project_id:
                    return {
                        "provider": "google_vertex",
                        "project_id": str(project_id),
                        "location": str(conn_settings.get("location") or "global"),
                        "credentials": (connection.credentials or {}).get(
                            "credentials"
                        ),
                    }
    if settings.gemini_api_key:
        return {"provider": "google", "api_key": settings.gemini_api_key}
    env_key = os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GEMINI_API", "")
    if env_key:
        return {"provider": "google", "api_key": env_key}
    return None


async def resolve_gemini_api_key(
    db, organization_id: int, settings: LeadPipelineSettings
) -> str:
    """The Gemini key for this org: provider connection, inline key, then env."""
    auth = await resolve_gemini_auth(db, organization_id, settings)
    if auth and auth.get("api_key"):
        return str(auth["api_key"])
    return ""
