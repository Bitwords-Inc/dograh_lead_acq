"""Starting, chaining and stopping Lead Pipeline runs.

Used by the API routes and the ARQ tasks. Streamer pulls run in a background
job; a request for N batches pulls one, processes it and pulls the next only
after the previous batch's calls are finished (dograh_caller's sequential
behaviour), so leads are never taken from the streamer faster than they are
called.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from loguru import logger

from api.services.lead_pipeline import streamer_client
from api.services.lead_pipeline.ingestion import create_batch
from api.services.lead_pipeline.settings import (
    LeadPipelineSettings,
    load_settings,
)


class LeadRunError(RuntimeError):
    """A run cannot start; the message says what to fix."""


async def preflight(
    db, organization_id: int, settings: LeadPipelineSettings, *, score_only: bool
) -> list[str]:
    """Everything that must be right BEFORE leads are taken from the streamer
    (it marks leads as sent the moment it returns them)."""
    problems: list[str] = []
    services = await db.list_lead_services(organization_id, enabled_only=True)
    if not services:
        problems.append(
            "No enabled lead services. Add one under Lead Pipeline > Services."
        )
    elif not score_only and not any(s.workflow_id for s in services):
        problems.append("No enabled lead service has a calling agent.")
    from api.services.lead_pipeline.settings import resolve_gemini_auth

    if not await resolve_gemini_auth(db, organization_id, settings):
        problems.append(
            "No Gemini API key or Google Vertex connection: choose a Google/Vertex provider connection "
            "in Lead Pipeline settings, enter a key there, or set GEMINI_API_KEY on the server."
        )
    if not score_only:
        from api.services.telephony.outbound_readiness import (
            OutboundReadinessError,
            resolve_outbound_configuration_id,
        )

        try:
            await resolve_outbound_configuration_id(
                settings.telephony_configuration_id, organization_id, db=db
            )
        except OutboundReadinessError as exc:
            problems.append(f"Calls cannot be placed: {exc}")
    return problems


async def enqueue_processing(batch_id: int, organization_id: int) -> None:
    from api.tasks.arq import enqueue_job
    from api.tasks.function_names import FunctionNames

    await enqueue_job(
        FunctionNames.PROCESS_LEAD_BATCH,
        batch_id,
        organization_id,
        _job_id=f"lead-batch-{batch_id}-{int(datetime.now(UTC).timestamp())}",
    )


async def start_streamer_run(
    db,
    organization_id: int,
    user_id: int | None,
    *,
    batches: int,
    batch_size: int,
    score_only: bool,
    retry_failed_calls: bool,
) -> None:
    settings = await load_settings(db, organization_id)
    problems = await preflight(db, organization_id, settings, score_only=score_only)
    if not settings.lead_source_token:
        problems.append("No lead streamer token in Lead Pipeline settings.")
    if problems:
        raise LeadRunError(" ".join(problems))
    active = await db.list_active_lead_batches(organization_id)
    if any(b.source_type == "lead_streamer" for b in active):
        raise LeadRunError(
            "A streamer batch is still running. Stop it, or wait until its calls finish."
        )
    from api.services.lead_pipeline.dashboard import set_runner_state
    from api.tasks.arq import enqueue_job
    from api.tasks.function_names import FunctionNames

    await set_runner_state(
        db,
        organization_id,
        state="running",
        started_at=datetime.now(UTC).isoformat(),
        finished_at=None,
        total_batches=max(1, batches),
        current_batch=0,
        batches_completed=0,
        leads_fetched=0,
        leads_processed=0,
        batch_size=batch_size,
        retry_failed_calls=retry_failed_calls,
        score_only=score_only,
        batch_id=None,
        message="Pulling leads from the lead streamer",
        error=None,
    )
    await enqueue_job(
        FunctionNames.PULL_LEAD_BATCH,
        organization_id,
        user_id,
        {
            "remaining": max(1, batches),
            "batch_size": batch_size,
            "score_only": score_only,
            "retry_failed_calls": retry_failed_calls,
        },
    )


async def pull_and_process(
    db, organization_id: int, user_id: int | None, plan: dict[str, Any]
) -> dict[str, Any]:
    """Pull ONE batch from the streamer and process it. Background job."""
    settings = await load_settings(db, organization_id)
    problems = await preflight(
        db, organization_id, settings, score_only=bool(plan.get("score_only"))
    )
    from api.services.lead_pipeline.dashboard import set_runner_state

    if problems:
        logger.warning(f"Lead pull for org {organization_id} not started: {problems}")
        await set_runner_state(
            db,
            organization_id,
            state="error",
            error=" ".join(problems),
            message="The run could not start",
            finished_at=datetime.now(UTC).isoformat(),
        )
        return {"kind": "fatal", "message": " ".join(problems)}
    result = await streamer_client.ping(
        settings.lead_source_url,
        settings.lead_source_token,
        settings.lead_source_timeout_seconds,
        limit=int(plan.get("batch_size") or settings.lead_batch_size),
    )
    if result.kind != streamer_client.BATCH:
        logger.info(f"Lead pull for org {organization_id}: {result.message}")
        await set_runner_state(
            db,
            organization_id,
            state="completed" if result.kind == streamer_client.EMPTY else "error",
            message=result.message,
            error=None if result.kind == streamer_client.EMPTY else result.message,
            finished_at=datetime.now(UTC).isoformat(),
        )
        return {"kind": result.kind, "message": result.message}
    remaining = max(0, int(plan.get("remaining") or 1) - 1)
    batch = await create_batch(
        db,
        organization_id,
        result.leads,
        source_type="lead_streamer",
        settings_snapshot=settings.snapshot(),
        created_by=user_id,
        label=f"Streamer pull ({len(result.leads)} leads)",
        score_only=bool(plan.get("score_only")),
        retry_failed_calls=bool(plan.get("retry_failed_calls")),
        source_meta={
            "streamer": result.meta,
            "remaining_pulls": remaining,
            "pull_plan": {**plan, "remaining": remaining},
            "pulled_by": user_id,
        },
    )
    from api.services.lead_pipeline.processor import process_batch

    runner = (
        await db.get_configuration_value(
            organization_id, "LEAD_PIPELINE_RUNNER", default=None
        )
        or {}
    )
    await set_runner_state(
        db,
        organization_id,
        state="running",
        batch_id=batch.id,
        current_batch=int(runner.get("current_batch") or 0) + 1,
        leads_fetched=int(runner.get("leads_fetched") or 0) + len(result.leads),
        message=f"Batch #{batch.id}: {len(result.leads)} leads received",
    )
    status = await process_batch(db, batch.id, organization_id)
    if status == "completed":
        await continue_chain(db, batch.id, organization_id)
    return {"kind": "batch", "batch_id": batch.id, "status": status}


async def continue_chain(db, batch_id: int, organization_id: int) -> None:
    """After a streamer batch finishes, pull the next one if more were asked for."""
    batch = await db.get_lead_batch(batch_id, organization_id)
    if batch is None or batch.cancel_requested:
        return
    meta = batch.source_meta or {}
    remaining = int(meta.get("remaining_pulls") or 0)
    if batch.source_type != "lead_streamer" or meta.get("chain_continued"):
        return
    from api.services.lead_pipeline.dashboard import set_runner_state

    runner = (
        await db.get_configuration_value(
            organization_id, "LEAD_PIPELINE_RUNNER", default=None
        )
        or {}
    )
    done = int(runner.get("batches_completed") or 0) + 1
    processed = int(runner.get("leads_processed") or 0) + int(batch.total_leads or 0)
    if remaining <= 0:
        await set_runner_state(
            db,
            organization_id,
            state="completed",
            batches_completed=done,
            leads_processed=processed,
            message=f"Finished: batch #{batch.id} is complete",
            finished_at=datetime.now(UTC).isoformat(),
        )
        return
    await set_runner_state(
        db,
        organization_id,
        batches_completed=done,
        leads_processed=processed,
        message=f"Batch #{batch.id} is complete; pulling the next batch",
    )
    await db.update_lead_batch(
        batch_id, organization_id, source_meta={**meta, "chain_continued": True}
    )
    from api.tasks.arq import enqueue_job
    from api.tasks.function_names import FunctionNames

    await enqueue_job(
        FunctionNames.PULL_LEAD_BATCH,
        organization_id,
        meta.get("pulled_by"),
        meta.get("pull_plan") or {"remaining": remaining},
    )


async def start_upload_run(
    db,
    organization_id: int,
    user_id: int | None,
    filename: str,
    data: bytes,
    *,
    score_only: bool,
    retry_failed_calls: bool,
    label: str | None = None,
) -> Any:
    from api.services.lead_pipeline.ingestion import parse_upload

    source_type, leads = parse_upload(filename, data)
    return await start_leads_run(
        db,
        organization_id,
        user_id,
        leads,
        source_type=source_type,
        label=label or filename,
        score_only=score_only,
        retry_failed_calls=retry_failed_calls,
        source_meta={"filename": filename},
    )


async def start_leads_run(
    db,
    organization_id: int,
    user_id: int | None,
    leads: list[dict[str, Any]],
    *,
    source_type: str,
    label: str | None,
    score_only: bool,
    retry_failed_calls: bool,
    source_meta: dict[str, Any] | None = None,
) -> Any:
    settings = await load_settings(db, organization_id)
    problems = await preflight(db, organization_id, settings, score_only=score_only)
    if problems:
        raise LeadRunError(" ".join(problems))
    batch = await create_batch(
        db,
        organization_id,
        leads,
        source_type=source_type,
        settings_snapshot=settings.snapshot(),
        created_by=user_id,
        label=label,
        score_only=score_only,
        retry_failed_calls=retry_failed_calls,
        source_meta=source_meta,
    )
    await enqueue_processing(batch.id, organization_id)
    return batch


async def start_waiting_batch(db, batch: Any, *, score_only: bool | None = None) -> Any:
    """Start a saved (waiting/interrupted/failed) batch: unfinished leads only."""
    if batch.status not in ("waiting", "interrupted", "failed"):
        raise LeadRunError(
            f"Batch #{batch.id} is {batch.status}; it cannot be started."
        )
    effective_score_only = (
        bool(batch.score_only) if score_only is None else bool(score_only)
    )
    if batch.settings_snapshot:
        settings = LeadPipelineSettings(**batch.settings_snapshot)
        snapshot = batch.settings_snapshot
    else:
        # Imported / saved batches run with the organization's current settings.
        settings = await load_settings(db, batch.organization_id)
        snapshot = settings.snapshot()
    problems = await preflight(
        db, batch.organization_id, settings, score_only=effective_score_only
    )
    if problems:
        raise LeadRunError(" ".join(problems))
    items = await db.list_lead_items_for_batch(batch.id, batch.organization_id)
    # Interrupted leads that never reached a campaign go back to the stage
    # they stopped in; everything already decided keeps its result.
    resets = []
    for item in items:
        if item.stage != "interrupted":
            continue
        if (
            item.call_attempts
            or item.legacy_call
            or item.blocks_redial
            or item.campaign_id
        ):
            # It was dialed (or is still tied to a campaign that may dial it):
            # never queue it again.
            continue
        if item.decision_result == "qualified":
            stage = "qualified_waiting"
        elif item.verification_result == "passed" and not item.decision_result:
            stage = "awaiting_decision"
        elif not item.verification_result:
            stage = "incoming"
        else:
            continue
        resets.append(
            (
                item.id,
                {
                    "stage": stage,
                    "is_final": False,
                    "status": "resumed",
                    "finished_at": None,
                },
            )
        )
    await db.update_lead_items(batch.organization_id, resets)
    has_waiting = any(i.stage == "qualified_waiting" for i in items) or any(
        f["stage"] == "qualified_waiting" for _, f in resets
    )
    has_earlier = any(
        i.stage in ("incoming", "awaiting_decision") for i in items
    ) or any(f["stage"] in ("incoming", "awaiting_decision") for _, f in resets)
    status = (
        "ingested" if has_earlier else ("dispatching" if has_waiting else "completed")
    )
    updated = await db.update_lead_batch(
        batch.id,
        batch.organization_id,
        status=status,
        score_only=effective_score_only,
        cancel_requested=False,
        last_error=None,
        finished_at=None if status != "completed" else datetime.now(UTC),
        settings_snapshot=snapshot,
        source_meta={**(batch.source_meta or {}), "processing_attempts": 0},
    )
    if status != "completed":
        await enqueue_processing(batch.id, batch.organization_id)
    return updated


async def stop_batch(db, batch: Any) -> Any:
    """Stop a batch: no new leads are scored or dialed. Calls already on the
    line finish and are recorded."""
    from api.services.campaign.runner import campaign_runner_service

    organization_id = batch.organization_id
    meta = {**(batch.source_meta or {}), "remaining_pulls": 0}
    await db.update_lead_batch(
        batch.id, organization_id, cancel_requested=True, source_meta=meta
    )
    for _link, campaign in await db.list_lead_batch_campaigns(
        batch.id, organization_id
    ):
        if campaign.state in ("running", "syncing"):
            try:
                await campaign_runner_service.pause_campaign(campaign.id)
            except ValueError as exc:
                logger.info(f"Campaign {campaign.id} not paused: {exc}")
    from api.services.lead_pipeline.reconciler import reconcile_item

    # Leads queued but never dialed are interrupted; dialed ones settle normally.
    for item in await db.list_calling_lead_items(
        batch_id=batch.id, organization_id=organization_id
    ):
        fields = await reconcile_item(db, item)
        if (
            fields
            and fields.get("stage") == "calling"
            and not fields.get("call_attempts")
            and item.campaign_id
            # Withdraw its queue row; if the dialer already claimed it, the call
            # is being placed and the lead settles like any other call.
            and await db.cancel_queued_lead_runs(
                organization_id, item.id, item.campaign_id
            )
        ):
            await db.update_lead_items(
                organization_id,
                [
                    (
                        item.id,
                        {
                            "stage": "interrupted",
                            "status": "interrupted",
                            "status_detail": "Stopped before the call was placed",
                            "is_final": True,
                            "finished_at": datetime.now(UTC),
                            # Not tied to the paused campaign any more: it can be
                            # resumed into a new one.
                            "campaign_id": None,
                            "queued_run_id": None,
                            "workflow_run_id": None,
                        },
                    )
                ],
            )
    leased = batch.lease_until is not None and batch.lease_until > datetime.now(UTC)
    if not leased:
        # Nothing is processing it right now: finish the stop here.
        await db.interrupt_unfinished_lead_items(
            batch.id, organization_id, "Stopped by a user"
        )
        if batch.status not in ("completed", "failed"):
            unfinished = await db.count_unfinished_lead_items(batch.id, organization_id)
            await db.update_lead_batch(
                batch.id,
                organization_id,
                status="dialing" if unfinished else "interrupted",
                finished_at=None if unfinished else datetime.now(UTC),
            )
    return await db.get_lead_batch(batch.id, organization_id)


async def rerun_decision_errors(db, batch: Any) -> int:
    """Send a batch's decision_error leads back to scoring."""
    items = await db.list_lead_items_for_batch(
        batch.id, batch.organization_id, stages=["decision_error"]
    )
    if not items:
        return 0
    await db.update_lead_items(
        batch.organization_id,
        [
            (
                i.id,
                {
                    "stage": "awaiting_decision",
                    "decision_result": None,
                    "is_final": False,
                    "status": "resumed",
                    "status_detail": None,
                    "finished_at": None,
                },
            )
            for i in items
        ],
    )
    await db.update_lead_batch(
        batch.id,
        batch.organization_id,
        status="scoring",
        cancel_requested=False,
        finished_at=None,
        source_meta={**(batch.source_meta or {}), "processing_attempts": 0},
    )
    await enqueue_processing(batch.id, batch.organization_id)
    return len(items)
