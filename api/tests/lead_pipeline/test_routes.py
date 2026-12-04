"""Lead Pipeline API routes: org scoping, settings masking, services,
uploads (score-only, no job runs) and exports."""

import io
from unittest.mock import AsyncMock

from openpyxl import Workbook, load_workbook

import api.services.lead_pipeline.runs as runs


async def _make_user(db_session, slug: str):
    user, _ = await db_session.get_or_create_user_by_provider_id(f"{slug}_user")
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        f"{slug}_org", user.id
    )
    await db_session.update_user_selected_organization(user.id, org.id)
    return await db_session.get_user_by_id(user.id)


SERVICE = {
    "service_key": "draftliner",
    "name": "Draftliner",
    "description": "Remote drafting",
}


async def test_settings_secrets_are_masked_and_kept(test_client_factory, db_session):
    user = await _make_user(db_session, "lp_settings")
    async with test_client_factory(user) as client:
        r = await client.put(
            "/api/v1/lead-pipeline/settings",
            json={
                "lead_source_token": "streamer-secret-token-1234",
                "interest_threshold": 0.9,
            },
        )
        assert r.status_code == 200, r.text
        masked = r.json()["lead_source_token"]
        assert masked != "streamer-secret-token-1234" and masked.endswith("1234")
        # Sending the masked value back keeps the stored secret
        r = await client.put(
            "/api/v1/lead-pipeline/settings", json={"lead_source_token": masked}
        )
        assert r.json()["lead_source_token"] == masked
        assert r.json()["interest_threshold"] == 0.9
        r = await client.put(
            "/api/v1/lead-pipeline/settings", json={"gemini_thinking_level": "MINIMAL"}
        )
        assert r.status_code == 200
        r = await client.put(
            "/api/v1/lead-pipeline/settings", json={"gemini_thinking_level": "INVALID"}
        )
        assert r.status_code == 400
        r = await client.put(
            "/api/v1/lead-pipeline/settings",
            json={"telephony_configuration_id": 999999},
        )
        assert r.status_code == 404


async def test_services_are_org_scoped(test_client_factory, db_session):
    a = await _make_user(db_session, "lp_svc_a")
    b = await _make_user(db_session, "lp_svc_b")
    async with test_client_factory(a) as client:
        r = await client.post("/api/v1/lead-pipeline/services", json=SERVICE)
        assert r.status_code == 200, r.text
        service_id = r.json()["id"]
        assert (
            await client.post("/api/v1/lead-pipeline/services", json=SERVICE)
        ).status_code == 409
        r = await client.post(
            "/api/v1/lead-pipeline/services",
            json={**SERVICE, "service_key": "x", "workflow_id": 999999},
        )
        assert r.status_code == 404
    async with test_client_factory(b) as client:
        assert (await client.get("/api/v1/lead-pipeline/services")).json() == []
        r = await client.put(
            f"/api/v1/lead-pipeline/services/{service_id}", json={"name": "Hijack"}
        )
        assert r.status_code == 404
        assert (
            await client.delete(f"/api/v1/lead-pipeline/services/{service_id}")
        ).status_code == 404


async def test_services_yaml_import_disables_services_without_agent(
    test_client_factory, db_session
):
    user = await _make_user(db_session, "lp_yaml")
    text = "services:\n  - id: paradise\n    name: Paradise\n    agent_id: 999999\n    description: Estimating\n"
    async with test_client_factory(user) as client:
        r = await client.post(
            "/api/v1/lead-pipeline/services/import-yaml", json={"yaml_text": text}
        )
        assert r.status_code == 200, r.text
        assert r.json()[0]["enabled"] is False and r.json()[0]["workflow_id"] is None


