"""Real-database checks for the Lead Pipeline: batch storage, the lead-batch
campaign source, call reconciliation (hook + retries), redial blocking,
tenant isolation and batch settlement. No call is ever placed: workflow runs
are written directly, as the dispatcher would."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.db import db_client
from api.db.lead_pipeline.models import (
    LeadBatchModel,
    LeadPipelineItemModel,
    LeadServiceModel,
)
from api.db.models import (
    CampaignModel,
    OrganizationModel,
    QueuedRunModel,
    UserModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.services.lead_pipeline.campaign_source import LeadBatchSyncService
from api.services.lead_pipeline.ingestion import create_batch
from api.services.lead_pipeline.reconciler import (
    on_campaign_run_finished,
    reconcile_item,
)
from api.services.lead_pipeline.settings import LeadPipelineSettings


@pytest.fixture(scope="module")
async def sessions(setup_test_database):
    engine = create_async_engine(setup_test_database)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    old_engine, old_session = db_client.engine, db_client.async_session
    db_client.engine, db_client.async_session = engine, factory
    yield factory
    db_client.engine, db_client.async_session = old_engine, old_session
    await engine.dispose()


@pytest.fixture
async def org_data(sessions):
    async with sessions() as session:
        orgs, users = [], []
        for _ in range(2):
            org = OrganizationModel(provider_id=f"lead-test-{uuid.uuid4().hex}")
            session.add(org)
            await session.flush()
            user = UserModel(
                provider_id=f"lead-test-{uuid.uuid4().hex}",
                selected_organization_id=org.id,
            )
            session.add(user)
            await session.flush()
            orgs.append(org)
            users.append(user)
        workflow = WorkflowModel(
            name="lead-agent", user_id=users[0].id, organization_id=orgs[0].id
        )
        session.add(workflow)
        await session.flush()
        service = LeadServiceModel(
            organization_id=orgs[0].id,
            service_key="draftliner",
            name="Draftliner",
            description="d",
            workflow_id=workflow.id,
        )
        session.add(service)
        await session.commit()
    yield SimpleNamespace(
        org=orgs[0], other=orgs[1], user=users[0], workflow=workflow, service=service
    )
    async with sessions() as session:
        org_ids = [o.id for o in orgs]
        campaign_ids = select(CampaignModel.id).where(
            CampaignModel.organization_id.in_(org_ids)
        )
        await session.execute(
            delete(LeadPipelineItemModel).where(
                LeadPipelineItemModel.organization_id.in_(org_ids)
            )
        )
        await session.execute(
            delete(WorkflowRunModel).where(
                WorkflowRunModel.campaign_id.in_(campaign_ids)
            )
        )
        await session.execute(
            delete(QueuedRunModel).where(QueuedRunModel.campaign_id.in_(campaign_ids))
        )
        await session.execute(
            delete(LeadBatchModel).where(LeadBatchModel.organization_id.in_(org_ids))
        )
        await session.execute(
            delete(CampaignModel).where(CampaignModel.organization_id.in_(org_ids))
        )
        await session.execute(
            delete(LeadServiceModel).where(
                LeadServiceModel.organization_id.in_(org_ids)
            )
        )
        await session.execute(
            delete(WorkflowModel).where(WorkflowModel.organization_id.in_(org_ids))
        )
        await session.execute(
            delete(UserModel).where(UserModel.id.in_([u.id for u in users]))
        )
        await session.execute(
            delete(OrganizationModel).where(OrganizationModel.id.in_(org_ids))
        )
        await session.commit()


LEADS = [
    {
        "lead_id": "x1",
        "company": "Fictional Answered",
        "phone": "512-555-0101",
        "city": "Austin",
    },
    {
        "lead_id": "x2",
        "company": "Fictional Busy",
        "phone": "512-555-0102",
        "city": "Austin",
    },
    {
        "lead_id": "x3",
        "company": "Fictional NoAnswer",
        "phone": "512-555-0103",
        "city": "Austin",
    },
]


async def _qualified_batch(s, *, retry_failed_calls=False):
    batch = await create_batch(
        db_client,
        s.org.id,
        LEADS,
        source_type="api",
        settings_snapshot=LeadPipelineSettings().snapshot(),
        created_by=s.user.id,
        retry_failed_calls=retry_failed_calls,
    )
    items = await db_client.list_lead_items_for_batch(batch.id, s.org.id)
    await db_client.update_lead_items(
        s.org.id,
        [
            (
                i.id,
                {
                    "stage": "qualified_waiting",
                    "decision_result": "qualified",
                    "assigned_service_id": s.service.id,
                    "assigned_service_name": "Draftliner",
                    "phone_e164": f"+1512555010{n + 1}",
                    "phone_timezone": "America/Chicago",
                    "verification_result": "passed",
                },
            )
            for n, i in enumerate(items)
        ],
    )
    campaign = await db_client.create_campaign(
        name="Draftliner_test",
        workflow_id=s.workflow.id,
        source_type="lead-batch",
        source_id=f"{batch.id}:{s.service.id}",
        user_id=s.user.id,
        organization_id=s.org.id,
    )
    await db_client.create_lead_batch_campaign(
        s.org.id, batch.id, s.service.id, campaign.id
    )
    await db_client.update_lead_batch(batch.id, s.org.id, status="dialing")
    return batch, campaign


async def _run(sessions, campaign, queued, *, disposition, done=True):
    async with sessions() as session:
        run = WorkflowRunModel(
            name="lead-test",
            workflow_id=campaign.workflow_id,
            mode="twilio",
            campaign_id=campaign.id,
            queued_run_id=queued.id,
            initial_context=dict(queued.context_variables),
            gathered_context={"call_disposition": disposition} if disposition else {},
            logs={"campaign_dispatch": {"outcome": "accepted"}},
            is_completed=done,
            state="completed" if done else "running",
            usage_info={"call_duration_seconds": 42},
        )
        session.add(run)
        await session.commit()
        return run


async def _queued(sessions, campaign_id):
    async with sessions() as session:
        rows = await session.execute(
            select(QueuedRunModel)
            .where(QueuedRunModel.campaign_id == campaign_id)
            .order_by(QueuedRunModel.id)
        )
        return list(rows.scalars().all())


async def test_previous_item_is_linked_by_source_key(org_data):
    s = org_data
    first = await create_batch(
        db_client, s.org.id, LEADS[:1], source_type="api", settings_snapshot={}
    )
    second = await create_batch(
        db_client, s.org.id, LEADS[:1], source_type="api", settings_snapshot={}
    )
    a = (await db_client.list_lead_items_for_batch(first.id, s.org.id))[0]
    b = (await db_client.list_lead_items_for_batch(second.id, s.org.id))[0]
    assert a.source_key == b.source_key == "lead:x1"
    assert b.previous_item_id == a.id and b.times_processed == 2


async def test_sync_queues_each_lead_once_with_its_context(sessions, org_data):
    s = org_data
    batch, campaign = await _qualified_batch(s)
    created = await LeadBatchSyncService().sync_source_data(campaign.id)
    assert created == 3
    assert (
        await LeadBatchSyncService().sync_source_data(campaign.id) == 0
    )  # re-run: nothing new
    queued = await _queued(sessions, campaign.id)
    assert len(queued) == 3
    ctx = queued[0].context_variables
    assert ctx["phone_number"].startswith("+1512555010")
    assert ctx["interested_service"] == "Draftliner" and ctx["lead_pipeline_item_id"]
    items = await db_client.list_lead_items_for_batch(batch.id, s.org.id)
    assert {i.stage for i in items} == {"calling"}
    assert all(i.campaign_id == campaign.id and i.queued_run_id for i in items)
    refreshed = await db_client.get_campaign(campaign.id, s.org.id)
    assert refreshed.total_rows == 3


async def test_calls_are_reconciled_retries_counted_and_batch_settles(
    sessions, org_data
):
    s = org_data
    batch, campaign = await _qualified_batch(s, retry_failed_calls=True)
    await LeadBatchSyncService().sync_source_data(campaign.id)
    q_answered, q_busy, q_noanswer = await _queued(sessions, campaign.id)
    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.campaign_id == campaign.id)
            .values(state="processed")
        )
        # Dograh's retry for the busy lead: same context, retry_count 1
        retry = QueuedRunModel(
            campaign_id=campaign.id,
            source_uuid=f"{q_busy.source_uuid}_retry_1",
            context_variables={**q_busy.context_variables, "is_retry": True},
            state="queued",
            retry_count=1,
            parent_queued_run_id=q_busy.id,
        )
        session.add(retry)
        await session.commit()

    r1 = await _run(sessions, campaign, q_answered, disposition="user_qualified")
    await on_campaign_run_finished(db_client, r1.id)
    r2 = await _run(sessions, campaign, q_busy, disposition="busy")
    await on_campaign_run_finished(db_client, r2.id)
    r3 = await _run(sessions, campaign, q_noanswer, disposition="no-answer")
    await on_campaign_run_finished(db_client, r3.id)

    items = {
        i.business: i
        for i in await db_client.list_lead_items_for_batch(batch.id, s.org.id)
    }
    answered = items["Fictional Answered"]
    assert answered.stage == "call_finished" and answered.call_status == "called"
    assert (
        answered.blocks_redial
        and answered.workflow_run_id == r1.id
        and answered.call_duration_s == 42
    )
    assert items["Fictional Busy"].stage == "calling"  # its retry is still queued
    assert items["Fictional NoAnswer"].call_status == "call_failed"
    assert not items["Fictional NoAnswer"].blocks_redial
    assert (await db_client.get_lead_batch(batch.id, s.org.id)).status == "dialing"

    # The retry is dialed and answered
    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.id == retry.id)
            .values(state="processed")
        )
        await session.commit()
    r4 = await _run(sessions, campaign, retry, disposition="user_qualified")
    await on_campaign_run_finished(db_client, r4.id)

    busy = await db_client.get_lead_item(items["Fictional Busy"].id, s.org.id)
    assert (
        busy.call_status == "called"
        and busy.call_attempts == 2
        and busy.workflow_run_id == r4.id
    )
    done = await db_client.get_lead_batch(batch.id, s.org.id)
    assert done.status == "completed"

    # No-answer lead saved for retry in a waiting follow-up batch
    batches, _ = await db_client.list_lead_batches(s.org.id)
    follow = next(b for b in batches if b.parent_batch_id == batch.id)
    assert follow.status == "waiting" and follow.total_leads == 1

    # Answered numbers are blocked for every later batch in this org only
    blocked = await db_client.get_blocked_numbers(
        s.org.id, ["+15125550101", "+15125550102", "+15125550103"]
    )
    assert blocked == {"+15125550101", "+15125550102"}
    assert await db_client.get_blocked_numbers(s.other.id, ["+15125550101"]) == set()


async def test_tenant_isolation(org_data):
    s = org_data
    batch = await create_batch(
        db_client, s.org.id, LEADS[:1], source_type="api", settings_snapshot={}
    )
    item = (await db_client.list_lead_items_for_batch(batch.id, s.org.id))[0]
    assert await db_client.get_lead_item(item.id, s.other.id) is None
    assert await db_client.get_lead_batch(batch.id, s.other.id) is None
    leads, total = await db_client.search_lead_items(s.other.id)
    assert total == 0 and leads == []
    counts = await db_client.get_lead_pipeline_counts(s.org.id, batch_id=batch.id)
    assert counts["total"] == 1 and counts["incoming"] == 1


async def test_only_one_batch_per_org_is_processed_at_a_time(org_data):
    s = org_data
    a = await create_batch(
        db_client, s.org.id, LEADS[:1], source_type="api", settings_snapshot={}
    )
    b = await create_batch(
        db_client, s.org.id, LEADS[1:2], source_type="api", settings_snapshot={}
    )
    assert await db_client.claim_lead_batch(a.id, s.org.id, "tok-a", 300) is not None
    assert await db_client.claim_lead_batch(b.id, s.org.id, "tok-b", 300) is None
    await db_client.release_lead_batch_lease(a.id, "tok-a", status="completed")
    assert await db_client.claim_lead_batch(b.id, s.org.id, "tok-b", 300) is not None


async def test_unrelated_campaign_runs_are_ignored(sessions, org_data):
    s = org_data
    campaign = await db_client.create_campaign(
        name="csv",
        workflow_id=s.workflow.id,
        source_type="csv",
        source_id="file.csv",
        user_id=s.user.id,
        organization_id=s.org.id,
    )
    async with sessions() as session:
        q = QueuedRunModel(
            campaign_id=campaign.id,
            source_uuid="c1",
            context_variables={"lead_pipeline_item_id": "1"},
            state="processed",
        )
        session.add(q)
        await session.commit()
    run = await _run(sessions, campaign, q, disposition="user_qualified")
    await on_campaign_run_finished(
        db_client, run.id
    )  # must not raise or touch any lead


async def test_reconcile_without_campaign_is_a_no_op(org_data):
    s = org_data
    batch = await create_batch(
        db_client, s.org.id, LEADS[:1], source_type="api", settings_snapshot={}
    )
    item = (await db_client.list_lead_items_for_batch(batch.id, s.org.id))[0]
    assert await reconcile_item(db_client, item) is None
    assert item.received_at <= datetime.now(UTC)


async def test_dispatch_and_interrupted_dispatch_hooks_settle_lead_immediately(
    sessions, org_data
):
    from api.services.campaign.campaign_call_dispatcher import CampaignCallDispatcher
    from api.services.lead_pipeline.reconciler import (
        on_campaign_run_dispatched,
        on_lead_batch_campaign_completed,
    )

    s = org_data
    batch, campaign = await _qualified_batch(s)
    await LeadBatchSyncService().sync_source_data(campaign.id)
    q1, q2, q3 = await _queued(sessions, campaign.id)

    # 1. Hook 1: confirmed dispatch updates workflow_run_id & call_attempts immediately
    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.id.in_([q1.id, q2.id, q3.id]))
            .values(state="processing")
        )
        await session.commit()
    active_run = await _run(sessions, campaign, q1, disposition=None, done=False)
    await db_client.mark_campaign_run_dispatched(
        q1.id, active_run.id, campaign.id, s.org.id
    )
    await on_campaign_run_dispatched(db_client, active_run.id)

    item1 = await db_client.get_lead_item(
        int(q1.context_variables["lead_pipeline_item_id"]), s.org.id
    )
    assert item1.stage == "calling" and item1.status == "dialing"
    assert item1.workflow_run_id == active_run.id and item1.call_attempts == 1

    # 2. Hook 3C: attempted provider rejection in _finish_interrupted_dispatch settles immediately
    from unittest.mock import AsyncMock, patch

    from api.services.call_concurrency import CallConcurrencySlot

    rejected_run = await _run(sessions, campaign, q2, disposition=None, done=False)
    dispatcher = CampaignCallDispatcher()
    slot = CallConcurrencySlot(
        organization_id=s.org.id,
        slot_id="s1",
        max_concurrent=5,
        source=f"campaign:{campaign.id}",
        scope_key=f"org:{s.org.id}",
    )
    with (
        patch(
            "api.services.campaign.campaign_call_dispatcher.call_concurrency.release_workflow_run_slot",
            AsyncMock(return_value=True),
        ),
        patch(
            "api.services.campaign.campaign_call_dispatcher.call_concurrency.release_slot",
            AsyncMock(return_value=True),
        ),
    ):
        await dispatcher._finish_interrupted_dispatch(
            q2,
            campaign,
            rejected_run,
            slot,
            RuntimeError("Provider 400"),
            uncertain=False,
            attempted=True,
        )
    item2 = await db_client.get_lead_item(
        int(q2.context_variables["lead_pipeline_item_id"]), s.org.id
    )
    assert item2.stage == "call_finished" and item2.call_status == "call_failed"
    assert item2.call_attempts == 1 and item2.blocks_redial is False

    # 3. Hook 3C: stale uncertain dispatch recovery settles lead as call_timeout (blocks_redial=True)
    uncertain_run = await _run(sessions, campaign, q3, disposition=None, done=False)
    async with sessions() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == uncertain_run.id)
            .values(
                state="initialized",
                is_completed=False,
                gathered_context={"call_initiation_uncertain": True},
                logs={
                    "campaign_dispatch": {
                        "outcome": "uncertain",
                        "uncertain_at": "2020-01-01T00:00:00+00:00",
                        "slot_id": "s3",
                        "scope_key": "org:1",
                    }
                },
            )
        )
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.id == q3.id)
            .values(state="failed")
        )
        await session.commit()

    with patch(
        "api.services.campaign.campaign_call_dispatcher.rate_limiter.reconcile_workflow_slot_mapping",
        AsyncMock(),
    ):
        await dispatcher.recover_stale_dispatches()
    item3 = await db_client.get_lead_item(
        int(q3.context_variables["lead_pipeline_item_id"]), s.org.id
    )
    assert item3.stage == "call_finished" and item3.call_status == "call_timeout"
    assert item3.blocks_redial is True

    # 4. Hook 4: completing campaign settles the batch once remaining call finishes
    async with sessions() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == active_run.id)
            .values(
                is_completed=True,
                state="completed",
                gathered_context={"call_disposition": "user_qualified"},
            )
        )
        await session.commit()
    await on_campaign_run_finished(db_client, active_run.id)
    await on_lead_batch_campaign_completed(db_client, campaign)
    assert (await db_client.get_lead_batch(batch.id, s.org.id)).status == "completed"


async def test_failed_campaign_with_unplaced_initialized_run_settles_lead_as_failed(
    sessions, org_data
):
    s = org_data
    batch, campaign = await _qualified_batch(s)
    await LeadBatchSyncService().sync_source_data(campaign.id)
    q1, _q2, _q3 = await _queued(sessions, campaign.id)

    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.id == q1.id)
            .values(state="processing")
        )
        crashed_run = WorkflowRunModel(
            name="lead-crashed",
            workflow_id=campaign.workflow_id,
            mode="twilio",
            campaign_id=campaign.id,
            queued_run_id=q1.id,
            initial_context=dict(q1.context_variables),
            gathered_context={},
            logs={},
            is_completed=False,
            state="initialized",
        )
        session.add(crashed_run)
        await session.execute(
            update(CampaignModel)
            .where(CampaignModel.id == campaign.id)
            .values(state="failed")
        )
        await session.commit()

    item = await db_client.get_lead_item(
        int(q1.context_variables["lead_pipeline_item_id"]), s.org.id
    )
    fields = await reconcile_item(db_client, item, batch=batch)
    assert fields is not None
    assert fields["stage"] == "call_finished"
    assert fields["call_status"] == "call_failed"
    assert fields["blocks_redial"] is False

    settled = await db_client.get_lead_item(item.id, s.org.id)
    assert settled.stage == "call_finished"
    assert settled.call_status == "call_failed"
    assert settled.blocks_redial is False


async def test_batch_mutations_remain_readable_with_expire_on_commit_true(
    setup_test_database, org_data, monkeypatch
):
    s = org_data
    batch = await db_client.create_lead_batch_with_items(
        s.org.id,
        {
            "batch_key": f"exp-{uuid.uuid4().hex}",
            "source_type": "upload",
            "status": "ingested",
            "settings_snapshot": {"interest_threshold": 0.8},
        },
        [
            {
                "lead_ref": "exp-1",
                "source_key": "exp-1",
                "raw_payload": {"company": "Co"},
            }
        ],
    )
    prod_engine = create_async_engine(setup_test_database)
    try:
        monkeypatch.setattr(
            db_client, "async_session", async_sessionmaker(bind=prod_engine)
        )
        claimed = await db_client.claim_lead_batch(batch.id, s.org.id, "tok-1", 60)
        assert claimed is not None
        assert claimed.settings_snapshot == {"interest_threshold": 0.8}
        assert claimed.status == "ingested"

        updated = await db_client.update_lead_batch(
            batch.id, s.org.id, status="dialing"
        )
        assert updated is not None
        assert updated.status == "dialing"

        completed = await db_client.complete_dialing_lead_batch(batch.id, s.org.id)
        assert completed is not None
        assert completed.status == "completed"
    finally:
        await prod_engine.dispose()
