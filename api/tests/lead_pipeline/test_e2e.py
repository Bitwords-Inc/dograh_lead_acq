"""End-to-end Lead Pipeline run on a real database, through Dograh's real
campaign code.

Only the outside world is faked: the lead streamer's HTTP answer, Gemini, the
telephony readiness check and Redis-backed helpers (job queue, events, call
slots). Everything else is the production path:

  start_streamer_run -> pull_and_process -> verify -> score -> launch campaign
  -> CampaignRunnerService.start_campaign -> sync_campaign_source (lead-batch
  source) -> queued runs -> (dispatcher writes workflow runs) -> completion hook
  for a connected call + Dograh's real status processor for an unconnected one
  -> batch settles -> follow-up retry batch -> next streamer pull is queued.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
    OrganizationConfigurationModel,
    OrganizationModel,
    QueuedRunModel,
    UserModel,
    WorkflowDefinitionModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.services.lead_pipeline import runs, streamer_client
from api.services.lead_pipeline.dashboard import load_dashboard
from api.services.lead_pipeline.decision_maker import Decision
from api.services.lead_pipeline.reconciler import on_campaign_run_finished
from api.services.telephony import status_processor
from api.tests.conftest import DEFAULT_WORKFLOW_DEFINITION

AGENT_JSON = {
    **DEFAULT_WORKFLOW_DEFINITION,
    "nodes": [
        {
            **DEFAULT_WORKFLOW_DEFINITION["nodes"][0],
            "data": {
                **DEFAULT_WORKFLOW_DEFINITION["nodes"][0]["data"],
                "prompt": "You call {{company}} in {{city}} about {{interested_service}}.",
            },
        },
        DEFAULT_WORKFLOW_DEFINITION["nodes"][1],
    ],
}

STREAMER_LEADS = [
    {
        "lead_id": "s1",
        "company": "Fictional Architects",
        "phone": "(512) 555-0101",
        "city": "Austin",
    },
    {
        "lead_id": "s2",
        "company": "Fictional Design Build",
        "phone": "(512) 555-0102",
        "city": "Austin",
    },
    {
        "lead_id": "s3",
        "company": "Fictional Architects No City",
        "phone": "(512) 555-0103",
    },
    {
        "lead_id": "s4",
        "company": "Fictional Taco",
        "phone": "(512) 555-0104",
        "city": "Austin",
    },
    {"lead_id": "s5", "company": "Fictional Fax Shop", "fax": "(512) 555-0105"},
]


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
async def org(sessions):
    async with sessions() as session:
        org = OrganizationModel(provider_id=f"lead-e2e-{uuid.uuid4().hex}")
        session.add(org)
        await session.flush()
        user = UserModel(
            provider_id=f"lead-e2e-{uuid.uuid4().hex}", selected_organization_id=org.id
        )
        session.add(user)
        await session.flush()
        workflow = WorkflowModel(
            name="Draftliner agent", user_id=user.id, organization_id=org.id
        )
        session.add(workflow)
        await session.flush()
        definition = WorkflowDefinitionModel(
            workflow_id=workflow.id,
            workflow_json=AGENT_JSON,
            status="published",
            version_number=1,
            is_current=True,
            workflow_configurations={},
        )
        session.add(definition)
        await session.flush()
        workflow.released_definition_id = definition.id
        service = LeadServiceModel(
            organization_id=org.id,
            service_key="draftliner",
            name="Draftliner",
            description="Remote drafting",
            workflow_id=workflow.id,
            enabled=True,
        )
        session.add(service)
        await session.commit()
    from api.db.organization_client import organization_users_association

    async with sessions() as session:
        await session.execute(
            organization_users_association.insert().values(
                user_id=user.id, organization_id=org.id
            )
        )
        await session.commit()
    yield SimpleNamespace(org=org, user=user, workflow=workflow, service=service)
    async with sessions() as session:
        campaign_ids = select(CampaignModel.id).where(
            CampaignModel.organization_id == org.id
        )
        await session.execute(
            delete(LeadPipelineItemModel).where(
                LeadPipelineItemModel.organization_id == org.id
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
            delete(LeadBatchModel).where(LeadBatchModel.organization_id == org.id)
        )
        await session.execute(
            delete(CampaignModel).where(CampaignModel.organization_id == org.id)
        )
        await session.execute(
            delete(LeadServiceModel).where(LeadServiceModel.organization_id == org.id)
        )
        await session.execute(
            delete(OrganizationConfigurationModel).where(
                OrganizationConfigurationModel.organization_id == org.id
            )
        )
        await session.execute(
            update(WorkflowModel)
            .where(WorkflowModel.id == workflow.id)
            .values(released_definition_id=None)
        )
        await session.execute(
            delete(WorkflowDefinitionModel).where(
                WorkflowDefinitionModel.workflow_id == workflow.id
            )
        )
        await session.execute(
            delete(WorkflowModel).where(WorkflowModel.id == workflow.id)
        )
        await session.execute(
            organization_users_association.delete().where(
                organization_users_association.c.organization_id == org.id
            )
        )
        await session.execute(delete(UserModel).where(UserModel.id == user.id))
        await session.execute(
            delete(OrganizationModel).where(OrganizationModel.id == org.id)
        )
        await session.commit()


class FakeGemini:
    """Qualifies architects / design-build firms for Draftliner."""

    def __init__(self, services, threshold, **_kwargs):
        self.service = services[0]
        self.threshold = threshold

    async def decide(self, lead):
        good = any(
            w in str(lead.get("company")) for w in ("Architects", "Design Build")
        )
        p = 0.93 if good else 0.12
        return Decision(
            probabilities={"draftliner": p},
            service=self.service if good else None,
            probability=p,
            best_service=self.service,
            summary="Fictional summary. Fictional reason.",
            verdict="Qualified" if good else "Non-Qualified",
            threshold=self.threshold,
            model="fake-gemini",
        )

    async def close(self):
        pass


@pytest.fixture
def outside_world(monkeypatch):
    """Fake only what lives outside this process."""
    import api.services.campaign.runner as runner_mod
    import api.services.lead_pipeline.processor as processor_mod
    import api.tasks.arq as arq_mod
    from api.services.campaign.campaign_call_dispatcher import campaign_call_dispatcher
    from api.services.telephony import outbound_readiness
    from api.tasks import campaign_tasks

    queued_jobs = []

    async def fake_enqueue(function_name, *args, **kwargs):
        queued_jobs.append((function_name, args))
        if (
            function_name == "sync_campaign_source"
        ):  # run Dograh's real source sync inline
            await campaign_tasks.sync_campaign_source({}, *args)

    monkeypatch.setattr(arq_mod, "enqueue_job", fake_enqueue)
    monkeypatch.setattr(runner_mod, "enqueue_job", fake_enqueue)
    monkeypatch.setattr(status_processor, "enqueue_job", AsyncMock())
    publisher = SimpleNamespace(publish_sync_completed=AsyncMock())
    monkeypatch.setattr(
        campaign_tasks,
        "get_campaign_event_publisher",
        AsyncMock(return_value=publisher),
    )
    monkeypatch.setattr(status_processor, "notify_campaign_call_completed", AsyncMock())
    monkeypatch.setattr(
        campaign_call_dispatcher, "release_call_slot", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        campaign_call_dispatcher, "get_org_concurrent_limit", AsyncMock(return_value=5)
    )
    monkeypatch.setattr(
        outbound_readiness,
        "resolve_outbound_configuration_id",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(processor_mod, "DecisionMaker", FakeGemini)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")

    async def fake_ping(url, token, timeout, *, limit=None, transport=None):
        return streamer_client.PingResult(
            streamer_client.BATCH,
            f"Received {len(STREAMER_LEADS)}",
            leads=[dict(x) for x in STREAMER_LEADS],
            meta={"count": len(STREAMER_LEADS)},
        )

    monkeypatch.setattr(streamer_client, "ping", fake_ping)
    return SimpleNamespace(queued_jobs=queued_jobs)


async def _dial(sessions, campaign_id, queued, **run_fields):
    """What Dograh's dispatcher does when it places a call."""
    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.id == queued.id)
            .values(state="processed")
        )
        run = WorkflowRunModel(
            name=f"WR-CAMPAIGN-{campaign_id}-{queued.id}",
            workflow_id=run_fields.pop("workflow_id"),
            mode="twilio",
            campaign_id=campaign_id,
            queued_run_id=queued.id,
            initial_context={**queued.context_variables, "campaign_id": campaign_id},
            logs={"campaign_dispatch": {"outcome": "accepted"}},
            **run_fields,
        )
        session.add(run)
        await session.commit()
        return run


