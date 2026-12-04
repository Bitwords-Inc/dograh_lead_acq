"""Client for the external lead streamer (``GET /leads/next``).

Ported from dograh_caller's pull_leads.ping. The streamer stays a separate
service next to the scraper's database. IMPORTANT: it marks every lead it
returns as sent, so a pulled batch must be stored before anything else.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import httpx

from api.utils.url_security import validate_user_configured_service_url

BATCH = "batch"  # leads received
EMPTY = "empty"  # nothing new
RETRY = "retry"  # temporary problem
FATAL = "fatal"  # configuration problem


@dataclass
class PingResult:
    kind: str
    message: str = ""
    leads: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def _detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("error") or data.get("message") or data)[:200]
    except ValueError:
        pass
    return (resp.text or "").strip().replace("\n", " ")[:120]


async def _check_url(base_url: str) -> str | None:
    try:
        # Resolves the host name (blocking DNS), so off the event loop.
        await asyncio.to_thread(
            validate_user_configured_service_url,
            base_url,
            field_name="Lead streamer URL",
        )
    except Exception as exc:  # noqa: BLE001 - surfaced to the operator as text
        return f"The lead streamer URL is not allowed: {exc}"
    return None


async def ping(
    base_url: str,
    token: str,
    timeout: float,
    *,
    limit: int | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> PingResult:
    """One ``GET <base_url>/leads/next``. Never raises for HTTP/network problems."""
    if not base_url:
        return PingResult(
            FATAL, "No lead streamer URL is set in Lead Pipeline settings."
        )
    if not token:
        return PingResult(
            FATAL, "No lead streamer token is set in Lead Pipeline settings."
        )
    problem = await _check_url(base_url)
    if problem:
        return PingResult(FATAL, problem)
    url = f"{base_url.rstrip('/')}/leads/next"
    params = {"limit": int(limit)} if limit is not None else None
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=15),
            follow_redirects=False,
            transport=transport,
        ) as client:
            resp = await client.get(
                url,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
    except httpx.TimeoutException:
        return PingResult(
            RETRY,
            f"No answer from {url} within {timeout:.0f}s. If the streamer did hand out "
            "a batch, those leads are now marked as sent there; they can be re-sent with "
            "the SQL in the lead streamer README.",
        )
    except httpx.HTTPError as exc:
        return PingResult(RETRY, f"Could not reach {url}: {exc}")

    code = resp.status_code
    if code == 401:
        return PingResult(
            FATAL,
            "The streamer rejected the token (HTTP 401). The token in Lead Pipeline "
            "settings must equal STREAM_TOKEN in the streamer's .env.",
        )
    if code == 421:
        return PingResult(
            FATAL,
            f"The streamer refused the host name (HTTP 421). The streamer URL "
            f"({base_url}) must equal the streamer's PUBLIC_BASE_URL.",
        )
    if code == 404:
        return PingResult(
            RETRY,
            f"{url} does not exist (HTTP 404): the lead streamer is not running behind "
            "this address, or the reverse proxy does not forward /leads/ to it.",
        )
    if code == 503 and _detail(resp) == "schema_mismatch":
        return PingResult(
            FATAL,
            "The streamer's database tables don't match the scraper's (HTTP 503 "
            "schema_mismatch). Run `python lead_streamer.py --check` on the streamer.",
        )
    if code == 503:
        return PingResult(
            RETRY,
            f"Streamer is busy or its database is unavailable (HTTP 503: {_detail(resp)}).",
        )
    if code != 200:
        return PingResult(
            RETRY, f"Unexpected answer HTTP {code} from {url}: {_detail(resp)}"
        )

    try:
        data = resp.json()
    except ValueError:
        return PingResult(RETRY, f"{url} answered with something that is not JSON.")
    if not isinstance(data, dict):
        return PingResult(RETRY, f"Unexpected JSON from {url}: expected an object.")

    status = data.get("status")
    meta = {k: data.get(k) for k in ("served_at", "count", "new", "updated")}
    if status == "no_new_leads":
        return PingResult(
            EMPTY, str(data.get("message") or "No new leads available"), meta=meta
        )
    if status != "ok":
        return PingResult(
            RETRY, f"Unexpected status '{status}' from {url}: {_detail(resp)}"
        )
    raw = data.get("leads")
    if not isinstance(raw, list):
        return PingResult(RETRY, f"Answer from {url} has status ok but no 'leads' list")
    leads = [x for x in raw if isinstance(x, dict)]
    if not leads:
        return PingResult(
            EMPTY, "The streamer answered ok but sent no leads", meta=meta
        )
    skipped = len(raw) - len(leads)
    note = f" ({skipped} item(s) that were not objects were ignored)" if skipped else ""
    return PingResult(
        BATCH, f"Received {len(leads)} lead(s){note}", leads=leads, meta=meta
    )


async def check_health(
    base_url: str,
    timeout: float = 20,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, str]:
    """``GET /health`` - takes no leads."""
    if not base_url:
        return False, "No lead streamer URL is set."
    problem = await _check_url(base_url)
    if problem:
        return False, problem
    url = f"{base_url.rstrip('/')}/health"
    try:
        async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        return False, f"Could not reach {url}: {exc}"
    if resp.status_code == 200:
        return True, "The lead streamer is reachable."
    return False, f"{url} answered HTTP {resp.status_code}: {_detail(resp)}"


async def check_stats(
    base_url: str,
    token: str,
    timeout: float = 20,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """``GET /stats`` with the token - confirms the token without taking leads."""
    problem = await _check_url(base_url) if base_url else "No lead streamer URL is set."
    if problem:
        return False, problem, {}
    url = f"{base_url.rstrip('/')}/stats"
    try:
        async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        return False, f"Could not reach {url}: {exc}", {}
    if resp.status_code == 401:
        return False, "The streamer rejected the token (HTTP 401).", {}
    if resp.status_code != 200:
        return False, f"{url} answered HTTP {resp.status_code}: {_detail(resp)}", {}
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return (
        True,
        "The lead streamer accepts the token.",
        data if isinstance(data, dict) else {},
    )
