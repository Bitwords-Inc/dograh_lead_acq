"""Unit tests for the Lead Pipeline core hooks module."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from api.db import db_client
from api.services.lead_pipeline import hooks, reconciler


def test_hooks_exports_expected_public_interface():
    assert set(hooks.__all__) == {
        "LEAD_BATCH_SOURCE_TYPE",
        "on_call_status_unconnected",
        "on_campaign_call_dispatched",
        "on_campaign_call_finished",
        "on_campaign_completed",
        "on_queued_run_failed",
        "on_stale_dispatch_recovered",
        "on_workflow_run_completed",
    }
    assert hooks.LEAD_BATCH_SOURCE_TYPE == "lead-batch"


async def test_on_workflow_run_completed_delegates_and_propagates_errors(monkeypatch):
    ok_mock = AsyncMock()
    monkeypatch.setattr(reconciler, "on_campaign_run_finished", ok_mock)
    await hooks.on_workflow_run_completed(41)
    ok_mock.assert_awaited_once_with(db_client, 41)

    err_mock = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(reconciler, "on_campaign_run_finished", err_mock)

    with pytest.raises(RuntimeError, match="db down"):
        await hooks.on_workflow_run_completed(42)
    err_mock.assert_awaited_once_with(db_client, 42)


@pytest.mark.parametrize(
    "hook_fn,run_id",
    [
        (hooks.on_call_status_unconnected, 99),
        (hooks.on_stale_dispatch_recovered, 77),
    ],
)
async def test_run_hooks_forward_args_swallow_errors_and_log_warning(
    monkeypatch, hook_fn, run_id
):
    mock = AsyncMock(side_effect=RuntimeError("boom"))
    warn = Mock()
    monkeypatch.setattr(reconciler, "on_campaign_run_finished", mock)
    monkeypatch.setattr(hooks.logger, "warning", warn)

    await hook_fn(run_id)
    mock.assert_awaited_once_with(db_client, run_id)
    warn.assert_called_once()


@pytest.mark.parametrize(
    "hook_fn,reconciler_attr",
    [
        (hooks.on_campaign_call_dispatched, "on_campaign_run_dispatched"),
        (hooks.on_campaign_call_finished, "on_campaign_run_finished"),
    ],
)
async def test_campaign_run_hooks_skip_non_lead_batch_and_swallow_errors(
    monkeypatch, hook_fn, reconciler_attr
):
    mock = AsyncMock(side_effect=RuntimeError("boom"))
    warn = Mock()
    monkeypatch.setattr(reconciler, reconciler_attr, mock)
    monkeypatch.setattr(hooks.logger, "warning", warn)

    # None, missing source_type, and non-lead-batch campaigns must be no-ops.
    await hook_fn(None, 10)
    await hook_fn(SimpleNamespace(id=1), 10)
    await hook_fn(SimpleNamespace(id=2, source_type="csv"), 10)
    assert mock.await_count == 0
    assert warn.call_count == 0

    # Lead-batch campaign forwards (db_client, workflow_run_id), catches and logs.
    campaign = SimpleNamespace(id=3, source_type=hooks.LEAD_BATCH_SOURCE_TYPE)
    await hook_fn(campaign, 10)
    mock.assert_awaited_once_with(db_client, 10)
    warn.assert_called_once()


async def test_on_queued_run_failed_skips_non_lead_batch_and_swaps_reconciler_args(
    monkeypatch,
):
    mock = AsyncMock(side_effect=RuntimeError("boom"))
    warn = Mock()
    monkeypatch.setattr(reconciler, "on_queued_run_failed", mock)
    monkeypatch.setattr(hooks.logger, "warning", warn)

    queued_run = SimpleNamespace(id=55, context_variables={"lead_pipeline_item_id": 9})
    await hooks.on_queued_run_failed(None, queued_run)
    await hooks.on_queued_run_failed(SimpleNamespace(id=1), queued_run)
    await hooks.on_queued_run_failed(
        SimpleNamespace(id=2, source_type="csv"), queued_run
    )
    assert mock.await_count == 0
    assert warn.call_count == 0

    campaign = SimpleNamespace(id=3, source_type=hooks.LEAD_BATCH_SOURCE_TYPE)
    await hooks.on_queued_run_failed(campaign, queued_run)
    mock.assert_awaited_once_with(db_client, queued_run, campaign)
    warn.assert_called_once()


async def test_on_campaign_completed_skips_non_lead_batch_and_swallows_errors(
    monkeypatch,
):
    mock = AsyncMock(side_effect=RuntimeError("boom"))
    warn = Mock()
    monkeypatch.setattr(reconciler, "on_lead_batch_campaign_completed", mock)
    monkeypatch.setattr(hooks.logger, "warning", warn)

    await hooks.on_campaign_completed(None)
    await hooks.on_campaign_completed(SimpleNamespace(id=1))
    await hooks.on_campaign_completed(SimpleNamespace(id=2, source_type="csv"))
    assert mock.await_count == 0
    assert warn.call_count == 0

    campaign = SimpleNamespace(id=3, source_type=hooks.LEAD_BATCH_SOURCE_TYPE)
    await hooks.on_campaign_completed(campaign)
    mock.assert_awaited_once_with(db_client, campaign)
    warn.assert_called_once()


async def test_best_effort_hooks_swallow_lazy_import_failures(monkeypatch):
    import sys

    warn = Mock()
    monkeypatch.setattr(hooks.logger, "warning", warn)
    monkeypatch.setitem(sys.modules, "api.services.lead_pipeline.reconciler", None)

    await hooks.on_call_status_unconnected(101)
    await hooks.on_stale_dispatch_recovered(102)
    await hooks.on_campaign_call_dispatched(
        SimpleNamespace(id=4, source_type=hooks.LEAD_BATCH_SOURCE_TYPE), 103
    )
    assert warn.call_count == 3
