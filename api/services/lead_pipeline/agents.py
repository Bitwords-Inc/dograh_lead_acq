"""Standard services and their calling agents.

- ``seed_standard_services`` adds the services in ``seed/services.yaml``
  (Draftliner, Paradise Estimating, Growth Engine) that the organization does
  not have yet. Existing services are never changed.
- ``create_service_agent`` builds a Dograh agent for a service from the
  Built to Close templates (``agent_templates``), publishes it, links it to
  the service and turns the service on.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from api.services.lead_pipeline import agent_templates
from api.services.lead_pipeline.services_yaml import parse_services_yaml
from api.services.lead_pipeline.settings import LeadPipelineSettings

SEED_FILE = Path(__file__).parent / "seed" / "services.yaml"

# Price-free, course-compliant Knowledge Base reference documents (stored as
# full_document so voice agents can answer factual service questions directly
# without needing external vector embedding setup).
SERVICE_KB_TEXTS: dict[str, tuple[str, str]] = {
    "draftliner": (
        "draftliner_service_kb.md",
        """# Draftliner — AEC Remote Staffing & Production Knowledge Base

## Overview
- Draftliner (draftliner.com, built by Bitwords Technologies Inc., New York) is a remote back-office and design-production partner for the Architecture, Engineering, and Construction (AEC) industry. It does no physical construction.
- Provides dedicated remote professionals, multi-role teams, or a fully managed department: estimators, quantity-takeoff specialists, CAD drafters, Revit/BIM modelers, BIM and MEP coordinators, structural and shop-drawing detailers, civil drafters, schedulers, project coordinators, document controllers, permit specialists, and 3D artists.
- Specialists work inside the client's own software during US business hours.
- Turnaround to deliver a vetted shortlist: 48 hours. Hiring, payroll, and HR are handled by Draftliner.

## Capabilities & Roles
- Design and engineering production: architectural CAD drafting, Revit/BIM modeling, permit and construction-document sets, 3D renderings, interior and landscape drafting, structural and civil drafting, MEP coordination and clash detection, shop and fabrication drawings, drawing QA.
- Preconstruction and project operations: takeoffs, cost estimating, bid management, scheduling, RFIs and submittals, document control, construction admin and CRM.
- Includes a browser-based AI Design Studio (2D CAD and 3D BIM) as an entry point.

## Strict Boundaries (Always Follow)
- Drawing QA runs under the client's licensed architect or engineer; Draftliner does NOT provide PE or RA stamps or legal sign-offs.
- Permit approval is always decided by the local building department / municipal authority.
- Never quote rates, salaries, retainers, or fixed delivery guarantees on the call; invite them to a quick 15-20 minute walkthrough with the closer or send a sample plan set.
""",
    ),
    "paradise": (
        "paradise_estimating_service_kb.md",
        """# Paradise Estimating — Outsourced Estimating & Takeoff Knowledge Base

## Overview
- Paradise Estimating (paradiseestimating.com, Brooklyn, NY, founded 2012) delivers construction cost estimating and material/quantity takeoff services paid per project.
- Serves general contractors, trade subcontractors, specialty contractors, homebuilders, remodelers, developers, and restoration contractors.
- Deliverables: Clear Excel and PDF reports organized by CSI divisions and line items covering material quantities, labor, equipment, and overhead assumptions as applicable.

## Trades & Services Covered
- Full residential, commercial, and industrial estimates, preliminary/budget estimates, remodeling/addition estimates, bid-submission consultation, Xactimate restoration estimates, and CPM / Primavera / MS Project scheduling.
- All major construction trades: concrete, masonry, electrical, plumbing, HVAC/mechanical, MEP, drywall, roofing, lumber & framing, siding, stucco, insulation, fire alarm/sprinkler/fireproofing, metals, millwork, flooring, painting, openings, sitework/excavation/grading, paving, demolition, fencing, landscaping construction, pools, telecom/low-voltage, and security.
- Accepts plan sets in PDF, DWG, or CAD format alongside trade scope and bid due date.

## Strict Boundaries (Always Follow)
- Never quote prices, flat fees, discounts, or turnaround guarantees before an estimator reviews the drawings; say the closer will provide an exact number and timeline once the plans are reviewed.
- Never promise bid wins, final construction cost guarantees, or automatic free samples; start with pricing one active job from their drawings.
""",
    ),
    "growth_engine": (
        "growth_engine_service_kb.md",
        """# Growth Engine — ContractorsList Managed Bidding Knowledge Base

