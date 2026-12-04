"""Capacity backpressure completes a batch without failing its campaign."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from api.services.campaign.campaign_call_dispatcher import (
    BatchResult,
    CampaignCallDispatcher,
)
from api.tasks.campaign_tasks import process_campaign_batch


@pytest.mark.asyncio
@pytest.mark.parametrize("processed", [0, 5])
async def test_batch_completion_schedules_more_work_without_pool_retry_counters(
    processed,
):
    with (
        patch("api.tasks.campaign_tasks.campaign_call_dispatcher") as dispatcher,
        patch("api.tasks.campaign_tasks.db_client") as db,
        patch(
            "api.tasks.campaign_tasks.get_campaign_event_publisher", AsyncMock()
        ) as get_pub,
    ):
        dispatcher.process_batch_result = AsyncMock(
            return_value=BatchResult(processed=processed)
        )
        await process_campaign_batch({}, 48)
        get_pub.return_value.publish_batch_completed.assert_awaited_once_with(
            campaign_id=48, processed_count=processed, batch_size=20
        )
        db.update_campaign.assert_not_called()


@pytest.mark.asyncio
async def test_batch_without_capacity_tells_the_orchestrator_to_wait():
    with (
        patch("api.tasks.campaign_tasks.campaign_call_dispatcher") as dispatcher,
        patch("api.tasks.campaign_tasks.db_client") as db,
        patch(
            "api.tasks.campaign_tasks.get_campaign_event_publisher", AsyncMock()
        ) as get_pub,
    ):
        dispatcher.process_batch_result = AsyncMock(
            return_value=BatchResult(processed=0, waiting_for_capacity=True)
        )
        await process_campaign_batch({}, 48)
        kwargs = get_pub.return_value.publish_batch_completed.await_args.kwargs
        assert kwargs["metadata"] == {"waiting_for_capacity": True}
        db.update_campaign.assert_not_called()


@pytest.mark.asyncio
async def test_cancelled_batch_still_reports_completion():
    """A job cancelled at its deadline must not leave the orchestrator waiting
    for its stuck-batch check before the next batch."""
    with (
        patch("api.tasks.campaign_tasks.campaign_call_dispatcher") as dispatcher,
        patch("api.tasks.campaign_tasks.db_client"),
        patch(
            "api.tasks.campaign_tasks.get_campaign_event_publisher", AsyncMock()
        ) as get_pub,
    ):
        dispatcher.process_batch_result = AsyncMock(
            side_effect=asyncio.CancelledError()
        )
        with pytest.raises(asyncio.CancelledError):
            await process_campaign_batch({}, 48)
        kwargs = get_pub.return_value.publish_batch_completed.await_args.kwargs
        assert kwargs["campaign_id"] == 48
        assert kwargs["metadata"] == {"interrupted": True}


@pytest.mark.asyncio
async def test_shared_setup_failure_is_logged():
    with (
        patch("api.tasks.campaign_tasks.campaign_call_dispatcher") as dispatcher,
        patch("api.tasks.campaign_tasks.db_client") as db,
        patch(
            "api.tasks.campaign_tasks.get_campaign_event_publisher", AsyncMock()
        ) as get_pub,
    ):
        dispatcher.process_batch_result = AsyncMock(
            side_effect=ValueError("setup incomplete")
        )
        db.update_campaign = AsyncMock()
        db.append_campaign_log = AsyncMock()
        with pytest.raises(ValueError):
            await process_campaign_batch({}, 48)
        get_pub.return_value.publish_batch_failed.assert_awaited_once()
        assert db.append_campaign_log.await_args.kwargs["event"] == "batch_failed"


@pytest.mark.asyncio
async def test_batch_failure_updates_db_even_if_publisher_raises():
    with (
        patch("api.tasks.campaign_tasks.campaign_call_dispatcher") as dispatcher,
        patch("api.tasks.campaign_tasks.db_client") as db,
        patch(
            "api.tasks.campaign_tasks.get_campaign_event_publisher",
            AsyncMock(side_effect=ConnectionError("redis down")),
        ),
    ):
        dispatcher.process_batch = AsyncMock(side_effect=RuntimeError("batch boom"))
        db.update_campaign = AsyncMock()
        db.append_campaign_log = AsyncMock()
        with pytest.raises(RuntimeError, match="batch boom"):
            await process_campaign_batch({}, 48)
        db.update_campaign.assert_awaited_once_with(campaign_id=48, state="failed")
        db.append_campaign_log.assert_awaited_once()
        assert db.append_campaign_log.await_args.kwargs["event"] == "batch_failed"
