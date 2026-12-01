"""What the calling agent receives for one lead (ported from dograh_caller).

The values become the queued run's ``context_variables`` and so the call's
initial context: agent prompts can use them as {{template_variables}}, e.g.
{{company}} or {{interested_service}}.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from api.services.workflow.initial_context import RESERVED_INITIAL_CONTEXT_KEYS

# Same rule Dograh uses to find {{variables}} in a workflow
_TEMPLATE_VAR_RE = re.compile(
    r"\{\{\s*([^|\s}]+)(?:\s*\|\s*([^:}]+)(?::([^}]+))?)?\s*\}\}"
)
# Filled in by Dograh's campaign dispatcher, never by the lead
_SYSTEM_VARIABLES = {"campaign_id", "provider", "source_uuid"}

# Variables the pipeline always sets itself (a lead field with one of these
# names is replaced). lead_pipeline_item_id links every call back to its lead.
OWN_CONTEXT_KEYS = frozenset(
    {
        "phone_number",
        "interested_service",
        "current_datetime",
        "current_date",
        "lead_timezone",
        "lead_ref",
        "lead_pipeline_item_id",
        "lead_summary",
        "lead_source",
    }
)


def _is_builtin_variable(name: str) -> bool:
    """current_time / current_weekday (and _<Area/City> forms) are computed by Dograh."""
    return name in ("current_time", "current_weekday") or name.startswith(
        ("current_time_", "current_weekday_")
    )


def _walk_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _walk_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk_strings(v)


def used_template_variables(workflow_json: dict[str, Any]) -> set[str]:
    """Every lead variable the agent refers to ANYWHERE in its workflow
    ({{company}}, {{city | there}}, {{initial_context.city}} -> company, city)."""
    used: set[str] = set()
    for text in _walk_strings(workflow_json or {}):
        if "{{" not in text:
            continue
        for m in _TEMPLATE_VAR_RE.finditer(text):
            name = m.group(1).strip()
            name = name.removeprefix("initial_context.")
            name = name.split(".", 1)[0]
            if (
                name
                and name not in _SYSTEM_VARIABLES
                and not _is_builtin_variable(name)
            ):
                used.add(name)
    return used


def safe_key(key: Any) -> str:
    """Name usable as a template variable: 'Company Name' -> 'company_name'."""
    return "".join(c if c.isalnum() else "_" for c in str(key).strip().lower()).strip(
        "_"
    )


def _lead_zone(time_zone: str) -> ZoneInfo | None:
    name = str(time_zone or "").split(",")[0].strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown zone names fall back to server time
        return None


def call_context(
    lead: dict[str, Any],
    phone_e164: str,
    service_name: str,
    *,
    fields: Iterable[str] | None = None,
    time_zone: str = "",
    collisions: list[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Variables passed to the agent for one lead.

    fields:     only these lead fields (safe names) are sent; None = every field.
    time_zone:  the number's IANA zone; current_datetime / current_date are the
                LEAD's local time when the campaign is created.
    collisions: receives a note for each pair of lead fields that map to the
                same variable; the first non-empty value is kept.
    """
    wanted = None if fields is None else {str(f).strip().lower() for f in fields}
    ctx: dict[str, Any] = {}
    origin: dict[str, str] = {}
    for key, value in lead.items():
        k = safe_key(key)
        if (
            not k
            or value in (None, "")
            or k in OWN_CONTEXT_KEYS
            or k in RESERVED_INITIAL_CONTEXT_KEYS
            or k in _SYSTEM_VARIABLES
        ):
            continue
        if wanted is not None and k not in wanted:
            continue
        if k in ctx:
            if collisions is not None:
                collisions.append(
                    f"lead fields '{origin[k]}' and '{key}' are both sent as {{{{{k}}}}}; "
                    f"keeping the value of '{origin[k]}'"
                )
            continue
        ctx[k] = (
            value
            if isinstance(value, (str, int, float, bool))
            else json.dumps(value, default=str)
        )
        origin[k] = str(key)
    zone = _lead_zone(time_zone)
    if now is None:
        now = datetime.now(zone) if zone is not None else datetime.now().astimezone()
    ctx["phone_number"] = phone_e164
    ctx["interested_service"] = service_name
    ctx["current_datetime"] = now.strftime("%A, %B %d, %Y, %I:%M %p %Z").strip()
    ctx["current_date"] = now.strftime("%A, %B %d, %Y")
    if zone is not None:
        ctx["lead_timezone"] = str(zone.key)
    return ctx


def missing_required(ctx: dict[str, Any], required: Iterable[str]) -> list[str]:
    """Required variables with no value in this lead's context."""
    return sorted(v for v in required if not str(ctx.get(v, "")).strip())
