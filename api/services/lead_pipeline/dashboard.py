"""Data for the Lead Pipeline dashboard (dograh_caller's dashboard UI).

Loads the organization's leads from the database, turns them into the rows
the ported view code expects (dashboard_views.py) and adds the batch list and
the "runner" status the UI's Start / Stop controls use.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from api.enums import OrganizationConfigurationKey
from api.services.lead_pipeline.dashboard_views import (
    ALL_BATCHES_ID,
    DashboardViews,
    item_to_row,
    parse_lead_display_id,
)
from api.services.lead_pipeline.settings import load_settings

ACTIVE_STATUSES = ("ingested", "verifying", "scoring", "dispatching", "dialing")
RUNNER_KEY = OrganizationConfigurationKey.LEAD_PIPELINE_RUNNER.value
# A streamer run with no visible progress for this long is shown as finished.
RUNNER_IDLE_SECONDS = 20 * 60


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


async def set_runner_state(db, organization_id: int, **fields: Any) -> dict[str, Any]:
    """Record the streamer run's state (shown by the dashboard's runner strip)."""
    current = (
        await db.get_configuration_value(organization_id, RUNNER_KEY, default=None)
        or {}
    )
    current = {**current, **fields, "updated_at": _now_iso()}
    await db.upsert_configuration(organization_id, RUNNER_KEY, current)
    return current


def _batch_label(batch: Any) -> str:
    """Short names for the batch dropdown and headline: 'Batch #6 · imported'."""
    kind = {
        "lead_streamer": "",
        "legacy_import": "imported",
        "xlsx_upload": "Excel upload",
        "csv_upload": "CSV upload",
        "json_upload": "JSON upload",
        "api": "API",
        "call_retry": "retry",
        "decision_retry": "retry",
    }.get(batch.source_type, "")
    if batch.is_legacy and batch.source_type != "legacy_import":
        kind = "imported sheet"
    label = f"Batch #{batch.id}" + (f" · {kind}" if kind else "")
    if batch.status == "waiting":
        label += " · not started"
    return label


def _batch_info(batch: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    started = min(
        (r["received_at"] for r in rows if r.get("received_at")), default=None
    )
    updated = max((r["updated_at"] for r in rows if r.get("updated_at")), default=None)
    decision_errors = sum(1 for r in rows if r.get("stage") == "decision_error")
    in_progress = sum(
        1
        for r in rows
        if r.get("stage")
        in ("incoming", "awaiting_decision", "qualified_waiting", "calling")
    )
    unfinished = in_progress + sum(1 for r in rows if r.get("stage") == "interrupted")
    if not rows and batch.status in ("waiting", "interrupted", "failed"):
        unfinished = int(batch.total_leads or 0)
    is_active = batch.status in ACTIVE_STATUSES
    return {
        "batch_id": str(batch.id),
        "label": _batch_label(batch),
        "status": batch.status,
        "source_type": batch.source_type,
        "score_only": bool(batch.score_only),
        "started_at": started
        or (batch.created_at.isoformat() if batch.created_at else None),
        "updated_at": updated,
        "total_leads": len(rows) or batch.total_leads,
        "qualified": sum(1 for r in rows if r.get("decision_result") == "qualified"),
        "called": sum(
            1
            for r in rows
            if r.get("stage") == "call_finished" and r.get("call_status") == "called"
        ),
        "transferred": sum(1 for r in rows if r.get("call_transferred")),
        "in_progress": in_progress,
        "unfinished_leads": unfinished,
        "decision_errors": decision_errors,
        "last_error": batch.last_error,
        "can_start": (
            batch.status in ("waiting", "interrupted", "failed") and unfinished > 0
        ),
        "can_rerun_errors": decision_errors > 0 and not is_active,
        "is_legacy": bool(batch.is_legacy),
        "is_active": is_active,
    }


class DashboardData:
    """Everything one dashboard request needs, loaded once."""

    def __init__(self, rows, batches, views, settings, runner):
        self.rows: list[dict[str, Any]] = rows
        self.batches = batches
        self.views: DashboardViews = views
        self.settings = settings
        self.runner: dict[str, Any] = runner

    def batch_rows(self, batch_id: str | None) -> list[dict[str, Any]]:
        if not batch_id or batch_id == ALL_BATCHES_ID:
            return self.rows
        return [r for r in self.rows if r["batch_id"] == batch_id]

    def resolve_batch(self, requested: str | None) -> str | None:
        """Requested batch; else the running batch; else the newest batch that has
        started (saved, not-started batches are never opened by default)."""
        if requested:
            return requested.strip()
        if self.runner.get("active") and self.runner.get("batch_id"):
            return str(self.runner["batch_id"])
        for batch in self.batches:
            if batch.status != "waiting":
                return str(batch.id)
        return ALL_BATCHES_ID if self.batches else None

    def batch_list(self) -> list[dict[str, Any]]:
        by_batch: dict[str, list[dict[str, Any]]] = {}
        for r in self.rows:
            by_batch.setdefault(r["batch_id"], []).append(r)
        started = [b for b in self.batches if b.status != "waiting"]
        waiting = [b for b in self.batches if b.status == "waiting"]
        return [_batch_info(b, by_batch.get(str(b.id), [])) for b in started + waiting]

    def summary(self, requested: str | None) -> dict[str, Any]:
        effective = self.resolve_batch(requested)
        out = self.views.build_summary(tuple(self.batch_rows(effective)))
        out["selected_batch_id"] = effective
        out["batches"] = self.batch_list()
        out["runner"] = self.runner
        return out

    def find_row(self, lead_id: str) -> dict[str, Any] | None:
        item_id = parse_lead_display_id(lead_id)
        return next((r for r in self.rows if r["_item_id"] == item_id), None)


async def runner_status(
    db,
    organization_id: int,
    batches: list[Any],
    settings,
    *,
    items: list[Any] | None = None,
) -> dict[str, Any]:
    record = (
        await db.get_configuration_value(organization_id, RUNNER_KEY, default=None)
        or {}
    )
    active = [
        b
        for b in batches
        if b.status in ACTIVE_STATUSES and b.source_type == "lead_streamer"
    ]
    state = record.get("state") or "idle"
    updated = record.get("updated_at")
    age = None
    if updated:
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(updated)).total_seconds()
        except ValueError:
            age = None
    if active:
        state = "stopping" if any(b.cancel_requested for b in active) else "running"
    elif state == "running" and (age is None or age > RUNNER_IDLE_SECONDS):
        state = "completed"
    current = active[0] if active else None
    total_batches = int(record.get("total_batches") or 1)
    current_batch = int(record.get("current_batch") or (1 if state == "running" else 0))
    batches_completed = int(record.get("batches_completed") or 0)
    leads_fetched = int(record.get("leads_fetched") or 0)

    unfinished_by_batch: dict[int, int] = {}
    if items is not None:
        for item in items:
            if (
                not getattr(item, "is_final", False)
                or getattr(item, "stage", None) == "interrupted"
            ):
                unfinished_by_batch[item.batch_id] = (
                    unfinished_by_batch.get(item.batch_id, 0) + 1
                )
    pending = [b for b in batches if b.status in ("waiting", "interrupted", "failed")]
    pending_batches = 0
    pending_leads = 0
    for b in pending:
        left = (
            unfinished_by_batch.get(b.id, 0)
            if items is not None
            else int(b.total_leads or 0)
        )
        if left > 0:
            pending_batches += 1
            pending_leads += left

    return {
        "state": state,
        "active": state in ("running", "stopping"),
        "batch_id": str(current.id)
        if current
        else (str(record["batch_id"]) if record.get("batch_id") else None),
        "batch_size": int(record.get("batch_size") or settings.lead_batch_size),
        "total_batches": total_batches,
        "current_batch": current_batch,
        "batches_completed": batches_completed
        if state != "completed"
        else max(batches_completed, current_batch),
        "leads_fetched": leads_fetched,
        "leads_processed": int(record.get("leads_processed") or 0),
        "current_batch_leads": current.total_leads if current else 0,
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "message": record.get("message") or "",
        "error": record.get("error"),
        "source_url": settings.lead_source_url,
        "retry_failed_calls": bool(record.get("retry_failed_calls")),
        "pending_batches": pending_batches,
        "pending_leads": pending_leads,
    }


async def load_dashboard(db, organization_id: int) -> DashboardData:
    settings = await load_settings(db, organization_id)
    services = await db.list_lead_services(organization_id)
    services_by_id = {s.id: s for s in services}
    items = await db.list_lead_items_for_dashboard(organization_id)
    runs = await db.get_lead_dashboard_runs(
        organization_id, [i.workflow_run_id for i in items if i.workflow_run_id]
    )
    campaigns = await db.get_lead_dashboard_campaigns(
        organization_id, [i.campaign_id for i in items if i.campaign_id]
    )
    rows = [item_to_row(i, services_by_id, runs, campaigns) for i in items]
    batches, _ = await db.list_lead_batches(organization_id, limit=200)
    runner = await runner_status(db, organization_id, batches, settings, items=items)
    views = DashboardViews(
        rows,
        services=[{"id": s.service_key, "name": s.name} for s in services if s.enabled],
        threshold=settings.interest_threshold,
    )
    return DashboardData(rows, batches, views, settings, runner)


def _is_external_url(storage_key: str) -> bool:
    return storage_key.strip().lower().startswith(("http://", "https://"))


async def media_exists(storage_key: str) -> bool:
    """True when ``storage_key`` is a local object-storage key that exists."""
    from api.services.storage import storage_fs

    if not storage_key or _is_external_url(storage_key):
        return False
    try:
        return (await storage_fs.aget_file_metadata(storage_key)) is not None
    except Exception:  # noqa: BLE001 - treat inaccessible storage as missing
        return False


async def media_url(storage_key: str, *, require_exists: bool = False) -> str | None:
    """A short-lived link the browser can play directly."""
    from api.services.storage import storage_fs

    if not storage_key or _is_external_url(storage_key):
        return None
    if require_exists and not await media_exists(storage_key):
        return None
    try:
        return await storage_fs.aget_signed_url(storage_key, expiration=3600)
    except Exception:  # noqa: BLE001 - no recording is better than a broken page
        return None


async def transcript_text(storage_key: str) -> str | None:
    import httpx

    from api.services.storage import storage_fs

    if not storage_key or _is_external_url(storage_key):
        return None
    url = await storage_fs.aget_signed_url(
        storage_key, expiration=300, use_internal_endpoint=True
    )
    if not url:
        return None
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(url)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.text[:2_000_000]