## Overview
- Growth Engine ("a bid team that works your pipeline") replaces hiring an in-house pre-construction team with a dedicated five-role pod working continuously for one contractor.
- Built for established contractors who want to discover, qualify, estimate, and win more right-fit projects every month and have the crews, insurance, and bonding capacity to build what they win.

## The Five-Role Pre-Construction Pod
1. Project Sourcing: Searches the ContractorsList public and private project database matching the contractor's trade, project sizes, and geographic area.
2. Project Qualification: Calls General Contractors directly on the contractor's behalf to verify opportunity status and bid fit before estimating begins.
3. Estimating: Dedicated estimator prepares complete quantity takeoffs and pricing calculations.
4. Procurement: Gathers live supplier and subcontractor quotes so numbers reflect real market pricing.
5. Bid Specialist: A civil engineer compiles, quality-checks, and submits the final bid package.

## 48-Hour War Room & Operating Stages
- 48-Hour War Room: Every complete, bid-ready package reaches the contractor at least 48 hours before the official bid deadline for internal review and approval.
- Four recurring stages led by a Growth Navigator (onboarding) and client success:
  1. Discover: Map trades, geography, target project sizes, and growth goals.
  2. Onboard: Growth Navigator configures company profile, verification, and targets.
  3. Deliver: Five-role pod continuously finds, qualifies, prices, and submits bids.
  4. Review: Evaluate outcomes; every lost bid receives a written justification to sharpen targeting.
- Program levels: Starter (core five-role pod + 48-Hour War Room), Pro (adds coordination, CRM, project management & intelligent networking), Elite (adds Morgan AI integration), and Dedicated (custom volume team). Shared-risk model combines a monthly retainer with a win-only commission.

