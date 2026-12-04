"""The only Lead Pipeline functions core Dograh calls.

Core files call these in one line. Keep them cheap for non-lead-pipeline
runs and keep their error behavior as documented on each function.
"""

from __future__ import annotations

from loguru import logger

from api.services.lead_pipeline.launcher import LEAD_BATCH_SOURCE_TYPE

__all__ = [
    "LEAD_BATCH_SOURCE_TYPE",
    "on_call_status_unconnected",
    "on_campaign_call_dispatched",
    "on_campaign_call_finished",
    "on_campaign_completed",
    "on_queued_run_failed",
    "on_stale_dispatch_recovered",
    "on_workflow_run_completed",
]


async def on_workflow_run_completed(workflow_run_id: int) -> None:
    """Workflow completion step. RAISES on failure, on purpose: the completion
    task records the step as failed and retries it (current behavior)."""
    from api.db import db_client
    from api.services.lead_pipeline.reconciler import on_campaign_run_finished

    await on_campaign_run_finished(db_client, workflow_run_id)


async def on_call_status_unconnected(workflow_run_id: int) -> None:
    """Telephony status callback for calls that never connected.
    Never raises: logs a warning (the 1-minute sweep catches up)."""
    try:
        from api.db import db_client
        from api.services.lead_pipeline.reconciler import on_campaign_run_finished

        await on_campaign_run_finished(db_client, workflow_run_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[run {workflow_run_id}] Lead pipeline sync failed (sweep will retry): {exc}"
        )


async def on_campaign_call_dispatched(campaign, workflow_run_id: int) -> None:
    """Never raises; logs a warning."""
    if getattr(campaign, "source_type", None) != LEAD_BATCH_SOURCE_TYPE:
        return
    try:
        from api.db import db_client
        from api.services.lead_pipeline.reconciler import on_campaign_run_dispatched

        await on_campaign_run_dispatched(db_client, workflow_run_id)
    except Exception as exc:  # noqa: BLE001 - best-effort reconciliation
        logger.warning(
            f"[run {workflow_run_id}] Lead pipeline dispatched hook failed (sweep will retry): {exc}"
        )


async def on_campaign_call_finished(campaign, workflow_run_id: int) -> None:
    """Never raises; logs a warning."""
    if getattr(campaign, "source_type", None) != LEAD_BATCH_SOURCE_TYPE:
        return
    try:
        from api.db import db_client
        from api.services.lead_pipeline.reconciler import on_campaign_run_finished

        await on_campaign_run_finished(db_client, workflow_run_id)
    except Exception as exc:  # noqa: BLE001 - best-effort reconciliation
        logger.warning(
            f"[run {workflow_run_id}] Lead pipeline finished hook failed (sweep will retry): {exc}"
        )


async def on_queued_run_failed(campaign, queued_run) -> None:
    """Never raises; logs a warning."""
    if getattr(campaign, "source_type", None) != LEAD_BATCH_SOURCE_TYPE:
        return
    try:
        from api.db import db_client
        from api.services.lead_pipeline.reconciler import (
            on_queued_run_failed as reconcile_queued_run_failed,
        )

        await reconcile_queued_run_failed(db_client, queued_run, campaign)
    except Exception as exc:  # noqa: BLE001 - best-effort reconciliation
        logger.warning(
            f"Lead pipeline queued-run-failed hook failed (sweep will retry): {exc}"
        )


async def on_stale_dispatch_recovered(workflow_run_id: int) -> None:
    """Called for every recovered stale dispatch, any campaign type.
    Never raises; logs a warning."""
    try:
        from api.db import db_client
        from api.services.lead_pipeline.reconciler import on_campaign_run_finished

        await on_campaign_run_finished(db_client, workflow_run_id)
    except Exception as exc:  # noqa: BLE001 - best-effort reconciliation
        logger.warning(
            f"[run {workflow_run_id}] Lead pipeline stale recovery hook failed (sweep will retry): {exc}"
        )


async def on_campaign_completed(campaign) -> None:
    """Never raises; logs a warning."""
    if getattr(campaign, "source_type", None) != LEAD_BATCH_SOURCE_TYPE:
        return
    try:
        from api.db import db_client
        from api.services.lead_pipeline.reconciler import (
            on_lead_batch_campaign_completed,
        )

        await on_lead_batch_campaign_completed(db_client, campaign)
    except Exception as exc:  # noqa: BLE001 - sweep catches up
        logger.warning(
            f"campaign_id: {getattr(campaign, 'id', None)} - Lead pipeline batch settle failed: {exc}"
        )
