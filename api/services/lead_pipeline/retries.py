"""Follow-up batches for leads worth another try.

Ported from dograh_caller's retry files: leads whose Gemini scoring failed,
leads that could never be dialed, and (when the batch asked for it) leads whose
call reached nobody go into a new batch. The new batch waits (status
``waiting``) until someone starts it, like the caller's retry batches that
were picked up by the next Start.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from api.services.lead_pipeline.ingestion import create_batch
from api.services.lead_pipeline.settings import LeadPipelineSettings


def needs_retry(item: Any, retry_failed_calls: bool, max_attempts: int) -> bool:
    if (item.times_processed or 1) > max_attempts:
        return False
    if item.stage == "decision_error":
        return True
    if item.stage != "call_finished" or item.call_status != "call_failed":
        return False
    if item.blocks_redial:
        return False
    if not item.call_attempts:
        return True  # could not be dialed at all: always worth another try
    return retry_failed_calls


async def create_retry_batch(db, batch: Any) -> Any | None:
    if batch.is_legacy or batch.score_only:
        return None
    settings = LeadPipelineSettings(**(batch.settings_snapshot or {}))
    items = await db.list_lead_items_for_batch(batch.id, batch.organization_id)
    retry = [
        i
        for i in items
        if needs_retry(i, batch.retry_failed_calls, settings.retry_max_attempts)
    ]
    if not retry:
        return None
    new_batch = await create_batch(
        db,
        batch.organization_id,
        [i.raw_payload or {} for i in retry],
        source_type="call_retry",
        settings_snapshot=batch.settings_snapshot or {},
        created_by=batch.created_by,
        label=f"Retry of batch #{batch.id}",
        retry_failed_calls=batch.retry_failed_calls,
        parent_batch_id=batch.id,
        item_overrides=[
            {"previous_item_id": i.id, "times_processed": (i.times_processed or 1) + 1}
            for i in retry
        ],
        status="waiting",
    )
    logger.info(
        f"Lead batch {batch.id}: {len(retry)} lead(s) saved for retry in batch {new_batch.id}"
    )
    return new_batch
