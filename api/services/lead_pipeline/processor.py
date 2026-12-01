"""Process one lead batch: verify numbers -> Gemini scoring -> campaigns.

Runs as an ARQ job. The batch is leased so only one worker processes it, and
only one batch per organization is processed at a time (so two batches can't
both pass the "already called" check for one number). Every stage writes its
results to the database in chunks and skips leads that are already past it,
so a crashed or timed-out job resumes where it stopped and never scores (or
bills Gemini for) the same lead twice.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from api.services.lead_pipeline.decision_maker import (
    Decision,
    DecisionMaker,
    Service,
)
from api.services.lead_pipeline.launcher import (
    LaunchBlockedError,
    launch_batch_campaigns,
)
from api.services.lead_pipeline.number_verifier import NumberVerifier, callable_numbers
from api.services.lead_pipeline.settings import LeadPipelineSettings

LEASE_SECONDS = 300
SCORE_CHUNK = 20
MAX_PROCESSING_ATTEMPTS = 3


class BatchCancelled(Exception):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def verification_fields(verification) -> dict[str, Any]:
    now = _now()
    base = {
        "phone_raw": verification.raw or None,
        "phone_e164": verification.e164,
        "phone_location": verification.location or None,
        "phone_timezone": verification.time_zone or None,
        "verification_reason": verification.reason,
        "verified_at": now,
    }
    if verification.ok:
        return {
            **base,
            "verification_result": "passed",
            "stage": "awaiting_decision",
            "status": "verified",
        }
    return {
        **base,
        "verification_result": "rejected",
        "stage": "number_rejected",
        "status": verification.reason.split(" ")[0],
        "status_detail": verification.reason,
        "is_final": True,
        "finished_at": now,
    }


def decision_fields(decision: Decision, score_only: bool) -> dict[str, Any]:
    now = _now()
    scores = [
        {
            "service_id": s.service_id,
            "service_name": s.service_name,
            "probability": s.probability,
            "reason": s.reason,
        }
        for s in decision.scores
    ]
    fields: dict[str, Any] = {
        "decided_at": now,
        "best_service_id": decision.best_service.db_id
        if decision.best_service
        else None,
        "best_service_name": decision.best_service.name
        if decision.best_service
        else None,
        "best_probability": decision.probability,
        "threshold_used": decision.threshold,
        "decision_model": decision.model,
        "decision_summary": decision.summary,
        "decision_verdict": decision.verdict,
        "service_scores": scores,
    }
    if decision.qualified:
        fields.update(
            decision_result="qualified",
            assigned_service_id=decision.service.db_id,
            assigned_service_name=decision.service.name,
        )
        if score_only:
            fields.update(
                stage="scored_qualified",
                status="scored_qualified",
                is_final=True,
                finished_at=now,
            )
        else:
            fields.update(stage="qualified_waiting", status="qualified")
    else:
        fields.update(
            decision_result="non_qualified",
            stage="non_qualified",
            status="not_interested",
            is_final=True,
            finished_at=now,
        )
    return fields


def decision_error_fields(message: str) -> dict[str, Any]:
    now = _now()
    return {
        "decided_at": now,
        "decision_result": "error",
        "stage": "decision_error",
        "status": "decision_error",
        "status_detail": message[:2000],
        "is_final": True,
        "finished_at": now,
    }


def services_for_decision(rows) -> list[Service]:
    return [
        Service(
            id=r.service_key,
            name=r.name,
            description=r.description or "",
            good_fit=r.good_fit or "",
            not_a_fit=r.not_a_fit or "",
            db_id=r.id,
            workflow_id=r.workflow_id,
        )
        for r in rows
        if r.enabled
    ]


class BatchProcessor:
    def __init__(self, db, batch_id: int, organization_id: int, *, decision_maker=None):
        self.db = db
        self.batch_id = batch_id
        self.organization_id = organization_id
        self.token = uuid.uuid4().hex
        self._decision_maker = decision_maker  # tests inject a fake

    async def _check(self) -> Any:
        """Renew the lease and stop if the batch was cancelled."""
        ok = await self.db.renew_lead_batch_lease(
            self.batch_id, self.token, LEASE_SECONDS
        )
        batch = await self.db.get_lead_batch(self.batch_id, self.organization_id)
        if not ok or batch is None:
            raise BatchCancelled("lease lost")
        if batch.cancel_requested:
            raise BatchCancelled("Stopped by a user")
        return batch

    async def _set_status(self, status: str) -> None:
        await self.db.update_lead_batch(
            self.batch_id, self.organization_id, status=status
        )

    async def run(self) -> str | None:
        batch = await self.db.claim_lead_batch(
            self.batch_id, self.organization_id, self.token, LEASE_SECONDS
        )
        if batch is None:
            logger.info(
                f"Lead batch {self.batch_id}: not claimable now (busy, done or another batch runs)"
            )
            return None
        settings = LeadPipelineSettings(**(batch.settings_snapshot or {}))
        try:
            if batch.status in ("ingested", "verifying"):
                await self._set_status("verifying")
                await self.verify(batch, settings)
                await self._set_status("scoring")
            batch = await self._check()
            if batch.status == "scoring":
                await self.score(batch, settings)
                batch = await self._check()
                await self._set_status(
                    "completed" if batch.score_only else "dispatching"
                )
                batch = await self._check()
            if batch.status == "completed":
                await self.db.release_lead_batch_lease(
                    self.batch_id, self.token, finished_at=_now()
                )
                return "completed"
            if batch.status == "dispatching":
                return await self.dispatch(batch, settings)
            await self.db.release_lead_batch_lease(self.batch_id, self.token)
            return batch.status
        except BatchCancelled as exc:
            await self.db.interrupt_unfinished_lead_items(
                self.batch_id, self.organization_id, str(exc)
            )
            await self.db.release_lead_batch_lease(
                self.batch_id, self.token, status="interrupted", finished_at=_now()
            )
            return "interrupted"
        except Exception as exc:  # noqa: BLE001 - record, then let the sweep resume
            logger.exception(f"Lead batch {self.batch_id} failed: {exc}")
            meta = dict(batch.source_meta or {})
            attempts = int(meta.get("processing_attempts") or 0) + 1
            meta["processing_attempts"] = attempts
            fields: dict[str, Any] = {
                "last_error": str(exc)[:2000],
                "source_meta": meta,
            }
            if attempts >= MAX_PROCESSING_ATTEMPTS:
                fields.update(status="failed", finished_at=_now())
            await self.db.release_lead_batch_lease(self.batch_id, self.token, **fields)
            return "failed" if attempts >= MAX_PROCESSING_ATTEMPTS else None

    # ----------------------------------------------------------------- stages

    async def verify(self, batch: Any, settings: LeadPipelineSettings) -> None:
        items = await self.db.list_lead_items_for_batch(
            self.batch_id, self.organization_id
        )
        todo = [i for i in items if i.stage == "incoming"]
        if not todo:
            return
        candidates: set[str] = set()
        per_item: dict[int, list[str]] = {}
        for item in todo:
            nums = callable_numbers(
                item.raw_payload or {}, settings.allowed_phone_regions
            )
            per_item[item.id] = nums
            candidates.update(nums)
        blocked = (
            await self.db.get_blocked_numbers(self.organization_id, candidates)
            if settings.skip_already_called
            else set()
        )
        in_flight = await self.db.get_numbers_in_flight(
            self.organization_id, candidates, exclude_batch_id=self.batch_id
        )
        verifier = NumberVerifier(
            allowed_regions=settings.allowed_phone_regions, already_called=blocked
        )
        # Numbers already chosen earlier in this batch (resume) or being called
        # by another batch count as duplicates.
        verifier._seen.update(in_flight)
        verifier._seen.update(
            i.phone_e164
            for i in items
            if i.phone_e164
            and i.stage != "incoming"
            and i.verification_result == "passed"
        )
        updates = []
        for item in todo:
            try:
                verification = verifier.verify(item.raw_payload or {})
                updates.append((item.id, verification_fields(verification)))
            except Exception as exc:  # noqa: BLE001 - one malformed lead
                updates.append(
                    (
                        item.id,
                        {
                            "verification_result": "error",
                            "verification_reason": "error",
                            "stage": "number_rejected",
                            "status": "error",
                            "status_detail": f"Number check failed: {exc}"[:2000],
                            "is_final": True,
                            "verified_at": _now(),
                            "finished_at": _now(),
                        },
                    )
                )
        for start in range(0, len(updates), 200):
            await self.db.update_lead_items(
                self.organization_id, updates[start : start + 200]
            )
        logger.info(
            f"Lead batch {self.batch_id}: verified {len(updates)} lead(s), "
            f"{sum(1 for _, f in updates if f.get('verification_result') == 'passed')} passed"
        )

    async def _build_decision_maker(
        self, settings: LeadPipelineSettings
    ) -> DecisionMaker:
        if self._decision_maker is not None:
            return self._decision_maker
        rows = await self.db.list_lead_services(self.organization_id, enabled_only=True)
        services = services_for_decision(rows)
        if not services:
            raise RuntimeError(
                "No enabled lead services: add one under Lead Pipeline > Services."
            )
        from api.services.lead_pipeline.settings import (
            load_settings,
            resolve_gemini_auth,
        )

        current = await load_settings(self.db, self.organization_id)
        auth = await resolve_gemini_auth(self.db, self.organization_id, current) or {}
        return DecisionMaker(
            services,
            threshold=settings.interest_threshold,
            api_key=auth.get("api_key", ""),
            provider=auth.get("provider", "google"),
            project_id=auth.get("project_id"),
            location=auth.get("location"),
            credentials=auth.get("credentials"),
            model=settings.gemini_model,
            thinking_level=settings.gemini_thinking_level,
            timeout_seconds=settings.gemini_timeout_seconds,
            max_attempts=settings.gemini_max_attempts,
            max_field_chars=settings.lead_max_field_chars,
            max_state_chars=settings.lead_max_state_chars,
        )

    async def score(self, batch: Any, settings: LeadPipelineSettings) -> None:
        items = await self.db.list_lead_items_for_batch(
            self.batch_id, self.organization_id, stages=["awaiting_decision"]
        )
        if not items:
            return
        maker = await self._build_decision_maker(settings)
        semaphore = asyncio.Semaphore(settings.decision_concurrency)

        async def decide(item):
            async with semaphore:
                try:
                    decision = await maker.decide(item.raw_payload or {})
                    return item.id, decision_fields(decision, batch.score_only)
                except Exception as exc:  # noqa: BLE001 - recorded, never a low score
                    return item.id, decision_error_fields(
                        f"Gemini scoring failed: {exc}"
                    )

        try:
            for start in range(0, len(items), SCORE_CHUNK):
                chunk = items[start : start + SCORE_CHUNK]
                updates = await asyncio.gather(*(decide(i) for i in chunk))
                await self.db.update_lead_items(self.organization_id, list(updates))
                await self._check()
        finally:
            if self._decision_maker is None:
                try:
                    await maker.close()
                except Exception:  # noqa: BLE001
                    pass

    async def dispatch(self, batch: Any, settings: LeadPipelineSettings) -> str:
        try:
            started = await launch_batch_campaigns(self.db, batch, settings)
        except LaunchBlockedError as exc:
            await self.db.release_lead_batch_lease(
                self.batch_id,
                self.token,
                status="failed",
                last_error=str(exc),
                finished_at=_now(),
            )
            return "failed"
        status = "dialing" if started else "completed"
        await self.db.release_lead_batch_lease(
            self.batch_id,
            self.token,
            status=status,
            last_error=None,
            finished_at=None if started else _now(),
        )
        if not started:
            from api.services.lead_pipeline.retries import create_retry_batch

            refreshed = await self.db.get_lead_batch(
                self.batch_id, self.organization_id
            )
            if refreshed is not None:
                await create_retry_batch(self.db, refreshed)
        return status


async def process_batch(db, batch_id: int, organization_id: int) -> str | None:
    return await BatchProcessor(db, batch_id, organization_id).run()
