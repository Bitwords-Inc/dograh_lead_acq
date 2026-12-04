# ---------------------------------------------------------------------------
# Lead Pipeline (lead acquisition: verify -> score -> call)
#
# Ported from the standalone dograh_caller. These tables replace its Excel
# state (pipeline_tracker.xlsx, call_results.xlsx, transferred_calls.xlsx),
# services.yaml and the pulled_batches/*.json files.
# ---------------------------------------------------------------------------

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from api.db.models import Base


class LeadServiceModel(Base):
    """A service the organization sells; Gemini scores every lead against it.

    Replaces dograh_caller's services.yaml. ``workflow_id`` is the agent that
    calls leads assigned to this service.
    """

    __tablename__ = "lead_services"

    id = Column(Integer, primary_key=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    service_key = Column(String(64), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=False, default="")
    good_fit = Column(Text, nullable=False, default="", server_default=text("''"))
    not_a_fit = Column(Text, nullable=False, default="", server_default=text("''"))
    workflow_id = Column(
        Integer, ForeignKey("workflows.id", ondelete="SET NULL"), nullable=True
    )
    enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    sort_order = Column(Integer, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    workflow = relationship("WorkflowModel")

    __table_args__ = (
        UniqueConstraint(
            "organization_id", "service_key", name="uq_lead_services_org_key"
        ),
        Index("ix_lead_services_org", "organization_id"),
    )


class LeadBatchModel(Base):
    """One unit of leads processed together (a streamer pull, an upload, a retry).

    Replaces dograh_caller's pulled_batches/*.pending.json / *.progress.json and
    the decision/call retry JSON files.
    """

    __tablename__ = "lead_batches"

    id = Column(Integer, primary_key=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    parent_batch_id = Column(
        Integer, ForeignKey("lead_batches.id", ondelete="SET NULL"), nullable=True
    )
    batch_key = Column(String(128), nullable=False)
    label = Column(String(255), nullable=True)
    # lead_streamer | xlsx_upload | csv_upload | json_upload | api |
    # decision_retry | call_retry | legacy_import
    source_type = Column(String(32), nullable=False)
    # waiting (saved, not started) | ingested | verifying | scoring |
    # dispatching | dialing | completed | interrupted | failed
    status = Column(
        String(32), nullable=False, default="ingested", server_default="ingested"
    )
    score_only = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    retry_failed_calls = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    cancel_requested = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_legacy = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    total_leads = Column(Integer, nullable=False, default=0, server_default=text("0"))
    settings_snapshot = Column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    source_meta = Column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    lease_token = Column(String(64), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        UniqueConstraint(
            "organization_id", "batch_key", name="uq_lead_batches_org_key"
        ),
        Index("ix_lead_batches_org_created", "organization_id", "created_at"),
        Index(
            "ix_lead_batches_active",
            "status",
            postgresql_where=text(
                "status IN ('ingested', 'verifying', 'scoring', 'dispatching', 'dialing')"
            ),
        ),
    )


class LeadPipelineItemModel(Base):
    """One lead's journey through the pipeline (one row per lead per batch).

    Replaces dograh_caller's pipeline_tracker.xlsx row and its call_results.xlsx
    and transferred_calls.xlsx rows. Call fields are derived from the lead's
    queued_runs / workflow_runs by the reconciler: they are a read model, not
    the source of truth for the call.
    """

    __tablename__ = "lead_pipeline_items"

    id = Column(Integer, primary_key=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    batch_id = Column(
        Integer, ForeignKey("lead_batches.id", ondelete="CASCADE"), nullable=False
    )
    position = Column(Integer, nullable=False, default=0, server_default=text("0"))
    lead_ref = Column(String(64), nullable=False)
    legacy_lead_id = Column(String(64), nullable=True)
    source_key = Column(String(128), nullable=False)
    source_lead_id = Column(String(255), nullable=True)
    source_label = Column(String(255), nullable=True)
    previous_item_id = Column(
        Integer,
        ForeignKey("lead_pipeline_items.id", ondelete="SET NULL"),
        nullable=True,
    )
    times_processed = Column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    business = Column(String(512), nullable=True)

    # Lifecycle (stage vocabulary kept from dograh_caller's pipeline tracker)
    stage = Column(
        String(32), nullable=False, default="incoming", server_default="incoming"
    )
    status = Column(String(64), nullable=True)
    status_detail = Column(Text, nullable=True)
    is_final = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    received_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    verified_at = Column(DateTime(timezone=True), nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    queued_at = Column(DateTime(timezone=True), nullable=True)
    call_started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    # Number verification
    phone_raw = Column(Text, nullable=True)
    phone_e164 = Column(String(32), nullable=True)
    phone_location = Column(String(128), nullable=True)
    phone_timezone = Column(String(128), nullable=True)
    verification_result = Column(String(16), nullable=True)
    verification_reason = Column(String(128), nullable=True)
    # True when this number must never be dialed again (answered, transferred,
    # or dialed with an unknown outcome). Replaces the "already called" scan of
    # dograh_caller's spreadsheets.
    blocks_redial = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Gemini qualification
    decision_result = Column(String(16), nullable=True)
    assigned_service_id = Column(
        Integer, ForeignKey("lead_services.id", ondelete="SET NULL"), nullable=True
    )
    assigned_service_name = Column(String(255), nullable=True)
    best_service_id = Column(
        Integer, ForeignKey("lead_services.id", ondelete="SET NULL"), nullable=True
    )
    best_service_name = Column(String(255), nullable=True)
    best_probability = Column(Float, nullable=True)
    threshold_used = Column(Float, nullable=True)
    decision_model = Column(String(128), nullable=True)
    decision_summary = Column(Text, nullable=True)
    decision_verdict = Column(Text, nullable=True)
    service_scores = Column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    # Call (derived from queued_runs / workflow_runs)
    campaign_id = Column(
        Integer, ForeignKey("campaigns.id", ondelete="SET NULL"), nullable=True
    )
    queued_run_id = Column(
        Integer, ForeignKey("queued_runs.id", ondelete="SET NULL"), nullable=True
    )
    workflow_run_id = Column(
        Integer, ForeignKey("workflow_runs.id", ondelete="SET NULL"), nullable=True
    )
    call_attempts = Column(Integer, nullable=False, default=0, server_default=text("0"))
    call_status = Column(String(32), nullable=True)
    call_disposition = Column(String(255), nullable=True)
    mapped_call_disposition = Column(String(255), nullable=True)
    call_duration_s = Column(Float, nullable=True)
    call_tags = Column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    call_transferred = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    transferred_at = Column(DateTime(timezone=True), nullable=True)
    extracted_variables = Column(JSONB, nullable=True)

    raw_payload = Column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # Call data imported from dograh_caller's spreadsheets whose run is not in
    # this database: {"run_id", "campaign_id", "campaign_name", "agent_name",
    # "transcript_url", "recording_url"}.
    legacy_call = Column(JSONB, nullable=True)

    batch = relationship("LeadBatchModel")

    __table_args__ = (
        UniqueConstraint("organization_id", "lead_ref", name="uq_lead_items_org_ref"),
        Index("ix_lead_items_batch_stage", "organization_id", "batch_id", "stage"),
        Index("ix_lead_items_org_source_key", "organization_id", "source_key"),
        Index("ix_lead_items_campaign", "campaign_id"),
        Index("ix_lead_items_workflow_run", "workflow_run_id"),
        Index(
            "ix_lead_items_redial_block",
            "organization_id",
            "phone_e164",
            postgresql_where=text("blocks_redial IS TRUE"),
        ),
        Index(
            "ix_lead_items_transferred",
            "organization_id",
            postgresql_where=text("call_transferred IS TRUE"),
        ),
        Index(
            "ix_lead_items_calling",
            "stage",
            postgresql_where=text("stage = 'calling'"),
        ),
    )


class LeadBatchCampaignModel(Base):
    """The Dograh campaign a batch created for one service."""

    __tablename__ = "lead_batch_campaigns"

    id = Column(Integer, primary_key=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    batch_id = Column(
        Integer, ForeignKey("lead_batches.id", ondelete="CASCADE"), nullable=False
    )
    lead_service_id = Column(
        Integer, ForeignKey("lead_services.id", ondelete="SET NULL"), nullable=True
    )
    campaign_id = Column(
        Integer, ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    total_queued = Column(Integer, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))

    __table_args__ = (
        UniqueConstraint("campaign_id", name="uq_lead_batch_campaigns_campaign"),
        Index("ix_lead_batch_campaigns_batch", "batch_id"),
    )
