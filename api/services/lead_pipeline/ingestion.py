"""Getting leads into the Lead Pipeline: streamer pulls, spreadsheet/JSON
uploads and API submissions all become one ``lead_batches`` row with its
``lead_pipeline_items``, stored in a single transaction before any work runs.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from api.services.lead_pipeline.lead_fields import cell_text, is_placeholder

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_LEADS_PER_BATCH = 10000

# Field names that hold the business name (first match wins)
_BUSINESS_KEYS = (
    "company",
    "company_name",
    "business_name",
    "business",
    "organization_name",
    "organization",
    "org_name",
    "name",
)


class LeadUploadError(ValueError):
    """The uploaded file cannot be read as leads."""


def norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _clean_value(value: Any) -> Any:
    """Spreadsheet cleanup: 14155550199.0 -> 14155550199, trimmed text."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def clean_lead(lead: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in lead.items():
        if key is None or str(key).strip() == "":
            continue
        value = _clean_value(value)
        if value is None or value == "":
            continue
        out[str(key).strip()] = value
    return out


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def source_identity(lead: dict[str, Any]) -> tuple[str, str | None]:
    """(source_key, source_lead_id) - the same rule as dograh_caller's tracker:
    ``lead:<id>`` when the lead has a lead_id field, else a content hash."""
    for key, value in lead.items():
        if (
            norm_key(key) == "lead_id"
            and not is_placeholder(value)
            and cell_text(value)
        ):
            lead_id = cell_text(value)
            return f"lead:{lead_id}"[:128], lead_id[:255]
    digest = hashlib.sha256(
        json.dumps(lead, sort_keys=True, default=str, ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()[:16]
    return f"hash:{digest}", None


def business_name(lead: dict[str, Any]) -> str | None:
    by_norm = {norm_key(k): k for k in lead}
    for candidate in _BUSINESS_KEYS:
        key = by_norm.get(candidate)
        if key is not None and not is_placeholder(lead[key]) and cell_text(lead[key]):
            return cell_text(lead[key])[:512]
    return None


def new_lead_ref() -> str:
    return f"L{uuid.uuid4().hex[:15].upper()}"


def build_item(lead: dict[str, Any], source_label: str) -> dict[str, Any]:
    lead = _json_safe(clean_lead(lead))
    source_key, source_lead_id = source_identity(lead)
    return {
        "lead_ref": new_lead_ref(),
        "source_key": source_key,
        "source_lead_id": source_lead_id,
        "source_label": source_label[:255] if source_label else None,
        "business": business_name(lead),
        "stage": "incoming",
        "status": "received",
        "raw_payload": lead,
        "received_at": datetime.now(UTC),
    }


# ---------------------------------------------------------------- file parsing


def parse_xlsx(data: bytes) -> list[dict[str, Any]]:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise LeadUploadError(f"This is not a readable .xlsx file: {exc}") from exc
    try:
        names = [n for n in wb.sheetnames if n.strip().lower() in ("leads", "lead")]
        ws = wb[names[0]] if names else wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        header = next(rows, None)
        if not header or not any(h is not None and str(h).strip() for h in header):
            raise LeadUploadError(
                "The first row of the sheet must hold the column names."
            )
        columns = [str(h).strip() if h is not None else "" for h in header]
        leads = []
        for row in rows:
            if row is None or all(v is None or str(v).strip() == "" for v in row):
                continue
            lead = {
                columns[i]: v
                for i, v in enumerate(row)
                if i < len(columns) and columns[i]
            }
            leads.append(lead)
        return leads
    finally:
        wb.close()


def parse_csv(data: bytes) -> list[dict[str, Any]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise LeadUploadError("The first row of the CSV must hold the column names.")
    return [
        dict(row)
        for row in reader
        if any((v or "").strip() for v in row.values() if isinstance(v, str))
    ]


def parse_json(data: bytes) -> list[dict[str, Any]]:
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise LeadUploadError(f"This is not valid JSON: {exc}") from exc
    if isinstance(payload, dict):
        payload = payload.get("leads", [payload])
    if not isinstance(payload, list):
        raise LeadUploadError(
            "JSON must be a list of leads, or an object with a 'leads' list."
        )
    return [x for x in payload if isinstance(x, dict)]


def parse_upload(filename: str, data: bytes) -> tuple[str, list[dict[str, Any]]]:
    """(source_type, leads) for an uploaded file."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise LeadUploadError(
            f"The file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        source_type, leads = "xlsx_upload", parse_xlsx(data)
    elif name.endswith(".csv"):
        source_type, leads = "csv_upload", parse_csv(data)
    elif name.endswith(".json"):
        source_type, leads = "json_upload", parse_json(data)
    else:
        raise LeadUploadError("Upload an .xlsx, .csv or .json file.")
    leads = [clean_lead(lead) for lead in leads]
    leads = [lead for lead in leads if lead]
    if not leads:
        raise LeadUploadError("The file has no leads.")
    if len(leads) > MAX_LEADS_PER_BATCH:
        raise LeadUploadError(
            f"The file has {len(leads)} leads; upload at most {MAX_LEADS_PER_BATCH} at a time."
        )
    return source_type, leads


# ------------------------------------------------------------------- batches


def new_batch_key(source_type: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return f"{source_type}_{stamp}_{uuid.uuid4().hex[:6]}"


async def create_batch(
    db,
    organization_id: int,
    leads: Iterable[dict[str, Any]],
    *,
    source_type: str,
    settings_snapshot: dict[str, Any],
    created_by: int | None = None,
    label: str | None = None,
    score_only: bool = False,
    retry_failed_calls: bool = False,
    source_meta: dict[str, Any] | None = None,
    parent_batch_id: int | None = None,
    batch_key: str | None = None,
    item_overrides: list[dict[str, Any]] | None = None,
    status: str = "ingested",
    is_legacy: bool = False,
):
    """Store a batch and its leads atomically. Does not start processing.

    ``status="waiting"`` keeps it from being picked up until someone starts it.
    """
    leads = list(leads)
    source_label = label or source_type
    items = [build_item(lead, source_label) for lead in leads]
    if item_overrides:
        for item, extra in zip(items, item_overrides):
            item.update({k: v for k, v in extra.items() if v is not None})
    return await db.create_lead_batch_with_items(
        organization_id,
        {
            "created_by": created_by,
            "parent_batch_id": parent_batch_id,
            "batch_key": batch_key or new_batch_key(source_type),
            "label": label,
            "source_type": source_type,
            "status": status,
            "is_legacy": is_legacy,
            "score_only": score_only,
            "retry_failed_calls": retry_failed_calls,
            "settings_snapshot": settings_snapshot,
            "source_meta": source_meta or {},
        },
        items,
    )
