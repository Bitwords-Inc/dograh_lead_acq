"""Hand qualified leads to Dograh campaigns.

One campaign per (batch, service), with ``source_type="lead-batch"``. When
calling hours are on (the default), leads are also split by their time zone:
one campaign per (batch, service, zone), each with a Dograh ``schedule_config``
so nobody is called outside the window in their own time. The
campaign's leads are not uploaded as a CSV: when Dograh starts the campaign,
its source sync (``LeadBatchSyncService``) turns the batch's waiting leads
into queued runs, so a campaign never holds a lead twice.

A lead that lacks a value for a {{variable}} its agent requires is left out
on its own (``not_sent``) instead of failing the whole campaign.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from loguru import logger

from api.services.lead_pipeline.call_context import (
    call_context,
    missing_required,
    used_template_variables,
)
from api.services.lead_pipeline.settings import LeadPipelineSettings

LEAD_BATCH_SOURCE_TYPE = "lead-batch"


class LaunchBlockedError(RuntimeError):
    """Campaigns cannot be created at all (e.g. no telephony configured)."""


def campaign_source_id(batch_id: int, service_id: int, zone: str | None = None) -> str:
    base = f"{batch_id}:{service_id}"
    return f"{base}:{zone}" if zone else base


def parse_campaign_source_id(source_id: str) -> tuple[int, int, str | None]:
    """(batch_id, service_id, time zone or None). Zone names contain "/" but
    never ":", so the third part is the whole remainder."""
    parts = str(source_id).split(":", 2)
    if len(parts) < 2:
        raise ValueError(f"Invalid lead batch source id: {source_id}")
    zone = parts[2] if len(parts) == 3 and parts[2] else None
    return int(parts[0]), int(parts[1]), zone


def lead_zone(item: Any, settings: LeadPipelineSettings) -> str | None:
    """The campaign time zone a lead belongs to, or None without calling hours."""
    if not settings.calling_hours.enabled:
        return None
    return settings.calling_hours.zone_for(getattr(item, "phone_timezone", None))


def workflow_variables(workflow: Any) -> tuple[set[str], set[str]]:
    """(required, used) template variables of a workflow's released version."""
    definition = getattr(workflow, "released_definition", None)
    workflow_json = getattr(definition, "workflow_json", None) if definition else None
    if not workflow_json:
        return set(), set()
    used = used_template_variables(workflow_json)
    required: set[str] = set()
    try:
        from api.services.workflow.dto import ReactFlowDTO
        from api.services.workflow.workflow_graph import WorkflowGraph

        graph = WorkflowGraph(
            ReactFlowDTO(**workflow_json), skip_instance_constraints_for={"trigger"}
        )
        required = set(graph.get_required_template_variables())
    except Exception as exc:  # noqa: BLE001 - same leniency as campaign creation
        logger.warning(
            f"Could not read required variables of workflow {workflow.id}: {exc}"
        )
    return required, used


def lead_context(
    item: Any,
    service_name: str,
    settings: LeadPipelineSettings,
    used: set[str],
) -> dict[str, Any]:
    fields: set[str] | None = None
    if not settings.send_all_fields:
        fields = set(used) | set(settings.extra_fields)
    ctx = call_context(
        item.raw_payload or {},
        item.phone_e164,
        service_name,
        fields=fields,
        time_zone=item.phone_timezone or "",
    )
    ctx["lead_ref"] = item.lead_ref
    ctx["lead_pipeline_item_id"] = str(item.id)
    # What qualification learned about the lead, for the agent's opener
    summary = getattr(item, "decision_summary", None)
    if summary:
        ctx["lead_summary"] = str(summary)[:600]
    source = getattr(item, "source_label", None)
    if source:
        ctx["lead_source"] = str(source)[:255]
    return ctx


async def resolve_campaign_user(db, organization_id: int, batch: Any, settings) -> int:
    """Dograh campaigns need a creator: settings, then batch creator, then the
    first member of the organization."""
    members = await db.get_organization_users(organization_id)
    member_ids = [u.id for u in members]
    for candidate in (settings.campaign_user_id, batch.created_by):
        if candidate and candidate in member_ids:
            return candidate
    if not member_ids:
        raise LaunchBlockedError("The organization has no users to own the campaigns.")
    return member_ids[0]


async def _clamped_limits(organization_id: int, settings) -> tuple[int | None, int]:
    from api.services.campaign.campaign_call_dispatcher import campaign_call_dispatcher

    org_limit = await campaign_call_dispatcher.get_org_concurrent_limit(organization_id)
    max_concurrency = settings.max_concurrency
    if max_concurrency is not None and org_limit:
        max_concurrency = min(max_concurrency, org_limit)
    rate = settings.rate_limit_per_second
    if org_limit:
        rate = min(rate, org_limit)
    return max_concurrency, max(1, rate)


