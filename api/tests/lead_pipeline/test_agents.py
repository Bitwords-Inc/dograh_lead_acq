"""Course-based calling agents, standard services and calling hours."""

from types import SimpleNamespace

import pytest

from api.schemas.workflow_configurations import WorkflowConfigurationDefaults
from api.services.lead_pipeline import agent_templates
from api.services.lead_pipeline.agents import (
    standard_services_text,
    validate_definition,
)
from api.services.lead_pipeline.launcher import (
    campaign_source_id,
    lead_context,
    lead_zone,
    parse_campaign_source_id,
)
from api.services.lead_pipeline.services_yaml import parse_services_yaml
from api.services.lead_pipeline.settings import CallingHours, LeadPipelineSettings


async def _make_user(db_session, slug: str):
    user, _ = await db_session.get_or_create_user_by_provider_id(f"{slug}_user")
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        f"{slug}_org", user.id
    )
    await db_session.update_user_selected_organization(user.id, org.id)
    return await db_session.get_user_by_id(user.id)


# ------------------------------------------------------------------ templates


@pytest.mark.parametrize("key", ["paradise", "growth_engine", "draftliner", "other"])
def test_agent_definitions_are_valid_dograh_workflows(key):
    definition = agent_templates.build_agent_definition(key, closer="Ryan")
    validate_definition(definition)
    types = sorted(n["type"] for n in definition["nodes"])
    assert types == ["endCall", "globalNode", "startCall"]


def test_agent_script_follows_the_course():
    ge = agent_templates.build_agent_definition("growth_engine", closer="Ryan")
    text = "\n".join(n["data"].get("prompt", "") for n in ge["nodes"])
    # The 8 facts, the say-no rule, and the four endings
    for phrase in (
        "Can they build what they win",
        "Cash flow",
        "Who decides",
        "WHEN TO SAY NO",
        "walkthrough",
        "callback",
    ):
        assert phrase.lower() in text.lower(), phrase
    # Guardrails: no prices, no "free", honest about being an AI, stop on request
    assert "$" not in text
    assert "Never quote a price" in text
    assert "AI assistant" in text
    assert "Take me off your list" in text
    # The closer named in settings is used
    assert "Ryan" in text and "{closer}" not in text


def test_lead_variables_are_optional():
    """Every lead field used by the template has a fallback, so a lead with
    only a phone number is still sendable."""
    from api.services.workflow.dto import ReactFlowDTO
    from api.services.workflow.workflow_graph import WorkflowGraph

    definition = agent_templates.build_agent_definition("paradise")
    graph = WorkflowGraph(ReactFlowDTO(**definition))
    assert set(graph.get_required_template_variables()) == set()


def test_dispositions_are_valid_workflow_configuration():
    configs = WorkflowConfigurationDefaults.model_validate(
        agent_templates.agent_configurations()
    )
    codes = [d.code for d in configs.call_dispositions]
    assert {
        "drawings_coming",
        "walkthrough_booked",
        "callback_set",
        "do_not_call",
    } <= set(codes)
    assert "transfer_call" not in codes
    assert "call_transferred" not in codes


def test_custom_service_uses_service_meta_not_paradise_default():
    definition = agent_templates.build_agent_definition(
        "solar_estimating",
        closer="Alex",
        service_meta={
            "name": "Solar Estimating",
            "description": "Commercial rooftop solar takeoffs and PE-free layout support.",
            "good_fit": "Commercial solar EPCs",
            "not_a_fit": "Residential homeowners",
        },
        tool_uuids=["tool-uuid-1"],
        document_uuids=["doc-uuid-1"],
    )
    validate_definition(definition)
    text = "\n".join(n["data"].get("prompt", "") for n in definition["nodes"])
    assert "Solar Estimating" in text
    assert "Commercial solar EPCs" in text
    assert "Alex" in text
    start_node = next(n for n in definition["nodes"] if n["type"] == "startCall")
    assert start_node["data"]["tool_uuids"] == ["tool-uuid-1"]
    assert start_node["data"]["document_uuids"] == ["doc-uuid-1"]


def test_draftliner_script_clarifies_no_pe_ra_stamps():
    df = agent_templates.build_agent_definition("draftliner", closer="Ryan")
    text = "\n".join(n["data"].get("prompt", "") for n in df["nodes"])
    assert "does not provide PE or RA stamps" in text


def test_standard_services_include_growth_engine():
    services = {
        s["service_key"]: s for s in parse_services_yaml(standard_services_text())
    }
    assert set(services) == {"draftliner", "paradise", "growth_engine"}
    assert all(s["agent_id"] is None for s in services.values())
    assert "Growth Engine" in services["paradise"]["not_a_fit"]


# -------------------------------------------------------------- calling hours


def test_calling_hours_defaults_and_validation():
    hours = CallingHours()
    assert (hours.start_time, hours.end_time) == ("09:00", "19:00")
    config = hours.schedule_config("America/Chicago")
    assert config["timezone"] == "America/Chicago" and len(config["slots"]) == 5
    assert hours.zone_for("Not/AZone") == "America/New_York"
    assert hours.zone_for("America/Denver") == "America/Denver"
    with pytest.raises(ValueError):
        CallingHours(start_time="19:00", end_time="09:00")
    with pytest.raises(ValueError):
        CallingHours(fallback_timezone="Mars/Base")
    with pytest.raises(ValueError):
        CallingHours(days=[7])


