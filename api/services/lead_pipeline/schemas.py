"""Request/response schemas for the Lead Pipeline API."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class LeadServiceRequest(BaseModel):
    service_key: str = Field(..., pattern=r"^[a-z0-9_]+$", max_length=64)
    name: str = Field(..., min_length=1, max_length=255)
    description: str = Field(..., min_length=1)
    good_fit: str = ""
    not_a_fit: str = ""
    workflow_id: int | None = Field(default=None, gt=0)
    enabled: bool = True
    sort_order: int = 0


class LeadServiceUpdateRequest(BaseModel):
    service_key: str | None = Field(
        default=None, pattern=r"^[a-z0-9_]+$", max_length=64
    )
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, min_length=1)
    good_fit: str | None = None
    not_a_fit: str | None = None
    workflow_id: int | None = Field(default=None, gt=0)
    clear_workflow: bool = False
    enabled: bool | None = None
    sort_order: int | None = None


class LeadServiceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    service_key: str
    name: str
    description: str
    good_fit: str
    not_a_fit: str
    workflow_id: int | None
    workflow_name: str | None = None
    required_variables: list[str] = []
    enabled: bool
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None


class ServicesYamlImportRequest(BaseModel):
    yaml_text: str = Field(..., min_length=1, max_length=500_000)
    workflow_map: dict[str, int] = {}


class StreamerRunRequest(BaseModel):
    batches: int = Field(default=1, ge=1, le=100)
    batch_size: int = Field(default=300, ge=1, le=1000)
    score_only: bool = False
    retry_failed_calls: bool = False


class LeadsRunRequest(BaseModel):
    """Leads sent by other code (replaces dograh_caller's ``run(leads)``)."""

    leads: list[dict[str, Any]] = Field(..., min_length=1, max_length=10000)
    label: str | None = Field(default=None, max_length=255)
    score_only: bool = False
    retry_failed_calls: bool = False


class LeadBatchCampaignResponse(BaseModel):
    campaign_id: int
    name: str
    state: str
    lead_service_id: int | None
    total_queued: int


class LeadBatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    batch_key: str
    label: str | None
    source_type: str
    status: str
    score_only: bool
    retry_failed_calls: bool
    cancel_requested: bool
    is_legacy: bool
    total_leads: int
    parent_batch_id: int | None
    last_error: str | None
    source_meta: dict[str, Any] = {}
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime | None
    campaigns: list[LeadBatchCampaignResponse] = []


class LeadBatchListResponse(BaseModel):
    batches: list[LeadBatchResponse]
    total: int


class LeadItemSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    batch_id: int
    lead_ref: str
    business: str | None
    stage: str
    status: str | None
    status_detail: str | None
    phone_e164: str | None
    phone_location: str | None
    verification_reason: str | None
    decision_result: str | None
    assigned_service_name: str | None
    best_service_name: str | None
    best_probability: float | None
    decision_verdict: str | None
    campaign_id: int | None
    workflow_run_id: int | None
    call_status: str | None
    call_disposition: str | None
    call_duration_s: float | None
    call_transferred: bool
    call_attempts: int
    received_at: datetime | None
    updated_at: datetime | None


class LeadItemDetail(LeadItemSummary):
    legacy_lead_id: str | None
    source_key: str
    source_lead_id: str | None
    source_label: str | None
    previous_item_id: int | None
    times_processed: int
    phone_raw: str | None
    phone_timezone: str | None
    verification_result: str | None
    threshold_used: float | None
    decision_model: str | None
    decision_summary: str | None
    service_scores: list[dict[str, Any]] = []
    mapped_call_disposition: str | None
    call_tags: list[Any] = []
    extracted_variables: dict[str, Any] | None
    transferred_at: datetime | None
    verified_at: datetime | None
    decided_at: datetime | None
    queued_at: datetime | None
    call_started_at: datetime | None
    finished_at: datetime | None
    blocks_redial: bool
    raw_payload: dict[str, Any] = {}
    legacy_call: dict[str, Any] | None
    campaign_name: str | None = None
    workflow_id: int | None = None


class LeadItemListResponse(BaseModel):
    leads: list[LeadItemSummary]
    total: int


class LeadPipelineSummaryResponse(BaseModel):
    counts: dict[str, int]
    services: list[dict[str, Any]]
    active_batches: list[LeadBatchResponse]


class LeadPipelineSettingsRequest(BaseModel):
    """Partial settings update; see services/lead_pipeline/settings.py."""

    model_config = ConfigDict(extra="forbid")

    lead_source_url: str | None = None
    lead_source_token: str | None = None
    lead_source_timeout_seconds: int | None = None
    gemini_provider_connection_uuid: str | None = None
    gemini_api_key: str | None = None
    gemini_model: str | None = None
    gemini_thinking_level: str | None = None
    gemini_timeout_seconds: int | None = None
    gemini_max_attempts: int | None = None
    decision_concurrency: int | None = None
    interest_threshold: float | None = None
    lead_max_field_chars: int | None = None
    lead_max_state_chars: int | None = None
    allowed_phone_regions: list[str] | None = None
    skip_already_called: bool | None = None
    lead_batch_size: int | None = None
    retry_max_attempts: int | None = None
    send_all_fields: bool | None = None
    extra_fields: list[str] | None = None
    campaign_name_date_format: str | None = None
    telephony_configuration_id: int | None = None
    max_concurrency: int | None = None
    rate_limit_per_second: int | None = None
    retry_config: dict[str, Any] | None = None
    calling_hours: dict[str, Any] | None = None
    closer_name: str | None = None
    closer_phone: str | None = None
    campaign_user_id: int | None = None
    not_reached_dispositions: list[str] | None = None
    transfer_dispositions: list[str] | None = None


class LeadPipelineCheckResponse(BaseModel):
    ok: bool
    checks: list[dict[str, Any]]


ExportKind = Literal["results", "transferred"]
ExportFormat = Literal["csv", "xlsx"]
