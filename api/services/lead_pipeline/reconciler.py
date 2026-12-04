"""Keep each lead's call fields in step with Dograh's own call records.

The queued runs and workflow runs Dograh's campaign engine writes are the
source of truth. ``reconcile_item`` re-derives a lead's call result from them
and is safe to run any number of times. It is called from two hooks (a call
finished connected, a call ended before connecting) and from a periodic sweep
that catches anything the hooks missed. This replaces dograh_caller's
campaign polling.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from loguru import logger

from api.services.lead_pipeline.launcher import (
    LEAD_BATCH_SOURCE_TYPE,
    lead_zone,
    parse_campaign_source_id,
)
from api.services.lead_pipeline.outcome import (
    OutcomeRules,
    derive_call_fields,
    dispatch_outcome,
)
from api.services.lead_pipeline.settings import LeadPipelineSettings

TERMINAL_CAMPAIGN_STATES = ("completed", "failed")


def _rules_for(batch: Any) -> OutcomeRules:
    settings = LeadPipelineSettings(
        **((batch.settings_snapshot if batch else None) or {})
    )
    return OutcomeRules.from_settings(settings)


async def reconcile_item(db, item: Any, *, batch: Any = None) -> dict[str, Any] | None:
    """Re-derive one lead's call fields. Returns the fields written, if any."""
    if not item.campaign_id:
        return None
    if batch is None:
        batch = await db.get_lead_batch(item.batch_id, item.organization_id)
    campaign = await db.get_campaign(
        item.campaign_id, organization_id=item.organization_id
    )
    queued_runs, workflow_runs = await db.get_lead_item_call_runs(
        item.id, item.campaign_id
    )
    if not queued_runs:
        return None
    if campaign is not None and campaign.state in TERMINAL_CAMPAIGN_STATES:
        # A finished or failed campaign will never dial what is still queued,
        # nor finish an orphaned processing claim or unplaced initialized run.
        def _is_unplaced_crashed_run(run: Any) -> bool:
            return (
                campaign.state == "failed"
                and getattr(run, "state", None) == "initialized"
                and not getattr(run, "is_completed", False)
                and dispatch_outcome(run) in ("", "not_started")
            )

        crashed_qids = {
            getattr(r, "queued_run_id", None)
            for r in workflow_runs
            if _is_unplaced_crashed_run(r)
        }
        workflow_runs = [r for r in workflow_runs if not _is_unplaced_crashed_run(r)]
        run_qids = {getattr(r, "queued_run_id", None) for r in workflow_runs}
        queued_runs = [
            q
            for q in queued_runs
            if q.state != "queued"
            and not (
                campaign.state == "failed"
                and q.state == "processing"
                and (q.id not in run_qids or q.id in crashed_qids)
            )
        ]
    fields = derive_call_fields(queued_runs, workflow_runs, _rules_for(batch))
    if (
        item.stage == "interrupted"
        and fields.get("stage") == "calling"
        and not fields.get("call_attempts")
    ):
        # Stopped before it was dialed: keep it interrupted.
        return None
    await db.update_lead_items(item.organization_id, [(item.id, fields)])
    return fields


async def _resolve_item_for_run(db, workflow_run_id: int):
    run, organization_id = await db.get_workflow_run_with_context(workflow_run_id)
    if run is None or organization_id is None or not run.campaign_id:
        return None, None, None
    item_id = (run.initial_context or {}).get("lead_pipeline_item_id")
    if not item_id:
        return None, None, None
    campaign = await db.get_campaign(run.campaign_id, organization_id=organization_id)
    if campaign is None or campaign.source_type != LEAD_BATCH_SOURCE_TYPE:
        return None, None, None
    try:
        batch_id, _service_id, _zone = parse_campaign_source_id(campaign.source_id)
        item = await db.get_lead_item(int(item_id), organization_id)
    except (TypeError, ValueError):
        return None, None, None
    if item is None or item.batch_id != batch_id:
        logger.warning(
            f"Run {workflow_run_id} names lead item {item_id}, which is not in its batch"
        )
        return None, None, None
    if item.campaign_id != run.campaign_id:
        # A redial campaign called this lead again: follow it there.
        await db.update_lead_items(
            organization_id, [(item.id, {"campaign_id": run.campaign_id})]
        )
        item.campaign_id = run.campaign_id
    return item, organization_id, run.campaign_id


async def on_campaign_run_dispatched(db, workflow_run_id: int) -> None:
    """Hook: a campaign call was accepted by the telephony provider."""
    item, _organization_id, _campaign_id = await _resolve_item_for_run(
        db, workflow_run_id
    )
    if item is None:
        return
    await reconcile_item(db, item)


async def on_campaign_run_finished(db, workflow_run_id: int) -> None:
    """Hook: a campaign call ended (connected or not). Safe to call for any run."""
    item, organization_id, _campaign_id = await _resolve_item_for_run(
        db, workflow_run_id
    )
    if item is None:
        return
    await reconcile_item(db, item)
    await settle_batch(db, item.batch_id, organization_id)