## Strict Boundaries (Always Follow)
- Never quote monthly retainer dollar amounts, per-project math, or commission percentages on the call; explain it is a shared-risk model (retainer plus a percentage only on wins) and that the closer will walk them through exact numbers in the proposal call.
- When to say no: if they cannot staff, insure, or bond additional wins, or cannot carry a monthly retainer, recommend starting with a single Paradise estimate instead.
""",
    ),
}


def _service_kb_payload(service: Any) -> tuple[str, str] | None:
    key = (getattr(service, "service_key", "") or "").strip()
    if key in SERVICE_KB_TEXTS:
        return SERVICE_KB_TEXTS[key]
    desc = (getattr(service, "description", "") or "").strip()
    good_fit = (getattr(service, "good_fit", "") or "").strip()
    not_a_fit = (getattr(service, "not_a_fit", "") or "").strip()
    if not (desc or good_fit or not_a_fit):
        return None
    name = getattr(service, "name", None) or key.replace("_", " ").title()
    sections = [f"# {name} — Service Knowledge Base"]
    if desc:
        sections.append(f"## Overview\n{desc}")
    if good_fit:
        sections.append(f"## Good Fit Signals\n{good_fit}")
    if not_a_fit:
        sections.append(f"## Not a Fit\n{not_a_fit}")
    sections.append(
        "## Call Guardrails\n"
        "- Never quote exact prices, retainers, or timelines before the closer reviews the scope.\n"
        "- Guide qualified callers to send drawings/scope or book a 15-20 minute walkthrough with the closer."
    )
    safe_key = key or "custom_service"
    return f"{safe_key}_service_kb.md", "\n\n".join(sections) + "\n"


async def _ensure_transfer_tool(
    db, organization_id: int, user_id: int, settings: LeadPipelineSettings
) -> list[str]:
    """Ensure a reusable transfer_call tool exists when closer_phone is configured."""
    closer_phone = (getattr(settings, "closer_phone", "") or "").strip()
    if not closer_phone or not hasattr(db, "get_tools_for_organization"):
        return []
    tool_name = "Transfer to Closer"
    definition = {
        "schema_version": 1,
        "type": "transfer_call",
        "messages": [
            {
                "event": "start",
                "type": "text",
                "text": f"Let me transfer you over to {settings.closer_name} right now. One moment please.",
            }
        ],
        "config": {
            "destination_source": "static",
            "destination": closer_phone,
            "timeout": 30,
            "call_disposition": "call_transferred",
            "introduction_enabled": False,
        },
    }
    description = (
        f"Transfer warm qualified contractors directly to {settings.closer_name} "
        "when they ask or agree to speak with the closer right now."
    )
    existing = await db.get_tools_for_organization(
        organization_id, status="active", category="transfer_call"
    )
    match = next((t for t in existing if t.name == tool_name), None)
    if match is not None:
        current_dest = ((match.definition or {}).get("config") or {}).get("destination")
        if current_dest != closer_phone or match.description != description:
            await db.update_tool(
                match.tool_uuid,
                organization_id,
                description=description,
                definition=definition,
            )
        return [match.tool_uuid]
    created = await db.create_tool(
        organization_id=organization_id,
        user_id=user_id,
        name=tool_name,
        description=description,
        category="transfer_call",
        icon="phone-forwarded",
        icon_color="#10B981",
        definition=definition,
    )
    return [created.tool_uuid]


async def _ensure_service_knowledge_base(
    db, organization_id: int, user_id: int, service: Any
) -> list[str]:
    """Ensure a completed full_document KB entry exists for this service."""
    if not (
        hasattr(db, "get_document_by_hash")
        and hasattr(db, "create_document")
        and hasattr(db, "update_document_full_text")
        and hasattr(db, "update_document_status")
    ):
        return []
    payload = _service_kb_payload(service)
    if payload is None:
        return []
    filename, content = payload
    encoded = content.encode("utf-8")
    file_hash = hashlib.sha256(encoded).hexdigest()
    existing = await db.get_document_by_hash(file_hash, organization_id)
    if existing is not None:
        if existing.processing_status != "completed" or not existing.full_text:
            await db.update_document_full_text(existing.id, content)
            await db.update_document_status(existing.id, "completed", total_chunks=0)
        return [existing.document_uuid]
    doc = await db.create_document(
        organization_id=organization_id,
        created_by=user_id,
        filename=filename,
        file_size_bytes=len(encoded),
        file_hash=file_hash,
        mime_type="text/markdown",
        custom_metadata={
            "source": "lead_pipeline_seed",
            "service_key": getattr(service, "service_key", ""),
        },
        retrieval_mode="full_document",
    )
    await db.update_document_full_text(doc.id, content)
    await db.update_document_status(doc.id, "completed", total_chunks=0)
    return [doc.document_uuid]


class AgentTemplateError(ValueError):
    pass


def standard_services_text() -> str:
    return SEED_FILE.read_text(encoding="utf-8")


async def seed_standard_services(db, organization_id: int) -> list[dict[str, Any]]:
    existing = {s.service_key for s in await db.list_lead_services(organization_id)}
    results = []
    for svc in parse_services_yaml(standard_services_text()):
        key = svc["service_key"]
        if key in existing:
            results.append(
                {"service_key": key, "created": False, "note": "already there"}
            )
            continue
        svc.pop("agent_id", None)
        # No agent yet, so the service stays off until one is linked.
        svc["enabled"] = False
        service = await db.create_lead_service(organization_id, **svc)
        results.append(
            {
                "id": service.id,
                "service_key": key,
                "created": True,
                "note": "added; create or link an agent to turn it on",
            }
        )
    return results


def validate_definition(definition: dict[str, Any]) -> None:
    """Raise AgentTemplateError if Dograh could not run this workflow."""
    from api.services.workflow.dto import ReactFlowDTO
    from api.services.workflow.workflow_graph import WorkflowGraph

    try:
        WorkflowGraph(ReactFlowDTO(**definition))
    except Exception as exc:  # noqa: BLE001 - surface any graph error the same way
        raise AgentTemplateError(f"The agent template is not a valid workflow: {exc}")


async def create_service_agent(
    db,
    organization_id: int,
    service: Any,
    user_id: int,
    settings: LeadPipelineSettings,
) -> tuple[Any, Any]:
    """Create the agent, link it and enable the service. Returns (workflow, service)."""
    service_meta = {
        "name": service.name,
        "description": getattr(service, "description", "") or "",
        "good_fit": getattr(service, "good_fit", "") or "",
        "not_a_fit": getattr(service, "not_a_fit", "") or "",
    }
    tool_uuids = await _ensure_transfer_tool(db, organization_id, user_id, settings)
    document_uuids = await _ensure_service_knowledge_base(
        db, organization_id, user_id, service
    )
    definition = agent_templates.build_agent_definition(
        service.service_key,
        closer=settings.closer_name,
        service_meta=service_meta,
        tool_uuids=tool_uuids,
        document_uuids=document_uuids,
    )
    validate_definition(definition)
    workflow = await db.create_workflow(
        agent_templates.agent_name(service.name)[:255],
        definition,
        user_id,
        organization_id,
        created_via="template",
        workflow_configurations=agent_templates.agent_configurations(),
    )
    updated = await db.update_lead_service(
        service.id, organization_id, workflow_id=workflow.id, enabled=True
    )
    return workflow, updated
