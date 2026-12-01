"""Lead Pipeline API: settings, services, batches, leads, exports.

Mounted at /api/v1/lead-pipeline. Every handler is scoped to the caller's
selected organization.
"""

import asyncio
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field

from api.db import db_client
from api.db.lead_pipeline import LeadServiceKeyConflictError
from api.db.models import UserModel
from api.services.auth.depends import get_user_with_selected_organization
from api.services.lead_pipeline import exporter, streamer_client
from api.services.lead_pipeline.agents import (
    AgentTemplateError,
    create_service_agent,
    seed_standard_services,
)
from api.services.lead_pipeline.dashboard import load_dashboard, set_runner_state
from api.services.lead_pipeline.dashboard import media_exists as dashboard_media_exists
from api.services.lead_pipeline.dashboard import media_url as dashboard_media_url
from api.services.lead_pipeline.dashboard import (
    transcript_text as dashboard_transcript_text,
)
from api.services.lead_pipeline.dashboard_views import DashboardViews, parse_transcript
from api.services.lead_pipeline.ingestion import MAX_UPLOAD_BYTES, LeadUploadError
from api.services.lead_pipeline.launcher import workflow_variables
from api.services.lead_pipeline.runs import (
    LeadRunError,
    rerun_decision_errors,
    start_leads_run,
    start_streamer_run,
    start_upload_run,
    start_waiting_batch,
    stop_batch,
)
from api.services.lead_pipeline.schemas import (
    ExportFormat,
    ExportKind,
    LeadBatchCampaignResponse,
    LeadBatchListResponse,
    LeadBatchResponse,
    LeadItemDetail,
    LeadItemListResponse,
    LeadItemSummary,
    LeadPipelineCheckResponse,
    LeadPipelineSettingsRequest,
    LeadPipelineSummaryResponse,
    LeadServiceRequest,
    LeadServiceResponse,
    LeadServiceUpdateRequest,
    LeadsRunRequest,
    ServicesYamlImportRequest,
    StreamerRunRequest,
)
from api.services.lead_pipeline.services_yaml import (
    ServicesYamlError,
    import_services_yaml,
)
from api.services.lead_pipeline.settings import (
    load_settings,
    masked_settings,
    resolve_gemini_auth,
    save_settings,
)

router = APIRouter(prefix="/lead-pipeline", tags=["lead-pipeline"])

Org = Depends(get_user_with_selected_organization)


def _org(user: UserModel) -> int:
    return user.selected_organization_id


# ------------------------------------------------------------------ settings


@router.get("/settings")
async def get_lead_pipeline_settings(user: UserModel = Org) -> dict[str, Any]:
    return masked_settings(await load_settings(db_client, _org(user)))


