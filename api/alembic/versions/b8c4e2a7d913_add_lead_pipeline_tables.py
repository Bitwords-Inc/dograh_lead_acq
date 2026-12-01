"""Add the Lead Pipeline tables (lead acquisition: verify -> score -> call).

Brings dograh_caller into Dograh: services.yaml becomes ``lead_services``,
pulled batches become ``lead_batches``, the Excel pipeline tracker and results
sheets become ``lead_pipeline_items``, and the campaigns a batch creates are
recorded in ``lead_batch_campaigns``.

Revision ID: b8c4e2a7d913
Revises: f3a9c21b7e40
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b8c4e2a7d913"
down_revision = "f3a9c21b7e40"
branch_labels = None
depends_on = None


def _now():
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=True,
        server_default=sa.text("now()"),
    )


def _updated():
    return sa.Column(
        "updated_at",
        sa.DateTime(timezone=True),
        nullable=True,
        server_default=sa.text("now()"),
    )


def _org():
    return sa.Column(
        "organization_id",
        sa.Integer(),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )


def _jsonb(name, default, nullable=False):
    return sa.Column(
        name,
        JSONB(),
        nullable=nullable,
        server_default=None if default is None else sa.text(f"'{default}'::jsonb"),
    )


def upgrade():
    op.create_table(
        "lead_services",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column("service_key", sa.String(64), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column(
            "description", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column("good_fit", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("not_a_fit", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "workflow_id",
            sa.Integer(),
            sa.ForeignKey("workflows.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        _now(),
        _updated(),
        sa.UniqueConstraint(
            "organization_id", "service_key", name="uq_lead_services_org_key"
        ),
    )
    op.create_index("ix_lead_services_org", "lead_services", ["organization_id"])

    op.create_table(
        "lead_batches",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column(
            "parent_batch_id",
            sa.Integer(),
            sa.ForeignKey("lead_batches.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("batch_key", sa.String(128), nullable=False),
        sa.Column("label", sa.String(255), nullable=True),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="ingested"),
        sa.Column(
            "score_only", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "retry_failed_calls",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "cancel_requested",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "is_legacy", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "total_leads", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        _jsonb("settings_snapshot", "{}"),
        _jsonb("source_meta", "{}"),
        sa.Column("lease_token", sa.String(64), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        _now(),
        _updated(),
        sa.UniqueConstraint(
            "organization_id", "batch_key", name="uq_lead_batches_org_key"
        ),
    )
    op.create_index(
        "ix_lead_batches_org_created", "lead_batches", ["organization_id", "created_at"]
    )
    op.create_index(
        "ix_lead_batches_active",
        "lead_batches",
        ["status"],
        postgresql_where=sa.text(
            "status IN ('ingested', 'verifying', 'scoring', 'dispatching', 'dialing')"
        ),
    )

    op.create_table(
        "lead_pipeline_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column(
            "batch_id",
            sa.Integer(),
            sa.ForeignKey("lead_batches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "position", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("lead_ref", sa.String(64), nullable=False),
        sa.Column("legacy_lead_id", sa.String(64), nullable=True),
        sa.Column("source_key", sa.String(128), nullable=False),
        sa.Column("source_lead_id", sa.String(255), nullable=True),
        sa.Column("source_label", sa.String(255), nullable=True),
        sa.Column(
            "previous_item_id",
            sa.Integer(),
            sa.ForeignKey("lead_pipeline_items.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "times_processed", sa.Integer(), nullable=False, server_default=sa.text("1")
        ),
        sa.Column("business", sa.String(512), nullable=True),
        sa.Column("stage", sa.String(32), nullable=False, server_default="incoming"),
        sa.Column("status", sa.String(64), nullable=True),
        sa.Column("status_detail", sa.Text(), nullable=True),
        sa.Column(
            "is_final", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=True,
            server_default=sa.text("now()"),
        ),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("call_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        _updated(),
        sa.Column("phone_raw", sa.Text(), nullable=True),
        sa.Column("phone_e164", sa.String(32), nullable=True),
        sa.Column("phone_location", sa.String(128), nullable=True),
        sa.Column("phone_timezone", sa.String(128), nullable=True),
        sa.Column("verification_result", sa.String(16), nullable=True),
        sa.Column("verification_reason", sa.String(128), nullable=True),
        sa.Column(
            "blocks_redial",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("decision_result", sa.String(16), nullable=True),
        sa.Column(
            "assigned_service_id",
            sa.Integer(),
            sa.ForeignKey("lead_services.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("assigned_service_name", sa.String(255), nullable=True),
        sa.Column(
            "best_service_id",
            sa.Integer(),
            sa.ForeignKey("lead_services.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("best_service_name", sa.String(255), nullable=True),
        sa.Column("best_probability", sa.Float(), nullable=True),
        sa.Column("threshold_used", sa.Float(), nullable=True),
        sa.Column("decision_model", sa.String(128), nullable=True),
        sa.Column("decision_summary", sa.Text(), nullable=True),
        sa.Column("decision_verdict", sa.Text(), nullable=True),
        _jsonb("service_scores", "[]"),
        sa.Column(
            "campaign_id",
            sa.Integer(),
            sa.ForeignKey("campaigns.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "queued_run_id",
            sa.Integer(),
            sa.ForeignKey("queued_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "workflow_run_id",
            sa.Integer(),
            sa.ForeignKey("workflow_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "call_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("call_status", sa.String(32), nullable=True),
        sa.Column("call_disposition", sa.String(255), nullable=True),
        sa.Column("mapped_call_disposition", sa.String(255), nullable=True),
        sa.Column("call_duration_s", sa.Float(), nullable=True),
        _jsonb("call_tags", "[]"),
        sa.Column(
            "call_transferred",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("transferred_at", sa.DateTime(timezone=True), nullable=True),
        _jsonb("extracted_variables", None, nullable=True),
        _jsonb("raw_payload", "{}"),
        _jsonb("legacy_call", None, nullable=True),
        sa.UniqueConstraint(
            "organization_id", "lead_ref", name="uq_lead_items_org_ref"
        ),
    )
    op.create_index(
        "ix_lead_items_batch_stage",
        "lead_pipeline_items",
        ["organization_id", "batch_id", "stage"],
    )
    op.create_index(
        "ix_lead_items_org_source_key",
        "lead_pipeline_items",
        ["organization_id", "source_key"],
    )
    op.create_index("ix_lead_items_campaign", "lead_pipeline_items", ["campaign_id"])
    op.create_index(
        "ix_lead_items_workflow_run", "lead_pipeline_items", ["workflow_run_id"]
    )
    op.create_index(
        "ix_lead_items_redial_block",
        "lead_pipeline_items",
        ["organization_id", "phone_e164"],
        postgresql_where=sa.text("blocks_redial IS TRUE"),
    )
    op.create_index(
        "ix_lead_items_transferred",
        "lead_pipeline_items",
        ["organization_id"],
        postgresql_where=sa.text("call_transferred IS TRUE"),
    )
    op.create_index(
        "ix_lead_items_calling",
        "lead_pipeline_items",
        ["stage"],
        postgresql_where=sa.text("stage = 'calling'"),
    )

    op.create_table(
        "lead_batch_campaigns",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column(
            "batch_id",
            sa.Integer(),
            sa.ForeignKey("lead_batches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "lead_service_id",
            sa.Integer(),
            sa.ForeignKey("lead_services.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "campaign_id",
            sa.Integer(),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "total_queued", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        _now(),
        sa.UniqueConstraint("campaign_id", name="uq_lead_batch_campaigns_campaign"),
    )
    op.create_index(
        "ix_lead_batch_campaigns_batch", "lead_batch_campaigns", ["batch_id"]
    )


def downgrade():
    op.drop_index("ix_lead_batch_campaigns_batch", table_name="lead_batch_campaigns")
    op.drop_table("lead_batch_campaigns")
    for name in (
        "ix_lead_items_calling",
        "ix_lead_items_transferred",
        "ix_lead_items_redial_block",
        "ix_lead_items_workflow_run",
        "ix_lead_items_campaign",
        "ix_lead_items_org_source_key",
        "ix_lead_items_batch_stage",
    ):
        op.drop_index(name, table_name="lead_pipeline_items")
    op.drop_table("lead_pipeline_items")
    op.drop_index("ix_lead_batches_active", table_name="lead_batches")
    op.drop_index("ix_lead_batches_org_created", table_name="lead_batches")
    op.drop_table("lead_batches")
    op.drop_index("ix_lead_services_org", table_name="lead_services")
    op.drop_table("lead_services")