async def test_upload_creates_batch_in_db_and_exports(
    test_client_factory, db_session, monkeypatch
):
    user = await _make_user(db_session, "lp_upload")
    enqueue = AsyncMock()
    monkeypatch.setattr(runs, "enqueue_processing", enqueue)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-used")
    wb = Workbook()
    ws = wb.active
    ws.append(["Company", "Phone", "Industry"])
    ws.append(["Fictional Framing", "(512) 555-0101", "Framing"])
    ws.append(["Fictional Concrete", 15125550102.0, "Concrete"])
    buf = io.BytesIO()
    wb.save(buf)
    async with test_client_factory(user) as client:
        # Preflight: no services yet
        r = await client.post(
            "/api/v1/lead-pipeline/runs/upload",
            files={"file": ("leads.xlsx", buf.getvalue())},
            data={"score_only": "true"},
        )
        assert r.status_code == 400 and "services" in r.json()["detail"]
        await client.post("/api/v1/lead-pipeline/services", json=SERVICE)
        r = await client.post(
            "/api/v1/lead-pipeline/runs/upload",
            files={"file": ("leads.xlsx", buf.getvalue())},
            data={"score_only": "true"},
        )
        assert r.status_code == 200, r.text
        batch = r.json()
        assert (
            batch["source_type"] == "xlsx_upload"
            and batch["total_leads"] == 2
            and batch["score_only"]
        )
        enqueue.assert_awaited_once()

        r = await client.get(
            "/api/v1/lead-pipeline/leads", params={"batch_id": batch["id"]}
        )
        assert r.json()["total"] == 2
        lead_id = r.json()["leads"][0]["id"]
        detail = (await client.get(f"/api/v1/lead-pipeline/leads/{lead_id}")).json()
        assert detail["raw_payload"]["Company"].startswith("Fictional")

        summary = (
            await client.get(
                "/api/v1/lead-pipeline/summary", params={"batch_id": batch["id"]}
            )
        ).json()
        assert summary["counts"]["incoming"] == 2

        r = await client.get(
            "/api/v1/lead-pipeline/export",
            params={"batch_id": batch["id"], "format": "xlsx"},
        )
        assert r.status_code == 200
        sheet = load_workbook(io.BytesIO(r.content)).active
        assert sheet.max_row == 3 and sheet["A1"].value == "lead_ref"
        r = await client.get(
            "/api/v1/lead-pipeline/export",
            params={"batch_id": batch["id"], "format": "csv"},
        )
        assert r.status_code == 200 and "Fictional" in r.text

        # Stop: nothing is processing it, so it ends as interrupted
        r = await client.post(f"/api/v1/lead-pipeline/batches/{batch['id']}/stop")
        assert r.status_code == 200 and r.json()["status"] == "interrupted"

    other = await _make_user(db_session, "lp_upload_other")
    async with test_client_factory(other) as client:
        assert (
            await client.get(f"/api/v1/lead-pipeline/leads/{lead_id}")
        ).status_code == 404
        assert (
            await client.get(f"/api/v1/lead-pipeline/batches/{batch['id']}")
        ).status_code == 404
        assert (
            await client.post(f"/api/v1/lead-pipeline/batches/{batch['id']}/stop")
        ).status_code == 404


async def test_bad_upload_is_rejected(test_client_factory, db_session):
    user = await _make_user(db_session, "lp_bad_upload")
    async with test_client_factory(user) as client:
        r = await client.post(
            "/api/v1/lead-pipeline/runs/upload",
            files={"file": ("leads.pdf", b"%PDF")},
        )
        assert r.status_code == 400


