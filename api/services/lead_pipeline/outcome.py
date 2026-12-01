"""Turn a lead's Dograh call records into its pipeline result.

Rules ported from dograh_caller (dograh_client.outcome_from_run,
is_transferred, pipeline_tracker._row_blocks_number):

- A call that reached nobody (busy, no answer, failed, voicemail, ...) is
  ``call_failed`` and does NOT block the number, so it can be tried again.
- A transferred call is always ``called``.
- ``called`` and ``call_timeout`` (dialed, outcome unknown) block the number
  forever: it is never dialed again by any later batch.

Everything here is pure: it reads plain attributes of queued/workflow runs so
it can be unit tested without a database.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class OutcomeRules:
    not_reached_dispositions: frozenset
    transfer_dispositions: frozenset

    @classmethod
    def from_settings(cls, settings: Any) -> OutcomeRules:
        return cls(
            frozenset(d.lower() for d in settings.not_reached_dispositions),
            frozenset(d.lower() for d in settings.transfer_dispositions),
        )


def _g(run: Any) -> dict:
    return getattr(run, "gathered_context", None) or {}


def run_disposition(run: Any) -> str | None:
    g = _g(run)
    for key in ("call_disposition", "mapped_call_disposition", "disposition"):
        if g.get(key):
            return str(g[key])
    return None


def is_transferred(run: Any, rules: OutcomeRules) -> bool:
    """True if the agent transferred this call. A failed transfer is not one."""
    g = _g(run)
    if g.get("external_pbx_transferred") is True or str(
        g.get("transfer_state") or ""
    ).lower() in ("complete", "terminated"):
        return True
    tags = g.get("call_tags") or []
    values = [
        g.get("call_disposition"),
        g.get("mapped_call_disposition"),
        *(tags if isinstance(tags, list) else [tags]),
    ]
    for value in values:
        v = str(value or "").strip().lower()
        if not v or "fail" in v:
            continue
        if v in rules.transfer_dispositions or "transfer" in v:
            return True
    return False


def is_not_reached(run: Any, rules: OutcomeRules) -> bool:
    """True if nobody was reached. Both the raw and the org-mapped disposition
    are checked, so a custom label can't hide a no-answer."""
    g = _g(run)
    for key in ("call_disposition", "disposition", "mapped_call_disposition"):
        value = str(g.get(key) or "").strip().lower()
        if value and value in rules.not_reached_dispositions:
            return True
    return False


def dispatch_outcome(run: Any) -> str:
    logs = getattr(run, "logs", None) or {}
    dispatch = logs.get("campaign_dispatch") if isinstance(logs, dict) else None
    if isinstance(dispatch, dict):
        return str(dispatch.get("outcome") or "")
    return ""


def was_placed(run: Any) -> bool:
    """False only for runs Dograh created but never dialed."""
    return dispatch_outcome(run) != "not_started"


def run_finished(run: Any) -> bool:
    return bool(getattr(run, "is_completed", False)) and (
        getattr(run, "state", None) == "completed"
    )


def call_duration(run: Any) -> float | None:
    for info in (getattr(run, "usage_info", None), getattr(run, "cost_info", None)):
        if isinstance(info, dict):
            value = info.get("call_duration_seconds", info.get("duration"))
            if value is not None:
                try:
                    return float(value)
                except (TypeError, ValueError):
                    continue
    return None


def blocks_number(call_status: str | None) -> bool:
    return call_status in ("called", "call_timeout")


def derive_call_fields(
    queued_runs: Sequence[Any],
    workflow_runs: Sequence[Any],
    rules: OutcomeRules,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fields for a lead_pipeline_items row from its queued runs (original and
    retries) and their workflow runs in one campaign.

    While any attempt is queued, being dialed or still on the line, the lead
    stays in ``calling``.
    """
    now = now or datetime.now(UTC)
    placed = [r for r in workflow_runs if was_placed(r)]
    pending = any(
        getattr(q, "state", None) in ("queued", "processing") for q in queued_runs
    ) or any(not run_finished(r) for r in placed)
    latest = placed[-1] if placed else (workflow_runs[-1] if workflow_runs else None)
    first_started = min(
        (
            getattr(r, "created_at", None)
            for r in placed
            if getattr(r, "created_at", None)
        ),
        default=None,
    )
    latest_queued = queued_runs[-1] if queued_runs else None

    fields: dict[str, Any] = {
        "call_attempts": len(placed),
        "workflow_run_id": getattr(latest, "id", None) if latest else None,
        "queued_run_id": getattr(latest_queued, "id", None) if latest_queued else None,
    }
    if first_started is not None:
        fields["call_started_at"] = first_started

    if pending:
        fields.update(
            stage="calling",
            status="dialing" if placed else "queued",
            is_final=False,
        )
        return fields

    if not placed:
        detail = None
        if latest is not None:
            detail = _g(latest).get("error")
        fields.update(
            stage="call_finished",
            status="call_failed",
            call_status="call_failed",
            call_disposition="failed",
            status_detail=str(detail or "The call could not be placed"),
            is_final=True,
            blocks_redial=False,
            finished_at=now,
        )
        return fields

    g = _g(latest)
    disposition = run_disposition(latest)
    transferred = is_transferred(latest, rules)
    tags = g.get("call_tags") or []
    fields.update(
        stage="call_finished",
        is_final=True,
        finished_at=now,
        call_disposition=disposition,
        mapped_call_disposition=g.get("mapped_call_disposition"),
        call_duration_s=call_duration(latest),
        call_tags=tags if isinstance(tags, list) else [tags],
        call_transferred=transferred,
        extracted_variables=g.get("extracted_variables") or None,
    )
    if transferred:
        fields["transferred_at"] = now
    if transferred:
        status, detail = "called", "The agent transferred the call"
    elif (dispatch_outcome(latest) == "uncertain" and not disposition) or (
        g.get("call_initiation_uncertain") is True
        and dispatch_outcome(latest) == "stale"
        and disposition in (None, "failed")
    ):
        status, detail = (
            "call_timeout",
            "The call was placed but its result never arrived",
        )
    elif dispatch_outcome(latest) == "failed" and not disposition:
        fields["call_disposition"] = "failed"
        status, detail = (
            "call_failed",
            str(g.get("error") or "The call failed to start"),
        )
    elif is_not_reached(latest, rules):
        status, detail = "call_failed", f"Call did not reach anyone ({disposition})"
    else:
        status, detail = "called", None
    fields.update(
        status=status,
        call_status=status,
        status_detail=detail,
        blocks_redial=blocks_number(status),
    )
    return fields


def legacy_row_blocks_number(
    phone_e164: Any,
    call_status: Any,
    run_id: Any,
    disposition: Any,
    not_reached: Iterable[str],
) -> bool:
    """dograh_caller's _row_blocks_number, for rows imported from its spreadsheets."""
    phone = str(phone_e164 or "").strip()
    if not phone:
        return False
    status = str(call_status or "").strip()
    if status in ("called", "call_timeout"):
        return True
    if run_id is None or str(run_id).strip() == "":
        return False
    disp = str(disposition or "").strip().lower()
    if status == "call_failed" and disp in {d.lower() for d in not_reached}:
        return False
    return True
