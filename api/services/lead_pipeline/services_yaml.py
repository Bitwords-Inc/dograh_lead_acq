"""Import dograh_caller's services.yaml into lead_services."""

from __future__ import annotations

import re
from typing import Any

import yaml


class ServicesYamlError(ValueError):
    pass


def parse_services_yaml(text: str) -> list[dict[str, Any]]:
    """Validate services.yaml the way dograh_caller did. Returns service dicts
    with keys service_key, name, description, good_fit, not_a_fit, enabled,
    agent_id, sort_order."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ServicesYamlError(f"Not valid YAML: {exc}") from exc
    entries = data.get("services") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ServicesYamlError("'services' must be a list.")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, entry in enumerate(entries, start=1):
        where = f"service #{i}"
        if not isinstance(entry, dict):
            raise ServicesYamlError(f"{where}: must be a mapping of fields.")
        missing = [k for k in ("id", "name", "description") if not entry.get(k)]
        if missing:
            raise ServicesYamlError(f"{where}: missing {', '.join(missing)}")
        key = str(entry["id"]).strip()
        if not re.fullmatch(r"[a-z0-9_]+", key):
            raise ServicesYamlError(
                f"{where}: id '{key}' must use only lowercase letters, digits and _."
            )
        if key in seen:
            raise ServicesYamlError(f"{where}: duplicate id '{key}'.")
        seen.add(key)
        agent_id: int | None = None
        if entry.get("agent_id") not in (None, ""):
            try:
                agent_id = int(entry["agent_id"])
            except (TypeError, ValueError) as exc:
                raise ServicesYamlError(f"{where}: agent_id must be a number.") from exc
        out.append(
            {
                "service_key": key,
                "name": str(entry["name"]).strip(),
                "description": str(entry["description"]).strip(),
                "good_fit": str(entry.get("good_fit") or "").strip(),
                "not_a_fit": str(entry.get("not_a_fit") or "").strip(),
                "enabled": bool(entry.get("enabled", True)),
                "agent_id": agent_id,
                "sort_order": i,
            }
        )
    return out


async def import_services_yaml(
    db,
    organization_id: int,
    text: str,
    *,
    workflow_map: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Create/update services by key. ``workflow_map`` maps service key ->
    workflow id in THIS Dograh; otherwise the yaml's agent_id is used only
    when that workflow exists in the organization. A service whose agent
    can't be found is imported disabled, so nothing is dialed by mistake."""
    results = []
    for svc in parse_services_yaml(text):
        agent_id = svc.pop("agent_id")
        workflow_id = (workflow_map or {}).get(svc["service_key"], agent_id)
        note = None
        if workflow_id is not None:
            workflow = await db.get_workflow(
                workflow_id, organization_id=organization_id
            )
            if workflow is None:
                note = f"agent {workflow_id} is not in this organization; imported disabled"
                workflow_id = None
        if workflow_id is None:
            svc["enabled"] = False
            note = note or "no agent set; imported disabled"
        service, created = await db.upsert_lead_service_by_key(
            organization_id, svc.pop("service_key"), workflow_id=workflow_id, **svc
        )
        results.append(
            {
                "id": service.id,
                "service_key": service.service_key,
                "created": created,
                "enabled": service.enabled,
                "workflow_id": service.workflow_id,
                "note": note,
            }
        )
    return results