async def on_queued_run_failed(db, queued_run: Any, campaign: Any) -> None:
    """Hook: a queued run failed before or without a workflow run completing."""
    if getattr(campaign, "source_type", None) != LEAD_BATCH_SOURCE_TYPE:
        return
    item_id = (getattr(queued_run, "context_variables", None) or {}).get(
        "lead_pipeline_item_id"
    )
    if not item_id:
        return
    try:
        batch_id, _service_id, _zone = parse_campaign_source_id(campaign.source_id)
        item = await db.get_lead_item(int(item_id), campaign.organization_id)
    except (TypeError, ValueError):
        return
    if item is None or item.batch_id != batch_id:
        return
    if item.campaign_id != campaign.id:
        await db.update_lead_items(
            campaign.organization_id, [(item.id, {"campaign_id": campaign.id})]
        )
        item.campaign_id = campaign.id
    await reconcile_item(db, item)
    await settle_batch(db, item.batch_id, campaign.organization_id)


async def on_lead_batch_campaign_completed(db, campaign: Any) -> None:
    """Hook: a lead-batch campaign became terminal; settle its batch if idle."""
    if getattr(campaign, "source_type", None) != LEAD_BATCH_SOURCE_TYPE:
        return
    try:
        batch_id, _service_id, _zone = parse_campaign_source_id(campaign.source_id)
    except (TypeError, ValueError):
        return
    await settle_batch(db, batch_id, campaign.organization_id)


async def _settle_stranded_waiting_items(
    db, batch_id: int, organization_id: int
) -> None:
    """If a dialing batch's campaign failed before syncing its qualified_waiting
    leads to queued_runs, mark those leads call_failed (blocks_redial=False) so
    the batch can settle and retry them."""
    waiting = await db.list_lead_items_for_batch(
        batch_id, organization_id, stages=["qualified_waiting"]
    )
    if not waiting:
        return
    links = await db.list_lead_batch_campaigns(batch_id, organization_id)
    if not links:
        return
    batch = await db.get_lead_batch(batch_id, organization_id)
    settings = LeadPipelineSettings(
        **((batch.settings_snapshot if batch else None) or {})
    )
    by_target: dict[tuple[int | None, str | None], list[Any]] = {}
    for link, campaign in links:
        try:
            _bid, sid, zone = parse_campaign_source_id(campaign.source_id)
        except (TypeError, ValueError):
            sid, zone = link.lead_service_id, None
        by_target.setdefault((sid, zone), []).append(campaign)

    now = datetime.now(UTC)
    updates: list[tuple[int, dict[str, Any]]] = []
    for item in waiting:
        zone = lead_zone(item, settings)
        campaigns = by_target.get((item.assigned_service_id, zone)) or by_target.get(
            (item.assigned_service_id, None), []
        )
        if not campaigns:
            continue
        if all(c.state in TERMINAL_CAMPAIGN_STATES for c in campaigns):
            failed_campaign = next(
                (c for c in campaigns if c.state == "failed"), campaigns[-1]
            )
            updates.append(
                (
                    item.id,
                    {
                        "stage": "call_finished",
                        "status": "call_failed",
                        "call_status": "call_failed",
                        "call_disposition": "failed",
                        "status_detail": "Campaign ended before dialing this lead",
                        "is_final": True,
                        "blocks_redial": False,
                        "campaign_id": failed_campaign.id,
                        "finished_at": now,
                    },
                )
            )
    if updates:
        await db.update_lead_items(organization_id, updates)


async def settle_batch(db, batch_id: int, organization_id: int) -> str | None:
    """Mark a dialing batch completed once every lead is final. Creates the
    follow-up retry batch when the batch asked for one. Returns the new status."""
    batch = await db.get_lead_batch(batch_id, organization_id)
    if batch is None or batch.status != "dialing":
        return None
    if await db.count_unfinished_lead_items(batch_id, organization_id):
        return None
    has_interrupted = await db.has_interrupted_lead_items(batch_id, organization_id)
    target_status = (
        "interrupted" if (batch.cancel_requested or has_interrupted) else "completed"
    )
    updated = await db.complete_dialing_lead_batch(
        batch_id, organization_id, status=target_status
    )
    if updated is None:
        return None
    if target_status == "interrupted":
        return "interrupted"
    from api.services.lead_pipeline.retries import create_retry_batch
    from api.services.lead_pipeline.runs import continue_chain

    await create_retry_batch(db, updated)
    await continue_chain(db, batch_id, organization_id)
    return "completed"


async def sweep_calling_items(db, *, limit: int = 500) -> int:
    """Re-check leads still marked 'calling' and settle dialing batches."""
    items = await db.list_calling_lead_items(limit=limit)
    batches: dict[int, Any] = {}
    done = 0
    for item in items:
        batch = batches.get(item.batch_id)
        if batch is None:
            batch = await db.get_lead_batch(item.batch_id, item.organization_id)
            batches[item.batch_id] = batch
        try:
            await reconcile_item(db, item, batch=batch)
            done += 1
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
            logger.warning(f"Could not reconcile lead item {item.id}: {exc}")
    for batch_id, organization_id in await db.get_dialing_lead_batches():
        try:
            await _settle_stranded_waiting_items(db, batch_id, organization_id)
            await settle_batch(db, batch_id, organization_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not settle lead batch {batch_id}: {exc}")
    return done
