"""CSV / Excel exports of Lead Pipeline leads.

The spreadsheets dograh_caller kept (call_results.xlsx, transferred_calls.xlsx)
are now generated on demand from the database. Text is written so Excel never
treats it as a formula, and characters Excel can't store are replaced.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import AsyncIterator, Iterable
from typing import Any

from api.services.lead_pipeline.ingestion import norm_key

# Columns of dograh_caller's call_results.xlsx, plus the new identifiers
RESULT_COLUMNS = [
    "lead_ref",
    "batch_id",
    "received_at",
    "finished_at",
    "business",
    "stage",
    "status",
    "status_detail",
    "phone_raw",
    "phone_e164",
    "phone_location",
    "phone_timezone",
    "verification_result",
    "verification_reason",
    "decision_result",
    "assigned_service_name",
    "best_service_name",
    "best_probability",
    "threshold_used",
    "decision_verdict",
    "decision_summary",
    "campaign_id",
    "workflow_run_id",
    "call_attempts",
    "call_status",
    "call_disposition",
    "mapped_call_disposition",
    "call_duration_s",
    "call_tags",
    "call_transferred",
    "source_lead_id",
    "legacy_lead_id",
]

# transferred_calls.xlsx: contact details first
_CONTACT_FIELDS = [
    (
        "contact_name",
        (
            "contact_name",
            "contact",
            "full_name",
            "owner_name",
            "owner",
            "contact_person",
        ),
    ),
    ("contact_title", ("contact_title", "job_title", "position", "role")),
    ("email", ("email", "email_address", "e_mail", "contact_email")),
    ("website", ("website", "web_site", "url", "site", "domain")),
    ("address", ("address", "street_address", "street", "address_line1")),
    ("city", ("city", "town")),
    ("state", ("state", "us_state", "province", "region")),
    ("postal_code", ("postal_code", "zip", "zip_code", "postcode")),
    ("category", ("category", "industry", "business_type", "type_of_business")),
]
TRANSFER_COLUMNS = (
    ["transferred_at", "business", "phone_e164"]
    + [name for name, _ in _CONTACT_FIELDS]
    + [
        "assigned_service_name",
        "campaign_id",
        "call_disposition",
        "call_duration_s",
        "collected_by_agent",
        "workflow_run_id",
        "lead_ref",
    ]
)

_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_CELL_LIMIT = 32000


def _text(value: Any) -> Any:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, str):
        value = _ILLEGAL.sub(" ", value)
        if len(value) > _CELL_LIMIT:
            value = value[:_CELL_LIMIT] + " ..."
    return value


def result_row(item: Any) -> list[Any]:
    return [_text(getattr(item, column, None)) for column in RESULT_COLUMNS]


def transfer_row(item: Any) -> list[Any]:
    lead = item.raw_payload or {}
    by_norm = {norm_key(k): k for k in lead}
    contact = {}
    for name, candidates in _CONTACT_FIELDS:
        for cand in candidates:
            key = by_norm.get(cand)
            if key is not None and lead.get(key) not in (None, "", [], {}):
                contact[name] = lead[key]
                break
    collected = item.extracted_variables or {}
    values = {
        "transferred_at": item.transferred_at,
        "business": item.business,
        "phone_e164": item.phone_e164,
        **contact,
        "assigned_service_name": item.assigned_service_name,
        "campaign_id": item.campaign_id,
        "call_disposition": item.call_disposition,
        "call_duration_s": item.call_duration_s,
        "collected_by_agent": "; ".join(f"{k}: {v}" for k, v in collected.items())
        if isinstance(collected, dict)
        else collected,
        "workflow_run_id": item.workflow_run_id,
        "lead_ref": item.lead_ref,
    }
    return [_text(values.get(column)) for column in TRANSFER_COLUMNS]


async def stream_csv(
    header: list[str], rows: AsyncIterator[list[Any]]
) -> AsyncIterator[bytes]:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    buffer.write("﻿")  # Excel opens UTF-8 CSV correctly with a BOM
    writer.writerow(header)
    async for row in rows:
        writer.writerow(
            [
                "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v
                for v in row
            ]
        )
        if buffer.tell() > 64 * 1024:
            yield buffer.getvalue().encode("utf-8")
            buffer.seek(0)
            buffer.truncate(0)
    yield buffer.getvalue().encode("utf-8")


def build_xlsx(
    header: list[str], rows: Iterable[list[Any]], sheet: str = "leads"
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(sheet)
    ws.append(header)
    for row in rows:
        out = []
        for value in row:
            if isinstance(value, str) and value.startswith("="):
                cell = WriteOnlyCell(ws, value=value)
                cell.data_type = "s"
                out.append(cell)
            else:
                out.append(value)
        ws.append(out)
    data = io.BytesIO()
    wb.save(data)
    return data.getvalue()