@router.put("/settings")
async def update_lead_pipeline_settings(
    request: LeadPipelineSettingsRequest, user: UserModel = Org
) -> dict[str, Any]:
    org = _org(user)
    incoming = request.model_dump(exclude_unset=True)
    if incoming.get("lead_source_url"):
        from api.utils.url_security import validate_user_configured_service_url

        try:
            await asyncio.to_thread(
                validate_user_configured_service_url,
                incoming["lead_source_url"],
                field_name="Lead streamer URL",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if incoming.get("telephony_configuration_id") is not None:
        config = await db_client.get_telephony_configuration_for_org(
            incoming["telephony_configuration_id"], org
        )
        if config is None:
            raise HTTPException(
                status_code=404, detail="Telephony configuration not found"
            )
    if incoming.get("gemini_provider_connection_uuid"):
        connection = await db_client.get_provider_connection(
            org, incoming["gemini_provider_connection_uuid"]
        )
        if connection is None:
            raise HTTPException(status_code=404, detail="Provider connection not found")
        if connection.provider not in (
            "google",
            "google_realtime",
            "google_vertex",
            "google_vertex_realtime",
        ):
            raise HTTPException(
                status_code=400,
                detail="Choose a Google (Gemini API key or Google Vertex) provider connection",
            )
    if incoming.get("campaign_user_id") is not None:
        if not await db_client.is_user_member_of_organization(
            incoming["campaign_user_id"], org
        ):
            raise HTTPException(
                status_code=404, detail="User is not in this organization"
            )
    try:
        settings = await save_settings(db_client, org, incoming)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return masked_settings(settings)


@router.post("/settings/check")
async def check_lead_pipeline_setup(user: UserModel = Org) -> LeadPipelineCheckResponse:
    """Check everything a run needs. Takes no leads and calls nobody."""
    org = _org(user)
    settings = await load_settings(db_client, org)
    checks: list[dict[str, Any]] = []

    ok, message = await streamer_client.check_health(settings.lead_source_url)
    checks.append({"name": "Lead streamer reachable", "ok": ok, "message": message})
    if settings.lead_source_token:
        ok, message, _ = await streamer_client.check_stats(
            settings.lead_source_url, settings.lead_source_token
        )
    else:
        ok, message = False, "No streamer token set."
    checks.append({"name": "Lead streamer token", "ok": ok, "message": message})

    auth = await resolve_gemini_auth(db_client, org, settings)
    if auth:
        import asyncio

        from api.services.lead_pipeline.decision_maker import check_gemini_access

        try:
            await asyncio.to_thread(
                check_gemini_access,
                auth.get("api_key", ""),
                settings.gemini_model,
                settings.gemini_timeout_seconds,
                provider=auth.get("provider", "google"),
                project_id=auth.get("project_id"),
                location=auth.get("location"),
                credentials=auth.get("credentials"),
            )
            checks.append(
                {
                    "name": "Gemini",
                    "ok": True,
                    "message": f"Model {settings.gemini_model} is available.",
                }
            )
        except Exception as exc:  # noqa: BLE001 - reported to the operator
            checks.append({"name": "Gemini", "ok": False, "message": str(exc)[:300]})
    else:
        checks.append(
            {
                "name": "Gemini",
                "ok": False,
                "message": "No Gemini API key or Google Vertex connection.",
            }
        )

    services = await db_client.list_lead_services(org, enabled_only=True)
    if not services:
        checks.append(
            {"name": "Services", "ok": False, "message": "No enabled services."}
        )
    for service in services:
        if not service.workflow_id:
            checks.append(
                {
                    "name": f"Service {service.name}",
                    "ok": False,
                    "message": "No calling agent.",
                }
            )
            continue
        workflow = await db_client.get_workflow(
            service.workflow_id, organization_id=org
        )
        published = workflow is not None and workflow.released_definition is not None
        checks.append(
            {
                "name": f"Service {service.name}",
                "ok": published,
                "message": f"Agent '{workflow.name}' is published."
                if published
                else "The agent is missing or not published.",
            }
        )

    from api.services.lead_pipeline.runs import preflight

    for problem in await preflight(db_client, org, settings, score_only=False):
        if problem.startswith("Calls cannot"):
            checks.append({"name": "Telephony", "ok": False, "message": problem})
    if not any(c["name"] == "Telephony" for c in checks):
        checks.append(
            {"name": "Telephony", "ok": True, "message": "Outbound calling is ready."}
        )
    return LeadPipelineCheckResponse(ok=all(c["ok"] for c in checks), checks=checks)


# ------------------------------------------------------------------ services


async def _service_response(service, org: int) -> LeadServiceResponse:
    workflow_name, required = None, []
    if service.workflow_id:
        workflow = await db_client.get_workflow(
            service.workflow_id, organization_id=org
        )
        if workflow is not None:
            workflow_name = workflow.name
            required = sorted(workflow_variables(workflow)[0])
    data = LeadServiceResponse.model_validate(service)
    return data.model_copy(
        update={"workflow_name": workflow_name, "required_variables": required}
    )


async def _check_workflow(workflow_id: int | None, org: int) -> None:
    if workflow_id is None:
        return
    if await db_client.get_workflow(workflow_id, organization_id=org) is None:
        raise HTTPException(status_code=404, detail="Agent not found")


@router.get("/services")
async def list_lead_services(user: UserModel = Org) -> list[LeadServiceResponse]:
    org = _org(user)
    return [
        await _service_response(s, org) for s in await db_client.list_lead_services(org)
    ]


@router.post("/services")
async def create_lead_service(
    request: LeadServiceRequest, user: UserModel = Org
) -> LeadServiceResponse:
    org = _org(user)
    await _check_workflow(request.workflow_id, org)
    try:
        service = await db_client.create_lead_service(org, **request.model_dump())
    except LeadServiceKeyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _service_response(service, org)


@router.put("/services/{service_id}")
async def update_lead_service(
    service_id: int, request: LeadServiceUpdateRequest, user: UserModel = Org
) -> LeadServiceResponse:
    org = _org(user)
    fields = request.model_dump(exclude_unset=True, exclude={"clear_workflow"})
    fields = {k: v for k, v in fields.items() if v is not None}
    if request.clear_workflow:
        fields["workflow_id"] = None
    await _check_workflow(fields.get("workflow_id"), org)
    try:
        service = await db_client.update_lead_service(service_id, org, **fields)
    except LeadServiceKeyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if service is None:
        raise HTTPException(status_code=404, detail="Service not found")
    return await _service_response(service, org)


@router.delete("/services/{service_id}")
async def delete_lead_service(
    service_id: int, user: UserModel = Org
) -> dict[str, bool]:
    if not await db_client.delete_lead_service(service_id, _org(user)):
        raise HTTPException(status_code=404, detail="Service not found")
    return {"deleted": True}


@router.post("/services/import-yaml")
async def import_lead_services_yaml(
    request: ServicesYamlImportRequest, user: UserModel = Org
) -> list[dict[str, Any]]:
    org = _org(user)
    for workflow_id in request.workflow_map.values():
        await _check_workflow(workflow_id, org)
    try:
        return await import_services_yaml(
            db_client, org, request.yaml_text, workflow_map=request.workflow_map
        )
    except ServicesYamlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/services/seed")
async def seed_lead_services(user: UserModel = Org) -> list[dict[str, Any]]:
    """Add the standard services (Draftliner, Paradise Estimating, Growth
    Engine) that are missing. Existing services are left as they are."""
    try:
        return await seed_standard_services(db_client, _org(user))
    except (ServicesYamlError, LeadServiceKeyConflictError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/services/{service_id}/create-agent")
async def create_lead_service_agent(
    service_id: int, user: UserModel = Org
) -> LeadServiceResponse:
    """Build a calling agent for this service from the Built to Close
    templates, link it and turn the service on. Review the agent's voice and
    models in Agents before calling real leads."""
    org = _org(user)
    service = await db_client.get_lead_service(service_id, org)
    if service is None:
        raise HTTPException(status_code=404, detail="Service not found")
    settings = await load_settings(db_client, org)
    try:
        _workflow, updated = await create_service_agent(
            db_client, org, service, user.id, settings
        )
    except AgentTemplateError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return await _service_response(updated, org)


# ---------------------------------------------------------------------- runs


def _run_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.post("/runs/streamer")
async def start_lead_streamer_run(
    request: StreamerRunRequest, user: UserModel = Org
) -> dict[str, Any]:
    """Pull batches from the lead streamer and call the qualified leads."""
    try:
        await start_streamer_run(
            db_client,
            _org(user),
            user.id,
            batches=request.batches,
            batch_size=request.batch_size,
            score_only=request.score_only,
            retry_failed_calls=request.retry_failed_calls,
        )
    except LeadRunError as exc:
        raise _run_error(exc) from exc
    return {"started": True}


@router.post("/runs/upload")
async def start_lead_upload_run(
    file: UploadFile = File(...),
    score_only: bool = Form(False),
    retry_failed_calls: bool = Form(False),
    label: str | None = Form(None),
    user: UserModel = Org,
) -> LeadBatchResponse:
    """Upload an .xlsx / .csv / .json lead list and process it."""
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    try:
        batch = await start_upload_run(
            db_client,
            _org(user),
            user.id,
            file.filename or "",
            data,
            score_only=score_only,
            retry_failed_calls=retry_failed_calls,
            label=label,
        )
    except (LeadUploadError, LeadRunError) as exc:
        raise _run_error(exc) from exc
    return await _batch_response(batch)


@router.post("/runs/leads")
async def start_lead_list_run(
    request: LeadsRunRequest, user: UserModel = Org
) -> LeadBatchResponse:
    """Submit leads from other code (works with an API key)."""
    try:
        batch = await start_leads_run(
            db_client,
            _org(user),
            user.id,
            request.leads,
            source_type="api",
            label=request.label,
            score_only=request.score_only,
            retry_failed_calls=request.retry_failed_calls,
        )
    except LeadRunError as exc:
        raise _run_error(exc) from exc
    return await _batch_response(batch)


# ------------------------------------------------------------------- batches


async def _batch_response(batch, *, with_campaigns: bool = False) -> LeadBatchResponse:
    data = LeadBatchResponse.model_validate(batch)
    if with_campaigns:
        rows = await db_client.list_lead_batch_campaigns(
            batch.id, batch.organization_id
        )
        data = data.model_copy(
            update={
                "campaigns": [
                    LeadBatchCampaignResponse(
                        campaign_id=c.id,
                        name=c.name,
                        state=c.state,
                        lead_service_id=link.lead_service_id,
                        total_queued=link.total_queued,
                    )
                    for link, c in rows
                ]
            }
        )
    return data


async def _get_batch(batch_id: int, user: UserModel):
    batch = await db_client.get_lead_batch(batch_id, _org(user))
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return batch


@router.get("/batches")
async def list_lead_batches(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: UserModel = Org,
) -> LeadBatchListResponse:
    batches, total = await db_client.list_lead_batches(
        _org(user), limit=limit, offset=offset
    )
    return LeadBatchListResponse(
        batches=[await _batch_response(b) for b in batches], total=total
    )


@router.get("/batches/{batch_id}")
async def get_lead_batch(batch_id: int, user: UserModel = Org) -> LeadBatchResponse:
    return await _batch_response(await _get_batch(batch_id, user), with_campaigns=True)


@router.post("/batches/{batch_id}/start")
async def start_lead_batch(
    batch_id: int,
    score_only: bool | None = Query(None),
    user: UserModel = Org,
) -> LeadBatchResponse:
    """Start a saved, imported, interrupted or failed batch (unfinished leads only)."""
    batch = await _get_batch(batch_id, user)
    try:
        updated = await start_waiting_batch(db_client, batch, score_only=score_only)
    except LeadRunError as exc:
        raise _run_error(exc) from exc
    return await _batch_response(updated, with_campaigns=True)


@router.post("/batches/{batch_id}/stop")
async def stop_lead_batch(batch_id: int, user: UserModel = Org) -> LeadBatchResponse:
    batch = await _get_batch(batch_id, user)
    updated = await stop_batch(db_client, batch)
    return await _batch_response(updated, with_campaigns=True)


@router.post("/batches/{batch_id}/rerun-errors")
async def rerun_lead_batch_errors(
    batch_id: int, user: UserModel = Org
) -> dict[str, int]:
    batch = await _get_batch(batch_id, user)
    if batch.status in ("verifying", "scoring", "dispatching") and batch.lease_until:
        raise HTTPException(status_code=409, detail="The batch is being processed")
    return {"requeued": await rerun_decision_errors(db_client, batch)}


# --------------------------------------------------------------------- leads


@router.get("/summary")
async def get_lead_pipeline_summary(
    batch_id: int | None = None, user: UserModel = Org
) -> LeadPipelineSummaryResponse:
    org = _org(user)
    counts = await db_client.get_lead_pipeline_counts(org, batch_id=batch_id)
    services = await db_client.get_lead_service_counts(org, batch_id=batch_id)
    active = await db_client.list_active_lead_batches(org)
    return LeadPipelineSummaryResponse(
        counts=counts,
        services=services,
        active_batches=[await _batch_response(b) for b in active],
    )


@router.get("/leads")
async def list_lead_items(
    batch_id: int | None = None,
    view: str | None = None,
    service_id: int | None = None,
    search: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: UserModel = Org,
) -> LeadItemListResponse:
    items, total = await db_client.search_lead_items(
        _org(user),
        batch_id=batch_id,
        view=view,
        service_id=service_id,
        search=search,
        limit=limit,
        offset=offset,
    )
    return LeadItemListResponse(
        leads=[LeadItemSummary.model_validate(i) for i in items], total=total
    )


@router.get("/leads/{item_id}")
async def get_lead_item(item_id: int, user: UserModel = Org) -> LeadItemDetail:
    org = _org(user)
    item = await db_client.get_lead_item(item_id, org)
    if item is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    detail = LeadItemDetail.model_validate(item)
    if item.campaign_id:
        campaign = await db_client.get_campaign(item.campaign_id, org)
        if campaign is not None:
            detail = detail.model_copy(
                update={
                    "campaign_name": campaign.name,
                    "workflow_id": campaign.workflow_id,
                }
            )
    return detail


@router.get("/export")
async def export_lead_items(
    kind: ExportKind = "results",
    format: ExportFormat = "xlsx",
    batch_id: int | None = None,
    view: str | None = None,
    service_id: int | None = None,
    search: str | None = Query(None, max_length=200),
    user: UserModel = Org,
):
    """Download leads as Excel or CSV (what dograh_caller kept in call_results.xlsx
    and transferred_calls.xlsx)."""
    org = _org(user)
    if kind == "transferred":
        view = "transferred"
        header, to_row = exporter.TRANSFER_COLUMNS, exporter.transfer_row
    else:
        header, to_row = exporter.RESULT_COLUMNS, exporter.result_row
    items = db_client.iter_lead_items_for_export(
        org, batch_id=batch_id, view=view, service_id=service_id, search=search
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    name = f"lead_pipeline_{kind}_{stamp}"
    if format == "csv":

        async def rows():
            async for item in items:
                yield to_row(item)

        return StreamingResponse(
            exporter.stream_csv(header, rows()),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
        )
    collected = [to_row(item) async for item in items]
    if len(collected) > 200_000:
        logger.warning(f"Large lead export for org {org}: {len(collected)} rows")
    content = exporter.build_xlsx(header, collected, sheet=kind)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'},
    )


# ----------------------------------------------------------------- dashboard
# The Lead Pipeline page is dograh_caller's own dashboard UI. These endpoints
# return the same JSON its old server returned (/api/summary, /api/leads, ...),
# built from Dograh's database.


class DashboardRunnerStart(BaseModel):
    batch_size: int = Field(default=300, ge=1, le=1000)
    num_batches: int = Field(default=1, ge=1, le=100)
    retry_failed_calls: bool = False
    score_only: bool = False


class DashboardBatchStart(BaseModel):
    score_only: bool | None = None


@router.post("/dashboard/batches/{batch_id}/start")
async def dashboard_batch_start(
    batch_id: int,
    request: DashboardBatchStart | None = None,
    user: UserModel = Org,
) -> dict[str, Any]:
    """Start a waiting/interrupted/failed batch from the dashboard UI."""
    batch = await _get_batch(batch_id, user)
    try:
        await start_waiting_batch(
            db_client,
            batch,
            score_only=request.score_only if request else None,
        )
    except LeadRunError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return (await load_dashboard(db_client, _org(user))).summary(str(batch_id))


@router.post("/dashboard/batches/{batch_id}/stop")
async def dashboard_batch_stop(batch_id: int, user: UserModel = Org) -> dict[str, Any]:
    """Stop one batch from the dashboard UI."""
    batch = await _get_batch(batch_id, user)
    await stop_batch(db_client, batch)
    return (await load_dashboard(db_client, _org(user))).summary(str(batch_id))


@router.post("/dashboard/batches/{batch_id}/rerun-errors")
async def dashboard_batch_rerun_errors(
    batch_id: int, user: UserModel = Org
) -> dict[str, Any]:
    """Requeue Gemini decision_error leads in a batch and return refreshed summary."""
    batch = await _get_batch(batch_id, user)
    if batch.status in ("verifying", "scoring", "dispatching") and batch.lease_until:
        raise HTTPException(status_code=409, detail="The batch is being processed")
    requeued = await rerun_decision_errors(db_client, batch)
    summary = (await load_dashboard(db_client, _org(user))).summary(str(batch_id))
    summary["requeued"] = requeued
    return summary


@router.get("/dashboard/summary")
async def dashboard_summary(
    batch_id: str | None = Query(None), user: UserModel = Org
) -> dict[str, Any]:
    data = await load_dashboard(db_client, _org(user))
    return data.summary(batch_id)


@router.get("/dashboard/batches")
async def dashboard_batches(user: UserModel = Org) -> dict[str, Any]:
    data = await load_dashboard(db_client, _org(user))
    batches = data.batch_list()
    active = data.runner.get("batch_id") if data.runner.get("active") else None
    return {
        "batches": batches,
        "active_batch_id": active,
        "latest_batch_id": batches[0]["batch_id"] if batches else None,
    }


@router.get("/dashboard/leads")
async def dashboard_leads(
    view: str = Query(...),
    service: str | None = Query(None),
    filter: str | None = Query(None),
    q: str | None = Query(None, max_length=200),
    sort: str = Query("lead_id"),
    order: str = Query("asc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    batch_id: str | None = Query(None),
    user: UserModel = Org,
) -> dict[str, Any]:
    data = await load_dashboard(db_client, _org(user))
    effective = data.resolve_batch(batch_id)
    views = DashboardViews(
        data.batch_rows(effective),
        services=data.views.services,
        threshold=data.views.threshold,
    )
    try:
        return views.get_leads(
            view=view,
            service=service,
            filter_val=filter,
            q=q,
            sort=sort,
            order=order,
            page=page,
            page_size=page_size,
            batch_id=effective,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/dashboard/leads/{lead_id}")
async def dashboard_lead_detail(lead_id: str, user: UserModel = Org) -> dict[str, Any]:
    data = await load_dashboard(db_client, _org(user))
    row = data.find_row(lead_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    is_local = bool(row.get("local_run"))
    audio: dict[str, str] = {}
    key = row.get("_media", {}).get("recording")
    if key:
        url = await dashboard_media_url(key, require_exists=not is_local)
        if url:
            audio["recording"] = url
    detail = data.views.get_lead_detail(row, audio)
    if detail.get("call") is not None:
        detail["call"]["workflow_id"] = row.get("workflow_id")
        detail["call"]["local_run"] = is_local
        t_key = row.get("_media", {}).get("transcript")
        if not is_local:
            has_local_transcript = bool(t_key) and await dashboard_media_exists(t_key)
            if not has_local_transcript:
                detail["call"]["transcript_available"] = False
            if (key and "recording" not in audio) or (
                t_key and not has_local_transcript
            ):
                detail["call"]["is_external_legacy"] = True
                if key:
                    detail["call"]["legacy_recording_ref"] = key
                if t_key:
                    detail["call"]["legacy_transcript_ref"] = t_key
    return detail


@router.get("/dashboard/leads/{lead_id}/transcript")
async def dashboard_lead_transcript(
    lead_id: str, user: UserModel = Org
) -> dict[str, Any]:
    data = await load_dashboard(db_client, _org(user))
    row = data.find_row(lead_id)
    key = (row or {}).get("_media", {}).get("transcript")
    if not key:
        raise HTTPException(status_code=404, detail="No transcript for this lead")
    if not row.get("local_run") and not await dashboard_media_exists(key):
        raise HTTPException(status_code=404, detail="No transcript for this lead")
    try:
        text = await dashboard_transcript_text(key)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="The transcript could not be loaded"
        ) from exc
    if text is None:
        raise HTTPException(status_code=404, detail="No transcript for this lead")
    return {"turns": parse_transcript(text)}


@router.get("/dashboard/runner")
async def dashboard_runner(user: UserModel = Org) -> dict[str, Any]:
    return (await load_dashboard(db_client, _org(user))).runner


@router.post("/dashboard/runner/start")
async def dashboard_runner_start(
    request: DashboardRunnerStart, user: UserModel = Org
) -> dict[str, Any]:
    try:
        await start_streamer_run(
            db_client,
            _org(user),
            user.id,
            batches=request.num_batches,
            batch_size=request.batch_size,
            score_only=request.score_only,
            retry_failed_calls=request.retry_failed_calls,
        )
    except LeadRunError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return (await load_dashboard(db_client, _org(user))).runner


@router.post("/dashboard/runner/stop")
async def dashboard_runner_stop(user: UserModel = Org) -> dict[str, Any]:
    org = _org(user)
    for batch in await db_client.list_active_lead_batches(org):
        await stop_batch(db_client, batch)
    await set_runner_state(
        db_client,
        org,
        state="stopped",
        message="Stopped. Calls already on the line finish; nothing new is dialed.",
        finished_at=datetime.now(UTC).isoformat(),
    )
    return (await load_dashboard(db_client, org)).runner