async def test_live_run_from_streamer_to_settled_batch(sessions, org, outside_world):
    s = org
    await db_client.upsert_configuration(
        s.org.id, "LEAD_PIPELINE_CONFIG", {"lead_source_token": "streamer-token"}
    )

    # 1. Start Batch (2 batches): passes the real preflight, queues the pull
    await runs.start_streamer_run(
        db_client,
        s.org.id,
        s.user.id,
        batches=2,
        batch_size=5,
        score_only=False,
        retry_failed_calls=True,
    )
    assert outside_world.queued_jobs[-1][0] == "pull_lead_batch"
    plan = outside_world.queued_jobs[-1][1][2]

    # 2. The pull job: store, verify, score, launch the campaign
    result = await runs.pull_and_process(db_client, s.org.id, s.user.id, plan)
    assert result["kind"] == "batch" and result["status"] == "dialing"
    batch_id = result["batch_id"]
    items = {
        i.business: i
        for i in await db_client.list_lead_items_for_batch(batch_id, s.org.id)
    }
    assert items["Fictional Fax Shop"].stage == "number_rejected"
    assert items["Fictional Taco"].stage == "non_qualified"
    assert (
        items["Fictional Architects No City"].stage == "not_sent"
    )  # agent needs {{city}}
    assert "city" in items["Fictional Architects No City"].status_detail
    assert items["Fictional Architects"].stage == "calling"
    assert items["Fictional Design Build"].stage == "calling"

    links = await db_client.list_lead_batch_campaigns(batch_id, s.org.id)
    assert len(links) == 1
    _link, campaign = links[0]
    assert campaign.source_type == "lead-batch" and campaign.state == "running"
    assert campaign.total_rows == 2
    # Calling hours: Austin numbers get one Central-time campaign held to 9-7
    assert campaign.source_id.endswith(":America/Chicago")
    schedule = campaign.orchestrator_metadata["schedule_config"]
    assert schedule["timezone"] == "America/Chicago"
    assert {(s["start_time"], s["end_time"]) for s in schedule["slots"]} == {
        ("09:00", "19:00")
    }

    async with sessions() as session:
        queued = list(
            (
                await session.execute(
                    select(QueuedRunModel)
                    .where(QueuedRunModel.campaign_id == campaign.id)
                    .order_by(QueuedRunModel.id)
                )
            ).scalars()
        )
    ctx = {q.context_variables["company"]: q for q in queued}
    assert ctx["Fictional Architects"].context_variables["city"] == "Austin"
    assert (
        ctx["Fictional Architects"].context_variables["interested_service"]
        == "Draftliner"
    )

    # 3a. Connected call, transferred: Dograh's completion step for lead pipeline
    answered = await _dial(
        sessions,
        campaign.id,
        ctx["Fictional Architects"],
        workflow_id=s.workflow.id,
        is_completed=True,
        state="completed",
        gathered_context={
            "call_disposition": "transfer_call",
            "call_tags": ["transfer"],
        },
        usage_info={"call_duration_seconds": 75},
    )
    await on_campaign_run_finished(db_client, answered.id)

    # 3b. Unconnected call (no answer): Dograh's real telephony status processor
    unanswered = await _dial(
        sessions,
        campaign.id,
        ctx["Fictional Design Build"],
        workflow_id=s.workflow.id,
        is_completed=False,
        state="initialized",
    )
    await status_processor._process_status_update(
        unanswered.id,
        status_processor.StatusCallbackRequest(call_id="CA1", status="no-answer"),
    )

    items = {
        i.business: i
        for i in await db_client.list_lead_items_for_batch(batch_id, s.org.id)
    }
    hot = items["Fictional Architects"]
    assert hot.call_status == "called" and hot.call_transferred and hot.blocks_redial
    assert hot.call_duration_s == 75 and hot.workflow_run_id == answered.id
    cold = items["Fictional Design Build"]
    # Dograh queued its own quick retry for the no-answer (retry_on_no_answer)
    assert cold.stage in ("calling", "call_finished")
    if cold.stage == "calling":
        async with sessions() as session:
            retry = (
                await session.execute(
                    select(QueuedRunModel).where(
                        QueuedRunModel.parent_queued_run_id
                        == ctx["Fictional Design Build"].id
                    )
                )
            ).scalar_one()
        again = await _dial(
            sessions,
            campaign.id,
            retry,
            workflow_id=s.workflow.id,
            is_completed=False,
            state="initialized",
        )
        await status_processor._process_status_update(
            again.id,
            status_processor.StatusCallbackRequest(call_id="CA2", status="no-answer"),
        )
    cold = await db_client.get_lead_item(cold.id, s.org.id)
    assert (
        cold.call_status == "call_failed"
        and not cold.blocks_redial
        and cold.call_attempts >= 1
    )

    # 4. The batch settled: completed, retry batch saved, next pull queued
    batch = await db_client.get_lead_batch(batch_id, s.org.id)
    assert batch.status == "completed"
    batches, _ = await db_client.list_lead_batches(s.org.id)
    retry_batch = next(b for b in batches if b.parent_batch_id == batch_id)
    assert retry_batch.status == "waiting" and retry_batch.total_leads == 1
    assert outside_world.queued_jobs[-1][0] == "pull_lead_batch"
    assert outside_world.queued_jobs[-1][1][2]["remaining"] == 1

    # 5. Never call a reached number again
    assert await db_client.get_blocked_numbers(
        s.org.id, ["+15125550101", "+15125550102"]
    ) == {"+15125550101"}

    # 6. The dashboard shows it the way dograh_caller did
    data = await load_dashboard(db_client, s.org.id)
    summary = data.summary(str(batch_id))
    nodes = summary["nodes"]
    assert nodes["incoming"]["total"] == 5
    assert nodes["number_verifier"]["rejected"] == 1
    assert nodes["qualified"]["total"] == 3 and nodes["non_qualified"]["total"] == 1
    assert nodes["calling_agent"]["not_sent"] == 1
    assert nodes["call_results"] == {"total": 2, "called": 1, "failed": 1, "timeout": 0}
    assert nodes["transferred"]["total"] == 1
    assert summary["runner"]["batches_completed"] == 1