def test_source_id_round_trip():
    assert parse_campaign_source_id(campaign_source_id(3, 4)) == (3, 4, None)
    assert parse_campaign_source_id(
        campaign_source_id(3, 4, "America/Indiana/Indianapolis")
    ) == (3, 4, "America/Indiana/Indianapolis")
    with pytest.raises(ValueError):
        parse_campaign_source_id("7")


def test_lead_zone_and_context():
    settings = LeadPipelineSettings()
    item = SimpleNamespace(
        id=5,
        lead_ref="L-5",
        raw_payload={"company": "Acme Framing"},
        phone_e164="+13125550100",
        phone_timezone="America/Chicago",
        decision_summary="Framing sub in Chicago, bids GC work",
        source_label="streamer",
    )
    assert lead_zone(item, settings) == "America/Chicago"
    assert (
        lead_zone(item, LeadPipelineSettings(calling_hours={"enabled": False})) is None
    )
    ctx = lead_context(item, "Paradise", settings, {"company"})
    assert ctx["lead_summary"].startswith("Framing sub")
    assert ctx["lead_source"] == "streamer"


# --------------------------------------------------------------------- routes


async def test_seed_and_create_agent(test_client_factory, db_session):
    user = await _make_user(db_session, "lp_agents")
    async with test_client_factory(user) as client:
        r = await client.post("/api/v1/lead-pipeline/services/seed")
        assert r.status_code == 200, r.text
        assert all(x["created"] for x in r.json())
        # Seeding again never changes existing services
        r = await client.post("/api/v1/lead-pipeline/services/seed")
        assert not any(x["created"] for x in r.json())

        services = (await client.get("/api/v1/lead-pipeline/services")).json()
        ge = next(s for s in services if s["service_key"] == "growth_engine")
        assert ge["enabled"] is False and ge["workflow_id"] is None

        r = await client.post(f"/api/v1/lead-pipeline/services/{ge['id']}/create-agent")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["enabled"] is True and body["workflow_id"]
        assert body["required_variables"] == []

    workflow = await db_session.get_workflow(
        body["workflow_id"], organization_id=user.selected_organization_id
    )
    assert workflow.released_definition is not None
    codes = [d["code"] for d in workflow.workflow_configurations["call_dispositions"]]
    assert "walkthrough_booked" in codes
    released = workflow.released_definition.workflow_configurations
    assert released["call_dispositions"]
    # KB full_document was created and linked on startCall
    start_node = next(
        n
        for n in workflow.released_definition.workflow_json["nodes"]
        if n["type"] == "startCall"
    )
    assert len(start_node["data"].get("document_uuids", [])) == 1
    doc = await db_session.get_document_by_uuid(
        start_node["data"]["document_uuids"][0], user.selected_organization_id
    )
    assert doc is not None and doc.processing_status == "completed" and doc.full_text


async def test_custom_service_and_closer_phone_wire_kb_and_transfer_tool(
    test_client_factory, db_session
):
    user = await _make_user(db_session, "lp_custom_agent")
    async with test_client_factory(user) as client:
        r = await client.put(
            "/api/v1/lead-pipeline/settings",
            json={"closer_name": "Jordan", "closer_phone": "+15551234567"},
        )
        assert r.status_code == 200, r.text
        created = await client.post(
            "/api/v1/lead-pipeline/services",
            json={
                "service_key": "custom_bidding",
                "name": "Custom Bidding",
                "description": "Specialized commercial bidding support.",
                "good_fit": "Commercial electrical subs",
                "not_a_fit": "Homeowners",
            },
        )
        assert created.status_code == 200, created.text
        svc_id = created.json()["id"]
        agent_resp = await client.post(
            f"/api/v1/lead-pipeline/services/{svc_id}/create-agent"
        )
        assert agent_resp.status_code == 200, agent_resp.text
        wf_id = agent_resp.json()["workflow_id"]
    workflow = await db_session.get_workflow(
        wf_id, organization_id=user.selected_organization_id
    )
    start_node = next(
        n
        for n in workflow.released_definition.workflow_json["nodes"]
        if n["type"] == "startCall"
    )
    assert len(start_node["data"].get("tool_uuids", [])) == 1
    assert len(start_node["data"].get("document_uuids", [])) == 1
    tool = await db_session.get_tool_by_uuid(
        start_node["data"]["tool_uuids"][0], user.selected_organization_id
    )
    assert (
        tool is not None and tool.definition["config"]["destination"] == "+15551234567"
    )


async def test_create_agent_is_org_scoped(test_client_factory, db_session):
    a = await _make_user(db_session, "lp_agents_a")
    b = await _make_user(db_session, "lp_agents_b")
    async with test_client_factory(a) as client:
        await client.post("/api/v1/lead-pipeline/services/seed")
        service_id = (await client.get("/api/v1/lead-pipeline/services")).json()[0][
            "id"
        ]
    async with test_client_factory(b) as client:
        r = await client.post(
            f"/api/v1/lead-pipeline/services/{service_id}/create-agent"
        )
        assert r.status_code == 404


async def test_calling_hours_settings_round_trip(test_client_factory, db_session):
    user = await _make_user(db_session, "lp_hours")
    async with test_client_factory(user) as client:
        r = await client.put(
            "/api/v1/lead-pipeline/settings",
            json={
                "calling_hours": {"start_time": "10:00", "end_time": "18:30"},
                "closer_name": "Ryan",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["calling_hours"]["start_time"] == "10:00"
        r = await client.put(
            "/api/v1/lead-pipeline/settings",
            json={"calling_hours": {"start_time": "20:00", "end_time": "08:00"}},
        )
        assert r.status_code == 400