async def test_dashboard_endpoints_serve_the_caller_ui_shapes(
    test_client_factory, db_session, monkeypatch
):
    user = await _make_user(db_session, "lp_dash")
    monkeypatch.setattr(runs, "enqueue_processing", AsyncMock())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-used")
    leads = [
        {"company": "Fictional Framing", "phone": "(512) 555-0101"},
        {"company": "Fictional Concrete", "phone": "(512) 555-0102"},
    ]
    async with test_client_factory(user) as client:
        await client.post("/api/v1/lead-pipeline/services", json=SERVICE)
        r = await client.post(
            "/api/v1/lead-pipeline/runs/leads",
            json={"leads": leads, "score_only": True},
        )
        batch_id = str(r.json()["id"])

        summary = (await client.get("/api/v1/lead-pipeline/dashboard/summary")).json()
        assert summary["selected_batch_id"] == batch_id
        assert summary["nodes"]["incoming"]["total"] == 2
        assert summary["nodes"]["number_verifier"]["waiting"] == 2
        assert summary["services"] == [{"id": "draftliner", "name": "Draftliner"}]
        assert summary["batches"][0]["label"] == f"Batch #{batch_id} · API"
        assert summary["runner"]["state"] == "idle"
        assert summary["batches"][0]["is_active"] is True

        # Stop batch via dashboard endpoint -> can_start becomes True with pending_leads
        stopped = (
            await client.post(
                f"/api/v1/lead-pipeline/dashboard/batches/{batch_id}/stop"
            )
        ).json()
        assert stopped["batches"][0]["can_start"] is True
        assert stopped["runner"]["pending_batches"] == 1
        assert stopped["runner"]["pending_leads"] == 2

        # Start waiting/interrupted batch in score_only mode via dashboard endpoint
        resumed = (
            await client.post(
                f"/api/v1/lead-pipeline/dashboard/batches/{batch_id}/start",
                json={"score_only": True},
            )
        ).json()
        assert resumed["batches"][0]["is_active"] is True
        assert resumed["batches"][0]["score_only"] is True

        leads_view = (
            await client.get(
                "/api/v1/lead-pipeline/dashboard/leads",
                params={"view": "incoming", "batch_id": batch_id},
            )
        ).json()
        assert leads_view["total"] == 2
        lead_id = leads_view["rows"][0]["lead_id"]
        assert lead_id.startswith("L")

        detail = (
            await client.get(f"/api/v1/lead-pipeline/dashboard/leads/{lead_id}")
        ).json()
        assert detail["business"].startswith("Fictional")
        assert [s["stage"] for s in detail["journey"]][:2] == [
            "Received",
            "Number Check",
        ]
        assert (
            await client.get(
                "/api/v1/lead-pipeline/dashboard/leads", params={"view": "nope"}
            )
        ).status_code == 400

    other = await _make_user(db_session, "lp_dash_other")
    async with test_client_factory(other) as client:
        r = await client.get(f"/api/v1/lead-pipeline/dashboard/leads/{lead_id}")
        assert r.status_code == 404


async def test_legacy_external_media_does_not_502_or_sign_missing_keys(
    test_client_factory, db_session
):
    user = await _make_user(db_session, "lp_legacy_media")
    org_id = user.selected_organization_id
    batch = await db_session.create_lead_batch_with_items(
        org_id,
        {
            "batch_key": "legacy_media_test",
            "label": "Legacy",
            "source_type": "legacy_import",
            "status": "completed",
            "is_legacy": True,
            "settings_snapshot": {},
        },
        [
            {
                "lead_ref": "leg_media_1",
                "source_key": "legacy:1",
                "business": "Fictional Legacy Co",
                "stage": "call_finished",
                "status": "called",
                "is_final": True,
                "call_status": "called",
                "call_disposition": "user_qualified",
                "blocks_redial": True,
                "legacy_call": {
                    "run_id": 2435,
                    "recording_url": "recordings/2435.wav",
                    "transcript_url": "transcripts/2435.txt",
                },
            }
        ],
    )
    item = (await db_session.list_lead_items_for_batch(batch.id, org_id))[0]
    display_id = f"L{item.id:06d}"
    async with test_client_factory(user) as client:
        detail = (
            await client.get(f"/api/v1/lead-pipeline/dashboard/leads/{display_id}")
        ).json()
        assert detail["call"]["audio_tracks"] == []
        assert detail["call"]["transcript_available"] is False
        assert detail["call"]["is_external_legacy"] is True
        assert detail["call"]["legacy_recording_ref"] == "recordings/2435.wav"
        tr = await client.get(
            f"/api/v1/lead-pipeline/dashboard/leads/{display_id}/transcript"
        )
        assert tr.status_code == 404


async def test_settings_validates_streamer_url_in_saas_mode(
    test_client_factory, db_session, monkeypatch
):
    import api.utils.url_security as url_security

    user = await _make_user(db_session, "lp_saas_url")
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    async with test_client_factory(user) as client:
        r = await client.put(
            "/api/v1/lead-pipeline/settings",
            json={"lead_source_url": "http://127.0.0.1:9999"},
        )
        assert r.status_code == 400