async def test_stop_pauses_campaign_and_keeps_undialed_leads_resumable(
    sessions, org, outside_world, monkeypatch
):
    s = org
    await db_client.upsert_configuration(
        s.org.id, "LEAD_PIPELINE_CONFIG", {"lead_source_token": "streamer-token"}
    )
    await runs.start_streamer_run(
        db_client,
        s.org.id,
        s.user.id,
        batches=3,
        batch_size=5,
        score_only=False,
        retry_failed_calls=False,
    )
    plan = outside_world.queued_jobs[-1][1][2]
    result = await runs.pull_and_process(db_client, s.org.id, s.user.id, plan)
    batch = await db_client.get_lead_batch(result["batch_id"], s.org.id)
    _link, campaign = (await db_client.list_lead_batch_campaigns(batch.id, s.org.id))[0]

    # One call is on the line when Stop is pressed; the other was never dialed.
    async with sessions() as session:
        queued = list(
            (
                await session.execute(
                    select(QueuedRunModel)
                    .where(QueuedRunModel.campaign_id == campaign.id)
                    .order_by(QueuedRunModel.id)
                )
            ).scalars()
        )
    on_line = await _dial(
        sessions,
        campaign.id,
        queued[0],
        workflow_id=s.workflow.id,
        is_completed=False,
        state="running",
    )

    stopped = await runs.stop_batch(db_client, batch)
    assert (await db_client.get_campaign(campaign.id, s.org.id)).state == "paused"
    all_items = await db_client.list_lead_items_for_batch(batch.id, s.org.id)
    items = {i.queued_run_id: i for i in all_items if i.queued_run_id}
    interrupted = next(i for i in all_items if i.stage == "interrupted")  # never dialed
    assert interrupted.campaign_id is None
    assert items[queued[0].id].stage == "calling"  # still on the line
    assert stopped.status == "dialing"

    # The call on the line ends normally and is recorded; the batch then settles.
    async with sessions() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == on_line.id)
            .values(
                is_completed=True,
                state="completed",
                gathered_context={"call_disposition": "user_hangup"},
            )
        )
        await session.commit()
    await on_campaign_run_finished(db_client, on_line.id)
    done = await db_client.get_lead_batch(batch.id, s.org.id)
    assert done.status == "interrupted"
    # A stopped chain never pulls more leads.
    assert (
        sum(1 for name, _ in outside_world.queued_jobs if name == "pull_lead_batch")
        == 1
    )

    # Resuming offers only the interrupted lead again, never the called one.
    monkeypatch.setattr(runs, "enqueue_processing", AsyncMock())
    await runs.start_waiting_batch(db_client, done)
    after = {
        i.id: i for i in await db_client.list_lead_items_for_batch(batch.id, s.org.id)
    }
    assert after[interrupted.id].stage == "qualified_waiting"
    assert after[items[queued[0].id].id].stage == "call_finished"
    # Its old queue row was withdrawn, so the paused campaign can never dial it.
    async with sessions() as session:
        old_row = await session.get(QueuedRunModel, queued[1].id)
    assert old_row.state == "failed"
