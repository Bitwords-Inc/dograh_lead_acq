"""Background jobs for the Lead Pipeline."""

from typing import Any, Optional

from loguru import logger

from api.db import db_client
from api.services.lead_pipeline.processor import process_batch
from api.services.lead_pipeline.reconciler import sweep_calling_items
from api.services.lead_pipeline.runs import (
    continue_chain,
    enqueue_processing,
    pull_and_process,
)


async def process_lead_batch(
    _ctx, batch_id: int, organization_id: int
) -> Optional[str]:
    """Verify, score and dispatch one batch (resumable; see processor.py)."""
    status = await process_batch(db_client, batch_id, organization_id)
    if status == "completed":
        await continue_chain(db_client, batch_id, organization_id)
    return status


async def pull_lead_batch(
    _ctx, organization_id: int, user_id: Optional[int], plan: dict[str, Any]
) -> dict[str, Any]:
    """Pull one batch from the lead streamer and process it."""
    return await pull_and_process(db_client, organization_id, user_id, plan)


async def sweep_lead_pipeline(_ctx) -> None:
    """Safety net: resume batches whose job was lost, and settle calls whose
    completion hook was missed."""
    for batch_id, organization_id in await db_client.get_resumable_lead_batches():
        try:
            await enqueue_processing(batch_id, organization_id)
        except Exception as exc:  # noqa: BLE001 - independent batches
            logger.warning(f"Could not resume lead batch {batch_id}: {exc}")
    try:
        await sweep_calling_items(db_client)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Lead pipeline call sweep failed: {exc}")