async def launch_batch_campaigns(
    db,
    batch: Any,
    settings: LeadPipelineSettings,
) -> list[int]:
    """Create and start a campaign for each service with waiting leads.

    Returns the campaign ids started. Raises LaunchBlockedError when nothing
    can be dialed for a reason the operator must fix; the leads then stay
    ``qualified_waiting`` and the batch can be dispatched again later.
    """
    from api.services.campaign.runner import campaign_runner_service
    from api.services.telephony.outbound_readiness import (
        OutboundConfigurationNotFoundError,
        OutboundSetupIncompleteError,
        resolve_outbound_configuration_id,
    )

    organization_id = batch.organization_id
    waiting = await db.list_lead_items_for_batch(
        batch.id, organization_id, stages=["qualified_waiting"]
    )
    if not waiting:
        return []

    try:
        telephony_configuration_id = await resolve_outbound_configuration_id(
            settings.telephony_configuration_id, organization_id, db=db
        )
    except (OutboundSetupIncompleteError, OutboundConfigurationNotFoundError) as exc:
        raise LaunchBlockedError(
            f"Calls cannot be placed: {exc or 'set up an outbound telephony configuration'}"
        ) from exc

    user_id = await resolve_campaign_user(db, organization_id, batch, settings)
    max_concurrency, rate = await _clamped_limits(organization_id, settings)
    now = datetime.now(UTC)

    by_service: dict[int, list[Any]] = {}
    for item in waiting:
        by_service.setdefault(item.assigned_service_id, []).append(item)

    started: list[int] = []
    for service_id, items in by_service.items():
        service = (
            await db.get_lead_service(service_id, organization_id)
            if service_id
            else None
        )
        not_sent: list[tuple[int, dict[str, Any]]] = []
        if service is None or not service.workflow_id:
            reason = (
                "The service was deleted"
                if service is None
                else f"Service '{service.name}' has no calling agent"
            )
            for item in items:
                not_sent.append((item.id, _not_sent_fields(reason, now)))
            await db.update_lead_items(organization_id, not_sent)
            continue

        workflow = await db.get_workflow(
            service.workflow_id, organization_id=organization_id
        )
        if workflow is None or getattr(workflow, "released_definition", None) is None:
            reason = (
                f"The agent for '{service.name}' is missing or has no published version"
            )
            await db.update_lead_items(
                organization_id, [(i.id, _not_sent_fields(reason, now)) for i in items]
            )
            continue

        required, used = workflow_variables(workflow)
        sendable: dict[str | None, list[Any]] = {}
        for item in items:
            ctx = lead_context(item, service.name, settings, used)
            missing = missing_required(ctx, required)
            if missing:
                not_sent.append(
                    (
                        item.id,
                        _not_sent_fields(
                            f"Missing value for {', '.join(missing)} "
                            f"(used in agent '{workflow.name}' prompt)",
                            now,
                        ),
                    )
                )
            else:
                sendable.setdefault(lead_zone(item, settings), []).append(item)
        if not_sent:
            await db.update_lead_items(organization_id, not_sent)

        for zone, zone_items in sorted(sendable.items(), key=lambda kv: kv[0] or ""):
            name = (
                f"{service.name}_{now.strftime(settings.campaign_name_date_format)}"
                f"_B{batch.id}"
            )
            if zone:
                name += f"_{zone.rsplit('/', 1)[-1]}"
            campaign = await db.create_campaign(
                name=name[:255],
                workflow_id=workflow.id,
                source_type=LEAD_BATCH_SOURCE_TYPE,
                source_id=campaign_source_id(batch.id, service.id, zone),
                user_id=user_id,
                organization_id=organization_id,
                retry_config=settings.retry_config.model_dump(),
                max_concurrency=max_concurrency,
                schedule_config=(
                    settings.calling_hours.schedule_config(zone) if zone else None
                ),
                telephony_configuration_id=telephony_configuration_id,
                rate_limit_per_second=rate,
            )
            await db.create_lead_batch_campaign(
                organization_id, batch.id, service.id, campaign.id
            )
            await campaign_runner_service.start_campaign(campaign.id)
            started.append(campaign.id)
            logger.info(
                f"Lead batch {batch.id}: started campaign {campaign.id} '{name}' "
                f"for {len(zone_items)} lead(s)"
            )
    return started


def _not_sent_fields(reason: str, now: datetime) -> dict[str, Any]:
    return {
        "stage": "not_sent",
        "status": "skipped_missing_data",
        "call_status": "not_sent",
        "status_detail": reason,
        "is_final": True,
        "finished_at": now,
    }


async def campaign_rows(db, campaign: Any) -> tuple[int, int | None, list]:
    """(batch_id, service_id, [(item_id, source_uuid, context)]) for a
    lead-batch campaign's source sync. Leads missing a required variable are
    marked not_sent here too (the agent may have been republished)."""
    from api.services.lead_pipeline.settings import LeadPipelineSettings

    batch_id, service_id, zone = parse_campaign_source_id(campaign.source_id)
    organization_id = campaign.organization_id
    batch = await db.get_lead_batch(batch_id, organization_id)
    service = await db.get_lead_service(service_id, organization_id)
    if batch is None or service is None:
        return batch_id, service_id, []
    settings = LeadPipelineSettings(**(batch.settings_snapshot or {}))
    workflow = await db.get_workflow(
        campaign.workflow_id, organization_id=organization_id
    )
    required, used = workflow_variables(workflow) if workflow else (set(), set())
    now = datetime.now(UTC)
    rows, not_sent = [], []
    items = await db.list_lead_items_for_batch(
        batch_id,
        organization_id,
        stages=["qualified_waiting"],
        assigned_service_id=service_id,
    )
    for item in items:
        # A time-zone campaign only takes the leads of its zone; the batch's
        # other zones have campaigns of their own.
        if zone is not None and lead_zone(item, settings) != zone:
            continue
        ctx = lead_context(item, service.name, settings, used)
        missing = missing_required(ctx, required)
        if missing:
            not_sent.append(
                (
                    item.id,
                    _not_sent_fields(f"Missing value for {', '.join(missing)}", now),
                )
            )
            continue
        rows.append((item.id, item.lead_ref, ctx))
    if not_sent:
        await db.update_lead_items(organization_id, not_sent)
    return batch_id, service_id, rows
