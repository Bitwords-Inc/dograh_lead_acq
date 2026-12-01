"""Views for the Lead Pipeline dashboard (ported from dograh_caller's
dashboard/data.py).

The dashboard UI is dograh_caller's own (now inside Dograh's UI). It expects
the JSON shapes its old server produced from pipeline_tracker.xlsx; here the
same views are built from Dograh's own tables. Each lead_pipeline_items row
is turned into the tracker-row dict the original view code used, so the view
logic below is the original logic, unchanged in behaviour.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

ALL_BATCHES_ID = "all"
_LEAD_ID_NUM_RE = re.compile(r"^L(\d+)$")
_UNSAFE_SCHEME_RE = re.compile(
    r"^\s*(?:javascript\s*:|vbscript\s*:|data\s*:\s*[a-z]+/[a-z0-9.+-]+\s*[;,])",
    re.IGNORECASE,
)
_MISSING_VALUE_RE = re.compile(
    r"Missing value for (.+?)(?: \(used in|$)", re.IGNORECASE
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)token|secret|password|api[_-]?key|authorization|credential"
)

AUDIO_TRACKS = {"recording": "Full call"}

_SYSTEM_CONTEXT_KEYS = {
    "provider",
    "call_id",
    "nodes_visited",
    "call_disposition",
    "mapped_call_disposition",
    "call_tags",
    "external_pbx_transferred",
    "transfer_state",
    "agent_transfers",
    "extracted_variables",
}

_OUTCOME_LABELS = {
    "user_qualified": "Qualified on the call",
    "user_hangup": "Customer hung up",
    "user_idle_max_duration_exceeded": "Customer stopped responding",
    "user_speech": "Customer spoke",
    "transfer_call": "Transferred to your team",
    "call_transferred": "Transferred to your team",
    "voicemail": "Reached voicemail",
    "voicemail_detected": "Reached voicemail",
    "machine": "Reached voicemail",
    "no-answer": "No answer",
    "no_answer": "No answer",
    "busy": "Line busy",
    "failed": "Call failed",
    "end_call_tool": "Call completed",
    # Built to Close outcomes (agent_templates.CALL_DISPOSITIONS)
    "drawings_coming": "Drawings coming",
    "walkthrough_booked": "Walkthrough booked",
    "callback_set": "Callback set",
    "not_now": "Not now (call again in 30-45 days)",
    "do_not_call": "Asked not to be called",
    "wrong_number": "Wrong number",
}
_OUTCOME_FIELD_NAMES = ("call_disposition", "mapped_call_disposition", "call_tags")

_FIELD_LABELS = {
    "gathered_context": "Call Details",
    "extracted_variables": "Collected by Agent",
    "call_disposition": "Outcome",
    "mapped_call_disposition": "Mapped Outcome",
    "call_tags": "Tags",
    "nodes_visited": "Conversation Steps",
    "call_id": "Phone Call ID",
    "provider": "Phone Provider",
    "external_pbx_transferred": "Transferred by Phone System",
    "transfer_state": "Transfer State",
    "agent_transfers": "Agent Transfers",
    "annotations": "Notes",
    "created_at": "Started At",
    "id": "Run ID",
    "is_completed": "Completed",
    "mode": "Call Mode",
    "name": "Run Name",
    "workflow_id": "Agent ID",
}

PLAIN_ENGLISH_LABELS: dict[str, str] = {
    "ok": "Valid US number",
    "dropped_no_phone": "No phone number found",
    "dropped_fax_only": "Only a fax number was found",
    "dropped_invalid_number": "The phone number is not valid",
    "dropped_unreadable_number": "The phone number could not be read",
    "dropped_not_us": "The number is outside the allowed region",
    "dropped_special_number": "Special number type that cannot be called",
    "dropped_already_called": "This number was already called",
    "dropped_duplicate": "Duplicate of another lead in this run",
    "error": "The number could not be checked",
    "not_interested": "Non-Qualified",
    "decision_error": "Could not be assessed",
    "skipped_missing_data": "Not sent: required details are missing",
    "called": "Call completed",
    "call_failed": "Call failed",
    "call_timeout": "Call timed out",
    "scored_qualified": "Qualified (test run, not called)",
    "interrupted": "Run stopped before completion",
    "incoming": "Incoming",
    "awaiting_decision": "Awaiting decision",
    "qualified_waiting": "Waiting for campaign",
    "calling": "Calling",
    "queued": "Waiting to be dialed",
    "dialing": "Calling",
    "received": "Incoming",
    "verified": "Valid number",
    "qualified": "Qualified",
    "resumed": "Resumed",
}

_VALID_VIEWS = {
    "incoming",
    "number_verifier",
    "decision_maker",
    "non_qualified",
    "qualified",
    "calling_agent",
    "call_results",
    "transferred",
}


# ------------------------------------------------------------------ helpers


def plain_english_label(code: Any) -> str:
    text = str(code or "").strip()
    if not text:
        return ""
    head = text.split(" ", 1)[0]
    if head in PLAIN_ENGLISH_LABELS:
        return PLAIN_ENGLISH_LABELS[head]
    return head.replace("_", " ").capitalize()


def outcome_label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    key = text.lower()
    if key in _OUTCOME_LABELS:
        return _OUTCOME_LABELS[key]
    if "not_interested" in key or "not interested" in key:
        return "Declined on the call"
    if "interested" in key:
        return "Positive response on the call"
    return text.replace("_", " ").replace("-", " ").capitalize()


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "1", "yes")


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def row_outcome(row: dict[str, Any]) -> str:
    if _as_bool(row.get("call_transferred")):
        return _OUTCOME_LABELS["transfer_call"]
    return outcome_label(row.get("call_disposition"))


def outcome_list(value: Any) -> str:
    parts = value if isinstance(value, list) else str(value or "").split(",")
    labels: list[str] = []
    for part in parts:
        label = outcome_label(part)
        if label and label not in labels:
            labels.append(label)
    return ", ".join(labels)


def field_label(path: str) -> str:
    return " > ".join(
        _FIELD_LABELS.get(part) or part.replace("_", " ").strip().title()
        for part in path.split(" > ")
    )


def source_label(value: Any) -> str:
    return str(value or "").strip()


def friendly_detail(row: dict[str, Any]) -> str:
    stage = str(row.get("stage") or "")
    status = str(row.get("status") or "")
    if stage == "decision_error":
        return "The AI review could not be completed. This lead is saved and can be reviewed again."
    if stage == "not_sent":
        match = _MISSING_VALUE_RE.search(str(row.get("status_detail") or ""))
        if match:
            return f"Required details are missing: {match.group(1).replace('_', ' ')}."
        detail = str(row.get("status_detail") or "")
        return detail or "Required details are missing."
    if stage == "interrupted":
        return "The run stopped before this lead was finished."
    if status == "error":
        return "The phone number could not be checked."
    if status == "call_timeout":
        return "The final call result did not arrive in time."
    if status == "call_failed":
        if str(row.get("dograh_run_id") or "").strip():
            disposition = str(row.get("call_disposition") or "").strip()
            if disposition:
                return f"The call did not reach anyone ({outcome_label(disposition).lower()})."
            return "The call was attempted but did not complete."
        return "The call could not be started."
    return ""


def _sanitize_links(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _sanitize_links(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_links(v) for v in value]
    if isinstance(value, str) and _UNSAFE_SCHEME_RE.match(value):
        return ""
    return value


def _strip_sensitive(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_sensitive(v)
            for k, v in value.items()
            if not _SENSITIVE_KEY_RE.search(str(k))
        }
    if isinstance(value, list):
        return [_strip_sensitive(v) for v in value]
    return value


def _flatten_dict(data: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            key = f"{prefix} > {k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(_flatten_dict(v, key))
            elif isinstance(v, list):
                if all(not isinstance(item, (dict, list)) for item in v):
                    out[key] = ", ".join(
                        str(item) for item in v if item not in (None, "")
                    )
                else:
                    out[key] = json.dumps(v, ensure_ascii=False, default=str)
            else:
                out[key] = v
    return out


def _lead_num(lead_id: Any) -> int:
    m = _LEAD_ID_NUM_RE.match(str(lead_id or "").strip())
    return int(m.group(1)) if m else 0


def lead_display_id(item_id: int) -> str:
    return f"L{item_id:06d}"


def parse_lead_display_id(value: str) -> int | None:
    m = _LEAD_ID_NUM_RE.match(str(value or "").strip())
    return int(m.group(1)) if m else None


def _format_duration(seconds: Any) -> str:
    val = _as_float(seconds)
    if val is None:
        return ""
    mins, secs = divmod(round(val), 60)
    return f"{mins}m {secs}s" if mins > 0 else f"{secs}s"


def _format_pct(prob: Any) -> str:
    val = _as_float(prob)
    return "" if val is None else f"{val:.0%}"


def _iso(value: Any) -> str:
    if value is None or value == "":
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


# --------------------------------------------------------------- row building


def item_to_row(
    item: Any,
    services_by_id: dict[int, Any],
    runs: dict[int, dict[str, Any]],
    campaigns: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """A lead_pipeline_items row as the tracker row the dashboard views expect."""
    assigned = (
        services_by_id.get(item.assigned_service_id)
        if item.assigned_service_id
        else None
    )
    best = services_by_id.get(item.best_service_id) if item.best_service_id else None
    legacy = item.legacy_call or {}
    campaign = campaigns.get(item.campaign_id or 0, {})
    run = runs.get(item.workflow_run_id or 0)

    dograh_clean: dict[str, Any] = {}
    media: dict[str, str] = {}
    if run:
        dograh_clean = _sanitize_links(
            _strip_sensitive(
                {
                    "id": run.get("id"),
                    "name": run.get("name"),
                    "mode": run.get("mode"),
                    "created_at": _iso(run.get("created_at")),
                    "is_completed": run.get("is_completed"),
                    "gathered_context": run.get("gathered_context") or {},
                }
            )
        )
        if run.get("transcript_url"):
            media["transcript"] = str(run["transcript_url"])
        if run.get("recording_url"):
            media["recording"] = str(run["recording_url"])
    elif legacy:
        # Fall back to legacy_call recordings/transcripts when there is no
        # workflow run (e.g. calls from dograh_caller or legacy imports).
        if legacy.get("recording_url"):
            media["recording"] = str(legacy["recording_url"])
        if legacy.get("transcript_url"):
            media["transcript"] = str(legacy["transcript_url"])

    tags = item.call_tags or []
    return {
        "lead_id": lead_display_id(item.id),
        "_item_id": item.id,
        "source_key": item.source_key,
        "source_lead_id": item.source_lead_id or "",
        "source_label": item.source_label or "",
        "batch_id": str(item.batch_id),
        "times_processed": item.times_processed,
        "business": item.business or "",
        "stage": item.stage,
        "status": item.status or "",
        "status_detail": item.status_detail or "",
        "updated_at": _iso(item.updated_at),
        "received_at": _iso(item.received_at),
        "verified_at": _iso(item.verified_at),
        "decided_at": _iso(item.decided_at),
        "queued_at": _iso(item.queued_at),
        "call_started_at": _iso(item.call_started_at),
        "finished_at": _iso(item.finished_at),
        "phone_raw": item.phone_raw or "",
        "phone_e164": item.phone_e164 or "",
        "phone_location": item.phone_location or "",
        "phone_timezone": item.phone_timezone or "",
        "verification_result": item.verification_result or "",
        "verification_reason": item.verification_reason or "",
        "decision_result": item.decision_result or "",
        "assigned_service_id": assigned.service_key if assigned else "",
        "assigned_service": item.assigned_service_name
        or (assigned.name if assigned else ""),
        "best_service_id": best.service_key if best else "",
        "best_service": item.best_service_name or (best.name if best else ""),
        "best_probability": item.best_probability,
        "threshold_used": item.threshold_used,
        "decision_model": item.decision_model or "",
        "decision_summary": item.decision_summary or "",
        "decision_verdict": item.decision_verdict or "",
        "call_reason": "",
        "agent_name": campaign.get("workflow_name") or legacy.get("agent_name") or "",
        "campaign_id": item.campaign_id or legacy.get("campaign_id") or "",
        "campaign_name": campaign.get("name") or legacy.get("campaign_name") or "",
        "workflow_id": campaign.get("workflow_id"),
        "dograh_run_id": item.workflow_run_id or legacy.get("run_id") or "",
        "local_run": bool(run),
        "call_attempts": item.call_attempts
        if (item.call_attempts or item.call_status)
        else "",
        "call_status": item.call_status or "",
        "call_disposition": item.call_disposition or "",
        "call_duration_s": item.call_duration_s,
        "call_tags": ", ".join(str(t) for t in tags)
        if isinstance(tags, list)
        else str(tags),
        "call_transferred": bool(item.call_transferred),
        "_lead_fields": _sanitize_links(item.raw_payload or {}),
        "_dograh_clean": dograh_clean,
        "_dograh_flat": _flatten_dict(dograh_clean),
        "_scores": [s for s in (item.service_scores or []) if isinstance(s, dict)],
        "_media": media,
        "_extracted": item.extracted_variables or {},
    }


# ---------------------------------------------------------------- the views


class DashboardViews:
    """The original view builder, over rows instead of an Excel snapshot."""

    def __init__(
        self,
        rows: Iterable[dict[str, Any]],
        *,
        services: list[dict[str, str]],
        threshold: float,
        refresh_seconds: int = 5,
    ):
        self.rows: tuple[dict[str, Any], ...] = tuple(rows)
        self.services = services
        self.threshold = threshold
        self.refresh_seconds = refresh_seconds

    # ------------------------------------------------------------ summary

    def build_summary(self, rows: tuple[dict[str, Any], ...]) -> dict[str, Any]:
        services = [dict(s) for s in self.services]
        seen = {s["id"] for s in services}
        for r in rows:
            sid = str(r.get("assigned_service_id") or "").strip()
            if sid and sid not in seen:
                services.append(
                    {"id": sid, "name": str(r.get("assigned_service") or sid)}
                )
                seen.add(sid)
        by_service: dict[str, int] = {s["id"]: 0 for s in services}

        v_passed = v_rejected = v_errors = v_waiting = 0
        q_total = nq_total = d_errors = d_waiting = 0
        ca_waiting = ca_calling = ca_not_sent = ca_not_called = ca_interrupted = 0
        cr_total = cr_called = cr_failed = cr_timeout = 0
        transferred_total = 0
        act_verifying = act_deciding = act_interrupted = 0
        active_threshold, best_decided_at, found_threshold = self.threshold, "", False
        data_as_of = ""

        for r in rows:
            vr = str(r.get("verification_result") or "").strip()
            if vr == "passed":
                v_passed += 1
            elif vr == "rejected":
                v_rejected += 1
            elif vr == "error":
                v_errors += 1
            else:
                v_waiting += 1

            dr = str(r.get("decision_result") or "").strip()
            stage = r.get("stage")
            if dr == "qualified":
                q_total += 1
                sid = str(r.get("assigned_service_id") or "").strip()
                if sid:
                    by_service[sid] = by_service.get(sid, 0) + 1
                if stage == "qualified_waiting":
                    ca_waiting += 1
                elif stage == "calling":
                    ca_calling += 1
                elif stage == "not_sent":
                    ca_not_sent += 1
                elif stage == "scored_qualified":
                    ca_not_called += 1
                elif stage == "interrupted":
                    ca_interrupted += 1
            elif dr == "non_qualified":
                nq_total += 1
            elif dr == "error":
                d_errors += 1
            elif vr == "passed":
                d_waiting += 1

            if stage == "incoming":
                act_verifying += 1
            elif stage == "awaiting_decision":
                act_deciding += 1
            elif stage == "call_finished":
                cr_total += 1
                cs = r.get("call_status")
                if cs == "called":
                    cr_called += 1
                elif cs == "call_failed":
                    cr_failed += 1
                elif cs == "call_timeout":
                    cr_timeout += 1
            if stage == "interrupted":
                act_interrupted += 1
            if _as_bool(r.get("call_transferred")):
                transferred_total += 1

            t = _as_float(r.get("threshold_used"))
            if t is not None:
                decided_at = str(r.get("decided_at") or "")
                if not found_threshold or decided_at > best_decided_at:
                    best_decided_at, active_threshold, found_threshold = (
                        decided_at,
                        t,
                        True,
                    )
            updated = str(r.get("updated_at") or "")
            data_as_of = max(data_as_of, updated)

        return {
            "tracker_found": bool(rows),
            "stale": False,
            "data_as_of": data_as_of or None,
            "refresh_seconds": self.refresh_seconds,
            "threshold": active_threshold,
            "demo": False,
            "services": services,
            "activity": {
                "verifying": act_verifying,
                "deciding": act_deciding,
                "queued": ca_waiting,
                "calling": ca_calling,
                "interrupted": act_interrupted,
            },
            "nodes": {
                "incoming": {"total": len(rows)},
                "number_verifier": {
                    "passed": v_passed,
                    "rejected": v_rejected,
                    "errors": v_errors,
                    "waiting": v_waiting,
                },
                "decision_maker": {
                    "reviewed": q_total + nq_total,
                    "errors": d_errors,
                    "waiting": d_waiting,
                },
                "non_qualified": {"total": nq_total},
                "qualified": {"total": q_total, "by_service": by_service},
                "calling_agent": {
                    "waiting": ca_waiting,
                    "calling": ca_calling,
                    "not_sent": ca_not_sent,
                    "not_called": ca_not_called,
                    "interrupted": ca_interrupted,
                },
                "call_results": {
                    "total": cr_total,
                    "called": cr_called,
                    "failed": cr_failed,
                    "timeout": cr_timeout,
                },
                "transferred": {"total": transferred_total},
            },
        }

    # -------------------------------------------------------------- leads

    def _view_spec(
        self, view: str, all_rows
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        if view == "incoming":
            return list(all_rows), [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "business", "label": "Name"},
                {"key": "phone", "label": "Phone"},
                {"key": "source_label", "label": "Source"},
                {"key": "received_at", "label": "Received At"},
            ]
        if view == "number_verifier":
            return list(all_rows), [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "business", "label": "Name"},
                {"key": "phone", "label": "Phone"},
                {"key": "verification_result_label", "label": "Result"},
                {"key": "verification_reason_label", "label": "Reason"},
            ]
        if view == "decision_maker":
            return [r for r in all_rows if r.get("verification_result") == "passed"], [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "business", "label": "Name"},
                {"key": "best_service", "label": "Best Match"},
                {"key": "best_probability_pct", "label": "Probability"},
                {"key": "decision_result_label", "label": "Result"},
            ]
        if view == "non_qualified":
            return [
                r for r in all_rows if r.get("decision_result") == "non_qualified"
            ], [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "decision_summary", "label": "Why It Was Not Qualified"},
            ]
        if view == "qualified":
            return [r for r in all_rows if r.get("decision_result") == "qualified"], [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "assigned_service", "label": "Qualified Service"},
                {"key": "decision_summary", "label": "Why It Qualified"},
            ]
        if view == "calling_agent":
            rows = [
                r
                for r in all_rows
                if r.get("decision_result") == "qualified"
                and r.get("stage")
                in (
                    "qualified_waiting",
                    "calling",
                    "not_sent",
                    "scored_qualified",
                    "interrupted",
                )
            ]
            return rows, [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "business", "label": "Name"},
                {"key": "assigned_service", "label": "Service"},
                {"key": "agent_name", "label": "Agent"},
                {"key": "campaign_name", "label": "Campaign"},
                {"key": "call_progress_label", "label": "Call Progress"},
            ]
        if view == "call_results":
            rows = [r for r in all_rows if r.get("stage") == "call_finished"]
            extra: list[str] = []
            for r in rows:
                for k in r.get("_dograh_flat", {}):
                    if k not in extra:
                        extra.append(k)
            cols = [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "business", "label": "Name"},
                {"key": "assigned_service", "label": "Service"},
                {"key": "call_status_label", "label": "Call Status"},
                {"key": "call_disposition", "label": "Outcome"},
                {"key": "duration_label", "label": "Duration"},
                {"key": "call_attempts", "label": "Attempts"},
                {"key": "transferred_label", "label": "Transferred"},
                {"key": "call_tags", "label": "Tags"},
            ]
            cols += [
                {"key": f"dograh:{k}", "label": field_label(k)} for k in sorted(extra)
            ]
            return rows, cols
        if view == "transferred":
            return [r for r in all_rows if _as_bool(r.get("call_transferred"))], [
                {"key": "lead_id", "label": "Lead ID"},
                {"key": "business", "label": "Name"},
                {"key": "assigned_service", "label": "Service"},
                {"key": "transferred_at", "label": "Transferred At"},
                {"key": "duration_label", "label": "Duration"},
                {"key": "call_disposition", "label": "Outcome"},
            ]
        raise ValueError(f"Unknown view: {view!r}")

    @staticmethod
    def _display_call_field(path: str, value: Any) -> Any:
        if isinstance(value, bool):
            return "Yes" if value else "No"
        if value is None:
            return ""
        if path.rsplit(" > ", 1)[-1] in _OUTCOME_FIELD_NAMES:
            return outcome_list(value)
        return value

    def _project_row(
        self, row: dict[str, Any], columns: list[dict[str, str]]
    ) -> dict[str, Any]:
        vr = str(row.get("verification_result") or "").strip()
        dr = str(row.get("decision_result") or "").strip()
        stage = str(row.get("stage") or "").strip()
        progress_map = {
            "qualified_waiting": "Waiting for campaign",
            "calling": "Calling",
            "not_sent": "Not sent",
            "scored_qualified": "Qualified (test run, not called)",
            "interrupted": "Interrupted",
        }
        cs = str(row.get("call_status") or "").strip()
        values: dict[str, Any] = {
            "lead_id": row.get("lead_id", ""),
            "business": row.get("business", ""),
            "phone": str(row.get("phone_e164") or row.get("phone_raw") or "").strip(),
            "source_label": source_label(row.get("source_label")),
            "received_at": row.get("received_at", ""),
            "verification_result_label": {
                "passed": "Passed",
                "rejected": "Rejected",
                "error": "Error",
            }.get(vr, "Waiting"),
            "verification_reason_label": (
                plain_english_label(row.get("verification_reason"))
                if row.get("verification_reason")
                else ("Waiting" if not vr else "")
            ),
            "best_service": row.get("best_service", ""),
            "best_probability_pct": _format_pct(row.get("best_probability")),
            "best_probability_num": _as_float(row.get("best_probability")),
            "decision_result_label": {
                "qualified": "Qualified",
                "non_qualified": "Non-Qualified",
                "error": "Error",
            }.get(dr, "Waiting"),
            "decision_summary": row.get("decision_summary", ""),
            "assigned_service": row.get("assigned_service", ""),
            "assigned_service_id": row.get("assigned_service_id", ""),
            "agent_name": row.get("agent_name", ""),
            "campaign_name": row.get("campaign_name", ""),
            "call_progress_label": progress_map.get(
                stage, plain_english_label(row.get("status") or stage)
            ),
            "call_status_label": plain_english_label(cs) if cs else "",
            "call_disposition": row_outcome(row),
            "duration_label": _format_duration(row.get("call_duration_s")),
            "call_duration_num": _as_float(row.get("call_duration_s")),
            "call_attempts": _as_int(row.get("call_attempts"))
            if row.get("call_attempts") not in (None, "")
            else "",
            "transferred_label": "Yes"
            if _as_bool(row.get("call_transferred"))
            else "No",
            "call_tags": outcome_list(row.get("call_tags")),
            "transferred_at": row.get("finished_at") or row.get("updated_at") or "",
        }
        flat = row.get("_dograh_flat", {})
        out: dict[str, Any] = {}
        for col in columns:
            key = col["key"]
            out[key] = (
                self._display_call_field(key[7:], flat.get(key[7:], ""))
                if key.startswith("dograh:")
                else values.get(key, "")
            )
        out["_sort_prob"] = values["best_probability_num"]
        out["_sort_dur"] = values["call_duration_num"]
        return out

    @staticmethod
    def _filter_counts(view: str, rows: list[dict[str, Any]]) -> dict[str, int]:
        total = len(rows)
        if view == "number_verifier":
            c = {"": total, "passed": 0, "rejected": 0, "errors": 0, "waiting": 0}
            for r in rows:
                vr = str(r.get("verification_result") or "").strip()
                c[
                    {"passed": "passed", "rejected": "rejected", "error": "errors"}.get(
                        vr, "waiting"
                    )
                ] += 1
            return c
        if view == "decision_maker":
            c = {
                "": total,
                "qualified": 0,
                "non_qualified": 0,
                "errors": 0,
                "waiting": 0,
            }
            for r in rows:
                dr = str(r.get("decision_result") or "").strip()
                c[
                    {
                        "qualified": "qualified",
                        "non_qualified": "non_qualified",
                        "error": "errors",
                    }.get(dr, "waiting")
                ] += 1
            return c
        if view == "calling_agent":
            c = {
                "": total,
                "waiting": 0,
                "calling": 0,
                "not_sent": 0,
                "not_called": 0,
                "interrupted": 0,
            }
            names = {
                "qualified_waiting": "waiting",
                "calling": "calling",
                "not_sent": "not_sent",
                "scored_qualified": "not_called",
                "interrupted": "interrupted",
            }
            for r in rows:
                if r.get("stage") in names:
                    c[names[r["stage"]]] += 1
            return c
        if view == "call_results":
            called = sum(1 for r in rows if r.get("call_status") == "called")
            failed = sum(1 for r in rows if r.get("call_status") == "call_failed")
            timeout = sum(1 for r in rows if r.get("call_status") == "call_timeout")
            return {
                "": total,
                "called": called,
                "not_completed": failed + timeout,
                "failed": failed,
                "timeout": timeout,
            }
        if view == "incoming":
            return {
                "": total,
                "interrupted": sum(1 for r in rows if r.get("stage") == "interrupted"),
            }
        return {"": total}

    def get_leads(
        self,
        *,
        view: str,
        service: str | None = None,
        filter_val: str | None = None,
        q: str | None = None,
        sort: str = "lead_id",
        order: str = "asc",
        page: int = 1,
        page_size: int = 50,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        if view not in _VALID_VIEWS:
            raise ValueError(f"Unknown view: {view}")
        rows, columns = self._view_spec(view, self.rows)
        if service:
            rows = [
                r
                for r in rows
                if str(r.get("assigned_service_id") or "").strip() == service.strip()
            ]
        filter_counts = self._filter_counts(view, rows)

        if filter_val:
            f = filter_val.strip().lower().replace("-", "_").replace(" ", "_")
            if view == "number_verifier":
                want = {
                    "passed": "passed",
                    "rejected": "rejected",
                    "error": "error",
                    "errors": "error",
                }
                if f == "waiting":
                    rows = [
                        r
                        for r in rows
                        if not str(r.get("verification_result") or "").strip()
                    ]
                elif f in want:
                    rows = [r for r in rows if r.get("verification_result") == want[f]]
            elif view == "decision_maker":
                want = {
                    "qualified": "qualified",
                    "non_qualified": "non_qualified",
                    "error": "error",
                    "errors": "error",
                }
                if f == "waiting":
                    rows = [
                        r
                        for r in rows
                        if not str(r.get("decision_result") or "").strip()
                    ]
                elif f in want:
                    rows = [r for r in rows if r.get("decision_result") == want[f]]
            elif view == "calling_agent":
                stage = {
                    "waiting": "qualified_waiting",
                    "calling": "calling",
                    "not_sent": "not_sent",
                    "not_called": "scored_qualified",
                    "interrupted": "interrupted",
                }.get(f)
                if stage:
                    rows = [r for r in rows if r.get("stage") == stage]
            elif view == "incoming" and f == "interrupted":
                rows = [r for r in rows if r.get("stage") == "interrupted"]
            elif view == "call_results":
                if f == "called":
                    rows = [r for r in rows if r.get("call_status") == "called"]
                elif f == "not_completed":
                    rows = [
                        r
                        for r in rows
                        if r.get("call_status") in ("call_failed", "call_timeout")
                    ]
                elif f in ("failed", "call_failed"):
                    rows = [r for r in rows if r.get("call_status") == "call_failed"]
                elif f in ("timeout", "call_timeout"):
                    rows = [r for r in rows if r.get("call_status") == "call_timeout"]

        if q and q.strip():
            needle = q.strip().casefold()
            allow_digits = not any(ch.isalpha() for ch in needle)
            digits = re.sub(r"\D", "", needle)
            digits = (
                digits[1:] if len(digits) == 11 and digits.startswith("1") else digits
            )

            def phone_matches(row: dict[str, Any]) -> bool:
                if not allow_digits or len(digits) < 3:
                    return False
                return any(
                    digits in re.sub(r"\D", "", str(row.get(f) or ""))
                    for f in ("phone_raw", "phone_e164")
                )

            rows = [
                r
                for r in rows
                if needle in str(r.get("lead_id") or "").casefold()
                or needle in str(r.get("business") or "").casefold()
                or needle in str(r.get("phone_raw") or "").casefold()
                or needle in str(r.get("phone_e164") or "").casefold()
                or phone_matches(r)
            ]

        projected = [self._project_row(r, columns) for r in rows]
        reverse = str(order or "asc").strip().lower() == "desc"
        sort_key = (sort or "lead_id").strip()
        if sort_key not in {c["key"] for c in columns}:
            sort_key = "lead_id"

        def sort_value(item: dict[str, Any]) -> Any:
            if sort_key == "lead_id":
                return _lead_num(item.get("lead_id"))
            if sort_key == "best_probability_pct":
                return item.get("_sort_prob")
            if sort_key == "duration_label":
                return item.get("_sort_dur")
            if sort_key == "call_attempts":
                value = item.get("call_attempts")
                return None if value == "" else int(value)
            value = item.get(sort_key, "")
            return None if value in ("", None) else str(value).casefold()

        with_value = [i for i in projected if sort_value(i) is not None]
        without_value = [i for i in projected if sort_value(i) is None]
        with_value.sort(key=sort_value, reverse=reverse)
        projected = with_value + without_value

        page = max(1, page)
        page_size = max(1, min(200, page_size))
        start = (page - 1) * page_size
        page_rows = projected[start : start + page_size]
        for r in page_rows:
            r.pop("_sort_prob", None)
            r.pop("_sort_dur", None)
        return {
            "view": view,
            "batch_id": batch_id,
            "columns": columns,
            "rows": page_rows,
            "total": len(projected),
            "page": page,
            "page_size": page_size,
            "filter_counts": filter_counts,
        }

    # -------------------------------------------------------- lead detail

    def get_lead_detail(
        self, row: dict[str, Any], audio_urls: dict[str, str]
    ) -> dict[str, Any]:
        stage = str(row.get("stage") or "").strip()
        vr = str(row.get("verification_result") or "").strip()
        dr = str(row.get("decision_result") or "").strip()
        threshold = _as_float(row.get("threshold_used"))
        if threshold is None:
            threshold = self.threshold

        def step_state(
            done: bool, err: bool = False, cur: bool = False, skip: bool = False
        ) -> str:
            if err:
                return "error"
            if cur:
                return "current"
            if done:
                return "done"
            if skip:
                return "skipped"
            return "pending"

        received_at = str(row.get("received_at") or "")
        has_call = bool(
            stage == "call_finished"
            or row.get("call_status")
            or row.get("dograh_run_id")
            or row.get("campaign_id")
        )
        call_ok = str(row.get("call_status") or "") == "called"
        journey = [
            {
                "stage": "Received",
                "at": received_at or None,
                "state": "done" if received_at else "pending",
            },
            {
                "stage": "Number Check",
                "at": row.get("verified_at") or None,
                "state": step_state(
                    vr == "passed",
                    err=vr in ("rejected", "error"),
                    cur=stage == "incoming",
                ),
            },
            {
                "stage": "Decision",
                "at": row.get("decided_at") or None,
                "state": step_state(
                    dr in ("qualified", "non_qualified"),
                    err=dr == "error",
                    cur=stage == "awaiting_decision",
                    skip=vr in ("rejected", "error"),
                ),
            },
            {
                "stage": "Campaign",
                "at": row.get("queued_at") or None,
                "state": step_state(
                    bool(row.get("campaign_id")),
                    err=stage == "not_sent"
                    or (stage == "call_finished" and not row.get("campaign_id")),
                    cur=stage == "qualified_waiting",
                    skip=dr != "qualified" or stage == "scored_qualified",
                ),
            },
            {
                "stage": "Call",
                "at": row.get("call_started_at") or None,
                "state": step_state(
                    stage == "call_finished" and call_ok,
                    err=stage == "call_finished" and not call_ok,
                    cur=stage == "calling",
                    skip=dr != "qualified" or stage in ("not_sent", "scored_qualified"),
                ),
            },
            {
                "stage": "Result",
                "at": row.get("finished_at") or None,
                "state": step_state(
                    (stage == "call_finished" and call_ok)
                    or stage in ("non_qualified", "scored_qualified"),
                    err=(stage == "call_finished" and not call_ok)
                    or stage
                    in ("number_rejected", "decision_error", "not_sent", "interrupted"),
                ),
            },
        ]
        scores = []
        for s in row.get("_scores", []):
            prob = _as_float(s.get("probability")) or 0.0
            scores.append(
                {
                    "service_id": s.get("service_id", ""),
                    "service_name": s.get("service_name", ""),
                    "probability": prob,
                    "meets_threshold": prob >= threshold,
                    "reason": s.get("reason", ""),
                }
            )

        call = None
        if has_call:
            cs = str(row.get("call_status") or "").strip()
            gathered = row.get("_dograh_clean", {}).get("gathered_context") or {}
            collected = {
                k: v for k, v in gathered.items() if k not in _SYSTEM_CONTEXT_KEYS
            }
            extracted = (
                gathered.get("extracted_variables") or row.get("_extracted") or {}
            )
            if isinstance(extracted, dict):
                collected.update(extracted)
            collected = {
                k: v for k, v in collected.items() if v not in (None, "", [], {})
            }
            call = {
                "status": cs or stage,
                "status_label": plain_english_label(cs or stage),
                "disposition": row_outcome(row),
                "duration_s": _as_float(row.get("call_duration_s")),
                "duration_label": _format_duration(row.get("call_duration_s")),
                "attempts": _as_int(row.get("call_attempts")),
                "tags": [
                    t for t in outcome_list(row.get("call_tags")).split(", ") if t
                ],
                "transferred": _as_bool(row.get("call_transferred")),
                "agent_name": row.get("agent_name") or "",
                "campaign_name": row.get("campaign_name") or "",
                "dograh_run_id": row.get("dograh_run_id") or None,
                "transcript_available": bool(row.get("_media", {}).get("transcript")),
                "transcript_url": None,
                "recording_url": audio_urls.get("recording"),
                "audio_tracks": [
                    {"id": track, "label": label, "url": audio_urls[track]}
                    for track, label in AUDIO_TRACKS.items()
                    if audio_urls.get(track)
                ],
                "collected": collected,
                "fields": {
                    field_label(k): self._display_call_field(k, v)
                    for k, v in row.get("_dograh_flat", {}).items()
                },
            }

        status_code = str(row.get("status") or stage)
        return {
            "lead_id": row.get("lead_id"),
            "business": row.get("business") or "(no company name)",
            "stage": stage,
            "status": status_code,
            "status_label": plain_english_label(status_code),
            "status_detail": friendly_detail(row),
            "journey": journey,
            "number_check": {
                "result": vr or "waiting",
                "reason": plain_english_label(row.get("verification_reason"))
                if row.get("verification_reason")
                else "Waiting",
                "raw_reason": row.get("verification_reason") or "",
                "phone": row.get("phone_e164") or row.get("phone_raw") or "",
                "phone_raw": row.get("phone_raw") or "",
                "location": row.get("phone_location") or "",
                "time_zone": row.get("phone_timezone") or "",
            },
            "decision": {
                "result": dr or "waiting",
                "assigned_service": row.get("assigned_service") or None,
                "assigned_service_id": row.get("assigned_service_id") or None,
                "best_service": row.get("best_service") or None,
                "best_probability": _as_float(row.get("best_probability")),
                "threshold": threshold,
                "model": row.get("decision_model") or "",
                "summary": row.get("decision_summary") or "",
                "verdict": row.get("decision_verdict") or "",
                "scores": scores,
                "call_reason": row.get("call_reason") or "",
            },
            "call": call,
            "lead_fields": row.get("_lead_fields", {}),
        }


# ----------------------------------------------------------- transcripts

_TURN_RE = re.compile(
    r"^\[(?P<at>[^\]]+)\]\s*(?P<role>[A-Za-z][A-Za-z _-]*):\s?(?P<text>.*)$"
)
_SPEAKERS = {
    "assistant": "agent",
    "agent": "agent",
    "bot": "agent",
    "ai": "agent",
    "user": "customer",
    "customer": "customer",
    "caller": "customer",
    "human": "customer",
}


def parse_transcript(text: str) -> list[dict[str, str | None]]:
    """'[time] assistant: words' lines -> conversation turns (from dograh_caller)."""
    turns: list[dict[str, str | None]] = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        match = _TURN_RE.match(line)
        if match:
            role = match.group("role").strip().lower()
            turns.append(
                {
                    "speaker": _SPEAKERS.get(role, "other"),
                    "at": match.group("at").strip(),
                    "text": match.group("text").strip(),
                }
            )
        elif turns:
            turns[-1]["text"] = f"{turns[-1]['text']}\n{line.strip()}".strip()
        else:
            turns.append({"speaker": "other", "at": None, "text": line.strip()})
    return [t for t in turns if t["text"]]
