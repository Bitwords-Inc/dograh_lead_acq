"""Import dograh_caller's saved state into the Lead Pipeline tables.

Reads, for each caller output folder:
  - pipeline_tracker.xlsx (+ pipeline_tracker_archive.xlsx if present)
  - call_results.xlsx (only to make the "already called" protection a union)
  - pulled_batches/*.pending.json / *.done.json (+ *.progress.json)
and stand-alone lead sheets (.xlsx/.csv/.json) given separately.

Rules (each one protects against calling a business twice):
  - A number blocks redial if the tracker OR call_results says it was reached,
    timed out, or was dialed with an outcome that isn't "nobody reached".
  - A lead with any call activity is imported as a finished call, never as a
    lead that can be resumed, even if the tracker says "interrupted".
  - Each pulled batch file becomes one batch. Leads in a .pending.json that the
    tracker never saw are added as new, unprocessed leads; the batch is saved
    as ``waiting`` so nothing runs until someone starts it.
  - Stand-alone lead sheets become ``waiting`` batches too: stored, not scored,
    not called.
  - Re-running is safe: a batch whose key already exists is skipped.
  - Lead ids are namespaced per folder ("dc:L000001") because two folders
    reuse L000001.. for different leads.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from api.services.lead_pipeline.ingestion import (
    build_item,
    business_name,
    clean_lead,
    parse_upload,
)
from api.services.lead_pipeline.outcome import legacy_row_blocks_number
from api.services.lead_pipeline.settings import DEFAULT_NOT_REACHED

FINAL_STAGES = {
    "number_rejected",
    "non_qualified",
    "decision_error",
    "not_sent",
    "scored_qualified",
    "call_finished",
    "interrupted",
}


@dataclass
class ImportReport:
    batches_created: list[str] = field(default_factory=list)
    batches_skipped: list[str] = field(default_factory=list)
    items: int = 0
    unseen_pending_leads: int = 0
    blocked_numbers: set[str] = field(default_factory=set)
    linked_runs: int = 0
    legacy_runs: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "batches_created": self.batches_created,
            "batches_skipped": self.batches_skipped,
            "items": self.items,
            "unseen_pending_leads": self.unseen_pending_leads,
            "blocked_numbers": len(self.blocked_numbers),
            "linked_runs": self.linked_runs,
            "legacy_runs": self.legacy_runs,
            "notes": self.notes,
        }


# --------------------------------------------------------------------- reading


def read_sheet(path: Path) -> list[dict[str, Any]]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb["leads"] if "leads" in wb.sheetnames else wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        header = [str(h) if h is not None else "" for h in (next(rows, None) or [])]
        return [
            dict(zip(header, r)) for r in rows if r and any(v is not None for v in r)
        ]
    finally:
        wb.close()


def join_lead_json(row: dict[str, Any]) -> dict[str, Any]:
    """lead_json + lead_json_2.. were one JSON string split across cells."""
    parts = [str(row.get("lead_json") or "")]
    n = 2
    while f"lead_json_{n}" in row:
        parts.append(str(row.get(f"lead_json_{n}") or ""))
        n += 1
    text = "".join(parts).strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def parse_time(value: Any, zone: ZoneInfo) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    return dt.astimezone(UTC)


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    f = _num(value)
    return int(f) if f is not None else None


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "1", "yes")


def _tags(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    text = str(value or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(v) for v in parsed]
        except ValueError:
            pass
    return [t.strip() for t in text.split(",") if t.strip()]


def _scores(value: Any) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []


def batch_files(folder: Path) -> list[tuple[str, str, dict[str, Any]]]:
    """[(batch_stem, kind, data)] for pulled batch files; kind is pending/done."""
    out = []
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.json")):
        m = re.match(r"^(?P<stem>.+)\.(?P<kind>pending|done)\.json$", path.name)
        if not m:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("leads"), list):
            out.append((m.group("stem"), m.group("kind"), data))
    return out


def results_blocks(
    results: list[dict[str, Any]], not_reached: Iterable[str]
) -> set[str]:
    """Pipeline lead ids whose number call_results.xlsx says must stay blocked."""
    blocked = set()
    for row in results:
        lid = row.get("pipeline_lead_id")
        if not lid:
            continue
        if legacy_row_blocks_number(
            row.get("phone_e164"),
            row.get("status"),
            row.get("dograh_run_id"),
            row.get("call_disposition"),
            not_reached,
        ):
            blocked.add(str(lid))
    return blocked


# --------------------------------------------------------------- tracker rows


def tracker_item(
    row: dict[str, Any],
    namespace: str,
    zone: ZoneInfo,
    services_by_key: dict[str, Any],
    blocked_by_results: set[str],
    local_runs: set[int],
    report: ImportReport,
    not_reached: Iterable[str],
) -> dict[str, Any]:
    lead = join_lead_json(row)
    lead_id = str(row.get("lead_id") or "").strip()
    run_id = _int(row.get("dograh_run_id"))
    call_status = (row.get("call_status") or None) or None
    stage = str(row.get("stage") or "").strip() or "interrupted"
    status = row.get("status") or None
    had_call = run_id is not None or call_status in (
        "called",
        "call_failed",
        "call_timeout",
    )

    blocks = legacy_row_blocks_number(
        row.get("phone_e164"),
        call_status,
        run_id,
        row.get("call_disposition"),
        not_reached,
    ) or (lead_id in blocked_by_results and bool(row.get("phone_e164")))
    if had_call:
        # Never resumable: a resumed lead could be dialed again.
        stage = "call_finished"
        if not call_status:
            call_status = "call_timeout" if blocks else "call_failed"
        status = call_status
    if blocks:
        report.blocked_numbers.add(str(row.get("phone_e164")))

    assigned = services_by_key.get(str(row.get("assigned_service_id") or ""))
    best = services_by_key.get(str(row.get("best_service_id") or ""))
    item: dict[str, Any] = {
        "lead_ref": f"leg_{namespace}_{lead_id}"[:64],
        "legacy_lead_id": f"{namespace}:{lead_id}"[:64],
        "source_key": str(row.get("source_key") or "")[:128]
        or f"legacy:{namespace}:{lead_id}",
        "source_lead_id": (
            str(row["source_lead_id"])[:255] if row.get("source_lead_id") else None
        ),
        "source_label": f"dograh_caller ({namespace})",
        "times_processed": _int(row.get("times_processed")) or 1,
        "business": (row.get("business") or business_name(lead) or None),
        "stage": stage,
        "status": status,
        "status_detail": row.get("status_detail") or None,
        "is_final": stage in FINAL_STAGES,
        "received_at": parse_time(row.get("received_at"), zone),
        "verified_at": parse_time(row.get("verified_at"), zone),
        "decided_at": parse_time(row.get("decided_at"), zone),
        "queued_at": parse_time(row.get("queued_at"), zone),
        "call_started_at": parse_time(row.get("call_started_at"), zone),
        "finished_at": parse_time(row.get("finished_at"), zone),
        "phone_raw": row.get("phone_raw") or None,
        "phone_e164": row.get("phone_e164") or None,
        "phone_location": row.get("phone_location") or None,
        "phone_timezone": row.get("phone_timezone") or None,
        "verification_result": row.get("verification_result") or None,
        "verification_reason": row.get("verification_reason") or None,
        "blocks_redial": bool(blocks),
        "decision_result": row.get("decision_result") or None,
        "assigned_service_id": assigned.id if assigned else None,
        "assigned_service_name": row.get("assigned_service") or None,
        "best_service_id": best.id if best else None,
        "best_service_name": row.get("best_service") or None,
        "best_probability": _num(row.get("best_probability")),
        "threshold_used": _num(row.get("threshold_used")),
        "decision_model": row.get("decision_model") or None,
        "decision_summary": row.get("decision_summary") or None,
        "decision_verdict": row.get("decision_verdict") or None,
        "service_scores": _scores(row.get("service_scores_json")),
        "call_attempts": _int(row.get("call_attempts")) or (1 if run_id else 0),
        "call_status": call_status,
        "call_disposition": row.get("call_disposition") or None,
        "call_duration_s": _num(row.get("call_duration_s")),
        "call_tags": _tags(row.get("call_tags")),
        "call_transferred": _bool(row.get("call_transferred")),
        "raw_payload": lead,
    }
    if item["call_transferred"]:
        item["transferred_at"] = item["finished_at"]
    if run_id is not None and run_id in local_runs:
        item["workflow_run_id"] = run_id
        item["campaign_id"] = _int(row.get("campaign_id"))
        report.linked_runs += 1
    elif had_call:
        item["legacy_call"] = {
            "run_id": run_id,
            "campaign_id": _int(row.get("campaign_id")),
            "campaign_name": row.get("campaign_name"),
            "agent_id": _int(row.get("agent_id")),
            "agent_name": row.get("agent_name"),
            "transcript_url": row.get("transcript_url"),
            "recording_url": row.get("recording_url"),
        }
        report.legacy_runs += 1
    return {k: v for k, v in item.items() if v is not None}


# --------------------------------------------------------------------- import


async def import_caller_folder(
    db,
    organization_id: int,
    folder: Path,
    namespace: str,
    *,
    zone: ZoneInfo = ZoneInfo("UTC"),
    dry_run: bool = False,
    report: ImportReport | None = None,
    not_reached: Iterable[str] = DEFAULT_NOT_REACHED,
) -> ImportReport:
    """Import one dograh_caller output folder (tracker, results, pulled batches)."""
    report = report or ImportReport()
    not_reached = list(not_reached)
    tracker_rows: list[dict[str, Any]] = []
    for name in ("pipeline_tracker.xlsx", "pipeline_tracker_archive.xlsx"):
        path = folder / name
        if path.is_file():
            tracker_rows.extend(read_sheet(path))
    results_path = folder / "call_results.xlsx"
    results = read_sheet(results_path) if results_path.is_file() else []
    blocked_by_results = results_blocks(results, not_reached)
    files = batch_files(folder / "pulled_batches")

    services = await db.list_lead_services(organization_id)
    services_by_key = {s.service_key: s for s in services}
    run_ids = [_int(r.get("dograh_run_id")) for r in tracker_rows]
    local_runs = await db.get_workflow_run_ids_in_org(
        organization_id, [r for r in run_ids if r is not None]
    )

    # The newest tracker row per source lead id
    by_source: dict[str, dict[str, Any]] = {}
    for row in tracker_rows:
        sid = str(row.get("source_lead_id") or "").strip()
        if sid:
            by_source[sid] = row
    used_rows: set[int] = set()

    async def save_batch(key, label, kind, items, meta):
        if await db.get_lead_batch_by_key(organization_id, key):
            report.batches_skipped.append(key)
            return
        report.items += len(items)
        if dry_run:
            report.batches_created.append(key)
            return
        unfinished = any(not i.get("is_final") for i in items)
        await db.create_lead_batch_with_items(
            organization_id,
            {
                "batch_key": key,
                "label": label,
                "source_type": "legacy_import",
                "status": "waiting" if unfinished else "completed",
                "is_legacy": True,
                "settings_snapshot": {},
                "source_meta": meta,
                "finished_at": None if unfinished else datetime.now(UTC),
            },
            items,
        )
        report.batches_created.append(key)

    for stem, kind, data in files:
        items = []
        for lead in data["leads"]:
            if not isinstance(lead, dict):
                continue
            sid = str(lead.get("lead_id") or "").strip()
            row = by_source.get(sid) if sid else None
            if row is not None:
                used_rows.add(id(row))
                items.append(
                    tracker_item(
                        row,
                        namespace,
                        zone,
                        services_by_key,
                        blocked_by_results,
                        local_runs,
                        report,
                        not_reached,
                    )
                )
            else:
                item = build_item(lead, f"dograh_caller ({namespace})")
                item["lead_ref"] = f"leg_{namespace}_{stem[-12:]}_{len(items)}"[:64]
                items.append(item)
                report.unseen_pending_leads += 1
        meta = {k: v for k, v in data.items() if k != "leads"}
        meta.update({"legacy_file": f"{stem}.{kind}.json", "legacy_folder": namespace})
        await save_batch(
            f"legacy_{namespace}_{stem}"[:128],
            f"Imported {stem} ({kind})",
            kind,
            items,
            meta,
        )

    leftovers = [r for r in tracker_rows if id(r) not in used_rows]
    if leftovers:
        items = [
            tracker_item(
                r,
                namespace,
                zone,
                services_by_key,
                blocked_by_results,
                local_runs,
                report,
                not_reached,
            )
            for r in leftovers
        ]
        await save_batch(
            f"legacy_{namespace}_tracker_only",
            "Imported tracker rows without a batch file",
            "tracker",
            items,
            {"legacy_folder": namespace},
        )
        report.notes.append(f"{len(leftovers)} tracker row(s) had no batch file")
    return report


async def import_lead_sheet(
    db,
    organization_id: int,
    path: Path,
    *,
    dry_run: bool = False,
    report: ImportReport | None = None,
) -> ImportReport:
    """Store a stand-alone lead list as a ``waiting`` batch (not scored, not called)."""
    report = report or ImportReport()
    key = f"legacy_sheet_{re.sub(r'[^A-Za-z0-9]+', '_', path.stem)}"[:128]
    if await db.get_lead_batch_by_key(organization_id, key):
        report.batches_skipped.append(key)
        return report
    source_type, leads = parse_upload(path.name, path.read_bytes())
    report.items += len(leads)
    report.batches_created.append(key)
    if dry_run:
        return report
    items = [build_item(clean_lead(lead), path.name) for lead in leads]
    await db.create_lead_batch_with_items(
        organization_id,
        {
            "batch_key": key,
            "label": f"Imported sheet {path.name}",
            "source_type": source_type,
            "status": "waiting",
            "is_legacy": True,
            "settings_snapshot": {},
            "source_meta": {"filename": path.name, "size": os.path.getsize(path)},
        },
        items,
    )
    return report
