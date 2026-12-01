"""Data access for the Lead Pipeline (lead_services, lead_batches,
lead_pipeline_items, lead_batch_campaigns).

Every method that a route can reach takes ``organization_id`` and filters by it
in the query. Methods without it are for background work (sweeps, call hooks)
and say so in their docstring.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Iterable, Optional

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from api.db.base_client import BaseDBClient
from api.db.lead_pipeline.models import (
    LeadBatchCampaignModel,
    LeadBatchModel,
    LeadPipelineItemModel,
    LeadServiceModel,
)
from api.db.models import (
    CampaignModel,
    QueuedRunModel,
    WorkflowModel,
    WorkflowRunModel,
)

ACTIVE_BATCH_STATUSES = ("ingested", "verifying", "scoring", "dispatching", "dialing")
PROCESSING_BATCH_STATUSES = ("ingested", "verifying", "scoring", "dispatching")


class LeadServiceKeyConflictError(Exception):
    """A service with this key already exists in the organization."""


class LeadPipelineClient(BaseDBClient):
    # ------------------------------------------------------------------ services

    @staticmethod
    async def _service_key_taken(
        session,
        organization_id: int,
        key: Optional[str],
        exclude_id: Optional[int] = None,
    ) -> bool:
        if not key:
            return False
        query = select(LeadServiceModel.id).where(
            LeadServiceModel.organization_id == organization_id,
            LeadServiceModel.service_key == key,
        )
        if exclude_id is not None:
            query = query.where(LeadServiceModel.id != exclude_id)
        return (await session.scalar(query)) is not None

    async def list_lead_services(
        self, organization_id: int, *, enabled_only: bool = False
    ) -> list[LeadServiceModel]:
        async with self.async_session() as session:
            query = select(LeadServiceModel).where(
                LeadServiceModel.organization_id == organization_id
            )
            if enabled_only:
                query = query.where(LeadServiceModel.enabled.is_(True))
            result = await session.execute(
                query.order_by(LeadServiceModel.sort_order, LeadServiceModel.id)
            )
            return list(result.scalars().all())

    async def get_lead_service(
        self, service_id: int, organization_id: int
    ) -> Optional[LeadServiceModel]:
        async with self.async_session() as session:
            return await session.scalar(
                select(LeadServiceModel).where(
                    LeadServiceModel.id == service_id,
                    LeadServiceModel.organization_id == organization_id,
                )
            )

    async def create_lead_service(
        self, organization_id: int, **fields: Any
    ) -> LeadServiceModel:
        async with self.async_session() as session:
            if await self._service_key_taken(
                session, organization_id, fields.get("service_key")
            ):
                raise LeadServiceKeyConflictError(
                    f"A service with key '{fields.get('service_key')}' already exists."
                )
            service = LeadServiceModel(organization_id=organization_id, **fields)
            session.add(service)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise LeadServiceKeyConflictError(
                    f"A service with key '{fields.get('service_key')}' already exists."
                ) from exc
            await session.refresh(service)
            return service

    async def update_lead_service(
        self, service_id: int, organization_id: int, **fields: Any
    ) -> Optional[LeadServiceModel]:
        async with self.async_session() as session:
            service = await session.scalar(
                select(LeadServiceModel).where(
                    LeadServiceModel.id == service_id,
                    LeadServiceModel.organization_id == organization_id,
                )
            )
            if service is None:
                return None
            if fields.get("service_key") and await self._service_key_taken(
                session, organization_id, fields["service_key"], exclude_id=service_id
            ):
                raise LeadServiceKeyConflictError(
                    f"A service with key '{fields['service_key']}' already exists."
                )
            for key, value in fields.items():
                setattr(service, key, value)
            service.updated_at = datetime.now(UTC)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise LeadServiceKeyConflictError(
                    f"A service with key '{fields.get('service_key')}' already exists."
                ) from exc
            await session.refresh(service)
            return service

    async def delete_lead_service(self, service_id: int, organization_id: int) -> bool:
        async with self.async_session() as session:
            service = await session.scalar(
                select(LeadServiceModel).where(
                    LeadServiceModel.id == service_id,
                    LeadServiceModel.organization_id == organization_id,
                )
            )
            if service is None:
                return False
            await session.delete(service)
            await session.commit()
            return True

    async def upsert_lead_service_by_key(
        self, organization_id: int, service_key: str, **fields: Any
    ) -> tuple[LeadServiceModel, bool]:
        """Create or update the service with this key. Returns (service, created)."""
        async with self.async_session() as session:
            service = await session.scalar(
                select(LeadServiceModel).where(
                    LeadServiceModel.organization_id == organization_id,
                    LeadServiceModel.service_key == service_key,
                )
            )
            created = service is None
            if created:
                service = LeadServiceModel(
                    organization_id=organization_id, service_key=service_key
                )
                session.add(service)
            for key, value in fields.items():
                setattr(service, key, value)
            service.updated_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(service)
            return service, created

    # ------------------------------------------------------------------- batches

    async def create_lead_batch_with_items(
        self,
        organization_id: int,
        batch_fields: dict[str, Any],
        items: list[dict[str, Any]],
    ) -> LeadBatchModel:
        """Insert a batch and all its leads in ONE transaction.

        Streamer leads are marked as sent by the streamer the moment it hands
        them out, so they must be stored before anything else can fail.
        Each item's ``previous_item_id`` / ``times_processed`` are linked to the
        latest earlier item with the same ``source_key`` in the organization.
        """
        async with self.async_session() as session:
            batch = LeadBatchModel(
                organization_id=organization_id,
                total_leads=len(items),
                **batch_fields,
            )
            session.add(batch)
            await session.flush()

            keys = list({i["source_key"] for i in items if i.get("source_key")})
            previous: dict[str, tuple[int, int]] = {}
            if keys:
                rows = await session.execute(
                    select(
                        LeadPipelineItemModel.source_key,
                        LeadPipelineItemModel.id,
                        LeadPipelineItemModel.times_processed,
                    )
                    .where(
                        LeadPipelineItemModel.organization_id == organization_id,
                        LeadPipelineItemModel.source_key.in_(keys),
                    )
                    .order_by(LeadPipelineItemModel.id)
                )
                for source_key, item_id, times in rows.all():
                    previous[source_key] = (item_id, times or 1)

            for position, data in enumerate(items):
                data = dict(data)
                prev = previous.get(data.get("source_key"))
                if prev and "previous_item_id" not in data:
                    data["previous_item_id"] = prev[0]
                    data["times_processed"] = prev[1] + 1
                data.setdefault("position", position)
                session.add(
                    LeadPipelineItemModel(
                        organization_id=organization_id, batch_id=batch.id, **data
                    )
                )
            await session.commit()
            await session.refresh(batch)
            return batch

    async def get_lead_batch(
        self, batch_id: int, organization_id: int
    ) -> Optional[LeadBatchModel]:
        async with self.async_session() as session:
            return await session.scalar(
                select(LeadBatchModel)
                .where(
                    LeadBatchModel.id == batch_id,
                    LeadBatchModel.organization_id == organization_id,
                )
                .execution_options(populate_existing=True)
            )

    async def get_lead_batch_by_key(
        self, organization_id: int, batch_key: str
    ) -> Optional[LeadBatchModel]:
        async with self.async_session() as session:
            return await session.scalar(
                select(LeadBatchModel).where(
                    LeadBatchModel.organization_id == organization_id,
                    LeadBatchModel.batch_key == batch_key,
                )
            )

    async def list_lead_batches(
        self, organization_id: int, *, limit: int = 50, offset: int = 0
    ) -> tuple[list[LeadBatchModel], int]:
        async with self.async_session() as session:
            total = await session.scalar(
                select(func.count(LeadBatchModel.id)).where(
                    LeadBatchModel.organization_id == organization_id
                )
            )
            result = await session.execute(
                select(LeadBatchModel)
                .where(LeadBatchModel.organization_id == organization_id)
                .order_by(LeadBatchModel.id.desc())
                .limit(limit)
                .offset(offset)
                .execution_options(populate_existing=True)
            )
            return list(result.scalars().all()), int(total or 0)

    async def list_active_lead_batches(
        self, organization_id: int
    ) -> list[LeadBatchModel]:
        async with self.async_session() as session:
            result = await session.execute(
                select(LeadBatchModel)
                .where(
                    LeadBatchModel.organization_id == organization_id,
                    LeadBatchModel.status.in_(ACTIVE_BATCH_STATUSES),
                )
                .order_by(LeadBatchModel.id)
                .execution_options(populate_existing=True)
            )
            return list(result.scalars().all())

    async def update_lead_batch(
        self, batch_id: int, organization_id: int, **fields: Any
    ) -> Optional[LeadBatchModel]:
        async with self.async_session() as session:
            result = await session.execute(
                update(LeadBatchModel)
                .where(
                    LeadBatchModel.id == batch_id,
                    LeadBatchModel.organization_id == organization_id,
                )
                .values(updated_at=datetime.now(UTC), **fields)
                .returning(LeadBatchModel)
                .execution_options(synchronize_session=False)
            )
            batch = result.scalar_one_or_none()
            await session.commit()
            if batch is not None:
                await session.refresh(batch)
            return batch

    async def complete_dialing_lead_batch(
        self, batch_id: int, organization_id: int, *, status: str = "completed"
    ) -> Optional[LeadBatchModel]:
        """dialing -> completed (or interrupted), once. Concurrent callers get None."""
        now = datetime.now(UTC)
        async with self.async_session() as session:
            result = await session.execute(
                update(LeadBatchModel)
                .where(
                    LeadBatchModel.id == batch_id,
                    LeadBatchModel.organization_id == organization_id,
                    LeadBatchModel.status == "dialing",
                )
                .values(status=status, finished_at=now, updated_at=now)
                .returning(LeadBatchModel)
                .execution_options(synchronize_session=False)
            )
            batch = result.scalar_one_or_none()
            await session.commit()
            if batch is not None:
                await session.refresh(batch)
            return batch

    async def has_interrupted_lead_items(
        self, batch_id: int, organization_id: int
    ) -> bool:
        async with self.async_session() as session:
            return bool(
                await session.scalar(
                    select(
                        select(LeadPipelineItemModel.id)
                        .where(
                            LeadPipelineItemModel.batch_id == batch_id,
                            LeadPipelineItemModel.organization_id == organization_id,
                            LeadPipelineItemModel.stage == "interrupted",
                        )
                        .exists()
                    )
                )
            )

    async def claim_lead_batch(
        self,
        batch_id: int,
        organization_id: int,
        token: str,
        lease_seconds: int,
    ) -> Optional[LeadBatchModel]:
        """Lease a batch for processing (verify -> score -> dispatch).

        Only one batch per organization is processed at a time, so two batches
        can never both pass the "already called" check for the same number.
        """
        now = datetime.now(UTC)
        other_leased = (
            select(LeadBatchModel.id)
            .where(
                LeadBatchModel.organization_id == organization_id,
                LeadBatchModel.id != batch_id,
                LeadBatchModel.status.in_(PROCESSING_BATCH_STATUSES),
                LeadBatchModel.lease_until.is_not(None),
                LeadBatchModel.lease_until > now,
            )
            .exists()
        )
        async with self.async_session() as session:
            result = await session.execute(
                update(LeadBatchModel)
                .where(
                    LeadBatchModel.id == batch_id,
                    LeadBatchModel.organization_id == organization_id,
                    LeadBatchModel.status.in_(PROCESSING_BATCH_STATUSES),
                    or_(
                        LeadBatchModel.lease_until.is_(None),
                        LeadBatchModel.lease_until <= now,
                        LeadBatchModel.lease_token == token,
                    ),
                    ~other_leased,
                )
                .values(
                    lease_token=token,
                    lease_until=now + timedelta(seconds=lease_seconds),
                    started_at=func.coalesce(LeadBatchModel.started_at, now),
                    updated_at=now,
                )
                .returning(LeadBatchModel)
                .execution_options(synchronize_session=False)
            )
            batch = result.scalar_one_or_none()
            await session.commit()
            if batch is not None:
                await session.refresh(batch)
            return batch

    async def renew_lead_batch_lease(
        self, batch_id: int, token: str, lease_seconds: int
    ) -> bool:
        """Extend a lease this worker holds (background work)."""
        now = datetime.now(UTC)
        async with self.async_session() as session:
            result = await session.execute(
                update(LeadBatchModel)
                .where(
                    LeadBatchModel.id == batch_id, LeadBatchModel.lease_token == token
                )
                .values(
                    lease_until=now + timedelta(seconds=lease_seconds), updated_at=now
                )
            )
            await session.commit()
            return bool(result.rowcount)

    async def release_lead_batch_lease(
        self, batch_id: int, token: str, **fields: Any
    ) -> None:
        """Drop the lease, optionally setting fields (background work)."""
        async with self.async_session() as session:
            await session.execute(
                update(LeadBatchModel)
                .where(
                    LeadBatchModel.id == batch_id, LeadBatchModel.lease_token == token
                )
                .values(
                    lease_token=None,
                    lease_until=None,
                    updated_at=datetime.now(UTC),
                    **fields,
                )
            )
            await session.commit()

    async def get_resumable_lead_batches(self) -> list[tuple[int, int]]:
        """(batch_id, organization_id) of processing batches with no live lease
        (a worker died, or the job was lost). Background work, all organizations."""
        now = datetime.now(UTC)
        async with self.async_session() as session:
            rows = await session.execute(
                select(LeadBatchModel.id, LeadBatchModel.organization_id)
                .where(
                    LeadBatchModel.status.in_(PROCESSING_BATCH_STATUSES),
                    LeadBatchModel.cancel_requested.is_(False),
                    or_(
                        LeadBatchModel.lease_until.is_(None),
                        LeadBatchModel.lease_until <= now,
                    ),
                    # Give a freshly created batch's own job time to start.
                    LeadBatchModel.updated_at <= now - timedelta(minutes=2),
                )
                .order_by(LeadBatchModel.id)
            )
            return [(r[0], r[1]) for r in rows.all()]

    async def get_dialing_lead_batches(self) -> list[tuple[int, int]]:
        """(batch_id, organization_id) of batches whose calls are running.
        Background work, all organizations."""
        async with self.async_session() as session:
            rows = await session.execute(
                select(LeadBatchModel.id, LeadBatchModel.organization_id).where(
                    LeadBatchModel.status == "dialing"
                )
            )
            return [(r[0], r[1]) for r in rows.all()]

    # ---------------------------------------------------------- batch campaigns

    async def create_lead_batch_campaign(
        self,
        organization_id: int,
        batch_id: int,
        lead_service_id: Optional[int],
        campaign_id: int,
    ) -> LeadBatchCampaignModel:
        async with self.async_session() as session:
            row = LeadBatchCampaignModel(
                organization_id=organization_id,
                batch_id=batch_id,
                lead_service_id=lead_service_id,
                campaign_id=campaign_id,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def list_lead_batch_campaigns(
        self, batch_id: int, organization_id: int
    ) -> list[tuple[LeadBatchCampaignModel, CampaignModel]]:
        async with self.async_session() as session:
            rows = await session.execute(
                select(LeadBatchCampaignModel, CampaignModel)
                .join(
                    CampaignModel,
                    CampaignModel.id == LeadBatchCampaignModel.campaign_id,
                )
                .where(
                    LeadBatchCampaignModel.batch_id == batch_id,
                    LeadBatchCampaignModel.organization_id == organization_id,
                    CampaignModel.organization_id == organization_id,
                )
                .order_by(LeadBatchCampaignModel.id)
            )
            return [(r[0], r[1]) for r in rows.all()]

    async def get_lead_batch_campaign_by_campaign(
        self, campaign_id: int
    ) -> Optional[LeadBatchCampaignModel]:
        """The batch link of a campaign (campaign source sync; background work)."""
        async with self.async_session() as session:
            return await session.scalar(
                select(LeadBatchCampaignModel).where(
                    LeadBatchCampaignModel.campaign_id == campaign_id
                )
            )

    # --------------------------------------------------------------------- items

    async def get_lead_item(
        self, item_id: int, organization_id: int
    ) -> Optional[LeadPipelineItemModel]:
        async with self.async_session() as session:
            return await session.scalar(
                select(LeadPipelineItemModel)
                .where(
                    LeadPipelineItemModel.id == item_id,
                    LeadPipelineItemModel.organization_id == organization_id,
                )
                .execution_options(populate_existing=True)
            )

    async def list_lead_items_for_batch(
        self,
        batch_id: int,
        organization_id: int,
        *,
        stages: Optional[Iterable[str]] = None,
        assigned_service_id: Optional[int] = None,
    ) -> list[LeadPipelineItemModel]:
        async with self.async_session() as session:
            query = select(LeadPipelineItemModel).where(
                LeadPipelineItemModel.batch_id == batch_id,
                LeadPipelineItemModel.organization_id == organization_id,
            )
            if stages is not None:
                query = query.where(LeadPipelineItemModel.stage.in_(list(stages)))
            if assigned_service_id is not None:
                query = query.where(
                    LeadPipelineItemModel.assigned_service_id == assigned_service_id
                )
            result = await session.execute(
                query.order_by(
                    LeadPipelineItemModel.position, LeadPipelineItemModel.id
                ).execution_options(populate_existing=True)
            )
            return list(result.scalars().all())

    async def update_lead_items(
        self, organization_id: int, updates: list[tuple[int, dict[str, Any]]]
    ) -> None:
        """Apply per-item field updates in one transaction."""
        if not updates:
            return
        now = datetime.now(UTC)
        async with self.async_session() as session:
            for item_id, fields in updates:
                await session.execute(
                    update(LeadPipelineItemModel)
                    .where(
                        LeadPipelineItemModel.id == item_id,
                        LeadPipelineItemModel.organization_id == organization_id,
                    )
                    .values(updated_at=now, **fields)
                )
            await session.commit()

    async def get_blocked_numbers(
        self, organization_id: int, numbers: Iterable[str]
    ) -> set[str]:
        """Numbers in ``numbers`` that must never be dialed again in this org."""
        numbers = list({n for n in numbers if n})
        if not numbers:
            return set()
        async with self.async_session() as session:
            rows = await session.execute(
                select(LeadPipelineItemModel.phone_e164)
                .where(
                    LeadPipelineItemModel.organization_id == organization_id,
                    LeadPipelineItemModel.blocks_redial.is_(True),
                    LeadPipelineItemModel.phone_e164.in_(numbers),
                )
                .distinct()
            )
            return {r[0] for r in rows.all()}

    async def get_numbers_in_flight(
        self, organization_id: int, numbers: Iterable[str], exclude_batch_id: int
    ) -> set[str]:
        """Numbers already queued or being called by another batch in this org."""
        numbers = list({n for n in numbers if n})
        if not numbers:
            return set()
        async with self.async_session() as session:
            rows = await session.execute(
                select(LeadPipelineItemModel.phone_e164)
                .where(
                    LeadPipelineItemModel.organization_id == organization_id,
                    LeadPipelineItemModel.batch_id != exclude_batch_id,
                    LeadPipelineItemModel.stage.in_(["qualified_waiting", "calling"]),
                    LeadPipelineItemModel.phone_e164.in_(numbers),
                )
                .distinct()
            )
            return {r[0] for r in rows.all()}

    async def interrupt_unfinished_lead_items(
        self, batch_id: int, organization_id: int, reason: str
    ) -> int:
        """Mark every non-final item of a batch as interrupted.

        Leads already handed to a campaign ('calling') are left alone: their
        calls may be in progress and the reconciler settles them.
        """
        now = datetime.now(UTC)
        async with self.async_session() as session:
            result = await session.execute(
                update(LeadPipelineItemModel)
                .where(
                    LeadPipelineItemModel.batch_id == batch_id,
                    LeadPipelineItemModel.organization_id == organization_id,
                    LeadPipelineItemModel.is_final.is_(False),
                    LeadPipelineItemModel.stage != "calling",
                )
                .values(
                    stage="interrupted",
                    status="interrupted",
                    status_detail=reason,
                    is_final=True,
                    finished_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
            return int(result.rowcount or 0)

    async def count_unfinished_lead_items(
        self, batch_id: int, organization_id: int
    ) -> int:
        async with self.async_session() as session:
            return int(
                await session.scalar(
                    select(func.count(LeadPipelineItemModel.id)).where(
                        LeadPipelineItemModel.batch_id == batch_id,
                        LeadPipelineItemModel.organization_id == organization_id,
                        LeadPipelineItemModel.is_final.is_(False),
                    )
                )
                or 0
            )

    async def queue_lead_items_for_campaign(
        self,
        campaign_id: int,
        organization_id: int,
        batch_id: int,
        lead_service_id: Optional[int],
        rows: list[tuple[int, str, dict[str, Any]]],
    ) -> int:
        """Create the campaign's queued_runs and move the leads to 'calling'.

        ``rows`` is [(item_id, source_uuid, context_variables)]. Runs in one
        transaction and skips leads already queued, so a re-run of the
        campaign's source sync cannot queue a lead twice.
        """
        now = datetime.now(UTC)
        async with self.async_session() as session:
            campaign = await session.scalar(
                select(CampaignModel).where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                )
            )
            if campaign is None:
                raise ValueError(f"Campaign {campaign_id} not found")
            ids = [r[0] for r in rows]
            waiting = set()
            if ids:
                result = await session.execute(
                    select(LeadPipelineItemModel.id).where(
                        LeadPipelineItemModel.id.in_(ids),
                        LeadPipelineItemModel.organization_id == organization_id,
                        LeadPipelineItemModel.batch_id == batch_id,
                        LeadPipelineItemModel.stage == "qualified_waiting",
                    )
                )
                waiting = {r[0] for r in result.all()}
            created = 0
            for item_id, source_uuid, context in rows:
                if item_id not in waiting:
                    continue
                queued = QueuedRunModel(
                    campaign_id=campaign_id,
                    source_uuid=source_uuid,
                    context_variables=context,
                    state="queued",
                )
                session.add(queued)
                await session.flush()
                await session.execute(
                    update(LeadPipelineItemModel)
                    .where(LeadPipelineItemModel.id == item_id)
                    .values(
                        stage="calling",
                        status="queued",
                        campaign_id=campaign_id,
                        queued_run_id=queued.id,
                        queued_at=now,
                        updated_at=now,
                    )
                )
                created += 1
            await session.execute(
                update(LeadBatchCampaignModel)
                .where(LeadBatchCampaignModel.campaign_id == campaign_id)
                .values(total_queued=LeadBatchCampaignModel.total_queued + created)
            )
            await session.execute(
                update(CampaignModel)
                .where(CampaignModel.id == campaign_id)
                .values(
                    total_rows=func.coalesce(CampaignModel.total_rows, 0) + created,
                    updated_at=now,
                )
            )
            await session.commit()
            return created

    async def cancel_queued_lead_runs(
        self, organization_id: int, item_id: int, campaign_id: int
    ) -> int:
        """Withdraw a lead's not-yet-dialed queue rows from its campaign (on Stop),
        so resuming that campaign later can never dial it a second time."""
        async with self.async_session() as session:
            owned = select(CampaignModel.id).where(
                CampaignModel.id == campaign_id,
                CampaignModel.organization_id == organization_id,
            )
            result = await session.execute(
                update(QueuedRunModel)
                .where(
                    QueuedRunModel.campaign_id.in_(owned),
                    QueuedRunModel.state == "queued",
                    QueuedRunModel.context_variables[
                        "lead_pipeline_item_id"
                    ].as_string()
                    == str(item_id),
                )
                .values(state="failed", retry_reason="lead_pipeline_stopped")
            )
            await session.commit()
            return int(result.rowcount or 0)

    async def get_lead_item_call_runs(
        self, item_id: int, campaign_id: int
    ) -> tuple[list[QueuedRunModel], list[WorkflowRunModel]]:
        """Every queued run (original + retries) and workflow run of one lead in
        one campaign. Background work: the caller has already scoped the item."""
        async with self.async_session() as session:
            queued = await session.execute(
                select(QueuedRunModel)
                .where(
                    QueuedRunModel.campaign_id == campaign_id,
                    QueuedRunModel.context_variables[
                        "lead_pipeline_item_id"
                    ].as_string()
                    == str(item_id),
                )
                .order_by(QueuedRunModel.retry_count, QueuedRunModel.id)
            )
            queued_runs = list(queued.scalars().all())
            if not queued_runs:
                return [], []
            runs = await session.execute(
                select(WorkflowRunModel)
                .where(
                    WorkflowRunModel.campaign_id == campaign_id,
                    WorkflowRunModel.queued_run_id.in_([q.id for q in queued_runs]),
                )
                .order_by(WorkflowRunModel.id)
            )
            return queued_runs, list(runs.scalars().all())

    async def get_lead_item_for_run(
        self, item_id: int, campaign_id: int
    ) -> Optional[LeadPipelineItemModel]:
        """The lead a campaign call belongs to; the campaign must match.
        Background work (call completion hooks)."""
        async with self.async_session() as session:
            return await session.scalar(
                select(LeadPipelineItemModel)
                .join(
                    CampaignModel, CampaignModel.id == LeadPipelineItemModel.campaign_id
                )
                .where(
                    LeadPipelineItemModel.id == item_id,
                    LeadPipelineItemModel.campaign_id == campaign_id,
                    CampaignModel.organization_id
                    == LeadPipelineItemModel.organization_id,
                )
            )

    async def list_calling_lead_items(
        self,
        *,
        batch_id: Optional[int] = None,
        organization_id: Optional[int] = None,
        limit: int = 500,
    ) -> list[LeadPipelineItemModel]:
        """Leads in 'calling'. Without arguments: all organizations (sweep)."""
        async with self.async_session() as session:
            query = select(LeadPipelineItemModel).where(
                LeadPipelineItemModel.stage == "calling"
            )
            if batch_id is not None:
                query = query.where(LeadPipelineItemModel.batch_id == batch_id)
            if organization_id is not None:
                query = query.where(
                    LeadPipelineItemModel.organization_id == organization_id
                )
            result = await session.execute(
                query.order_by(LeadPipelineItemModel.updated_at).limit(limit)
            )
            return list(result.scalars().all())

    # ------------------------------------------------------------------ queries

    def _item_filters(
        self,
        organization_id: int,
        batch_id: Optional[int],
        view: Optional[str],
        service_id: Optional[int],
        search: Optional[str],
    ) -> list:
        f = LeadPipelineItemModel
        filters = [f.organization_id == organization_id]
        if batch_id is not None:
            filters.append(f.batch_id == batch_id)
        if service_id is not None:
            filters.append(
                or_(
                    f.assigned_service_id == service_id, f.best_service_id == service_id
                )
            )
        if search:
            like = f"%{search.strip()}%"
            filters.append(
                or_(
                    f.business.ilike(like),
                    f.phone_e164.ilike(like),
                    f.lead_ref.ilike(like),
                    f.source_lead_id.ilike(like),
                )
            )
        views = {
            "incoming": f.stage == "incoming",
            "verified": f.verification_result == "passed",
            "number_rejected": f.stage == "number_rejected",
            "awaiting_decision": f.stage == "awaiting_decision",
            "qualified": f.decision_result == "qualified",
            "non_qualified": f.stage == "non_qualified",
            "decision_error": f.stage == "decision_error",
            "calling": f.stage.in_(["qualified_waiting", "calling"]),
            "call_finished": f.stage == "call_finished",
            "called": f.call_status == "called",
            "call_failed": f.call_status.in_(["call_failed", "call_timeout"]),
            "transferred": f.call_transferred.is_(True),
            "not_sent": f.stage == "not_sent",
            "scored_qualified": f.stage == "scored_qualified",
            "interrupted": f.stage == "interrupted",
        }
        if view and view in views:
            filters.append(views[view])
        return filters

    async def search_lead_items(
        self,
        organization_id: int,
        *,
        batch_id: Optional[int] = None,
        view: Optional[str] = None,
        service_id: Optional[int] = None,
        search: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[LeadPipelineItemModel], int]:
        filters = self._item_filters(
            organization_id, batch_id, view, service_id, search
        )
        async with self.async_session() as session:
            total = await session.scalar(
                select(func.count(LeadPipelineItemModel.id)).where(and_(*filters))
            )
            result = await session.execute(
                select(LeadPipelineItemModel)
                .where(and_(*filters))
                .order_by(LeadPipelineItemModel.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(result.scalars().all()), int(total or 0)

    async def iter_lead_items_for_export(
        self,
        organization_id: int,
        *,
        batch_id: Optional[int] = None,
        view: Optional[str] = None,
        service_id: Optional[int] = None,
        search: Optional[str] = None,
        chunk: int = 1000,
    ):
        """Yield matching items in chunks (oldest first) for CSV/XLSX export."""
        filters = self._item_filters(
            organization_id, batch_id, view, service_id, search
        )
        last_id = 0
        while True:
            async with self.async_session() as session:
                result = await session.execute(
                    select(LeadPipelineItemModel)
                    .where(and_(*filters), LeadPipelineItemModel.id > last_id)
                    .order_by(LeadPipelineItemModel.id)
                    .limit(chunk)
                )
                rows = list(result.scalars().all())
            if not rows:
                return
            for row in rows:
                yield row
            last_id = rows[-1].id

    async def get_lead_pipeline_counts(
        self, organization_id: int, *, batch_id: Optional[int] = None
    ) -> dict[str, int]:
        """Counts for the dashboard flow (one query)."""
        f = LeadPipelineItemModel

        def n(condition):
            return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

        filters = [f.organization_id == organization_id]
        if batch_id is not None:
            filters.append(f.batch_id == batch_id)
        async with self.async_session() as session:
            row = (
                await session.execute(
                    select(
                        func.count(f.id).label("total"),
                        n(f.stage == "incoming").label("incoming"),
                        n(f.verification_result == "passed").label("verified"),
                        n(f.stage == "number_rejected").label("number_rejected"),
                        n(f.stage == "awaiting_decision").label("awaiting_decision"),
                        n(f.decision_result == "qualified").label("qualified"),
                        n(f.stage == "non_qualified").label("non_qualified"),
                        n(f.stage == "decision_error").label("decision_error"),
                        n(f.stage == "qualified_waiting").label("qualified_waiting"),
                        n(f.stage == "calling").label("calling"),
                        n(f.stage == "call_finished").label("call_finished"),
                        n(f.call_status == "called").label("called"),
                        n(f.call_status.in_(["call_failed", "call_timeout"])).label(
                            "call_failed"
                        ),
                        n(f.call_transferred.is_(True)).label("transferred"),
                        n(f.stage == "not_sent").label("not_sent"),
                        n(f.stage == "scored_qualified").label("scored_qualified"),
                        n(f.stage == "interrupted").label("interrupted"),
                    ).where(and_(*filters))
                )
            ).one()
            return {k: int(v or 0) for k, v in row._mapping.items()}

    async def get_lead_service_counts(
        self, organization_id: int, *, batch_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Qualified / called / transferred per assigned service."""
        f = LeadPipelineItemModel
        filters = [
            f.organization_id == organization_id,
            f.assigned_service_name.is_not(None),
        ]
        if batch_id is not None:
            filters.append(f.batch_id == batch_id)
        async with self.async_session() as session:
            rows = await session.execute(
                select(
                    f.assigned_service_id,
                    f.assigned_service_name,
                    func.count(f.id),
                    func.coalesce(
                        func.sum(case((f.call_status == "called", 1), else_=0)), 0
                    ),
                    func.coalesce(
                        func.sum(case((f.call_transferred.is_(True), 1), else_=0)), 0
                    ),
                )
                .where(and_(*filters))
                .group_by(f.assigned_service_id, f.assigned_service_name)
                .order_by(f.assigned_service_name)
            )
            return [
                {
                    "service_id": r[0],
                    "service_name": r[1],
                    "qualified": int(r[2] or 0),
                    "called": int(r[3] or 0),
                    "transferred": int(r[4] or 0),
                }
                for r in rows.all()
            ]

    # ---------------------------------------------------------------- dashboard

    async def list_lead_items_for_dashboard(
        self, organization_id: int, *, batch_id: Optional[int] = None
    ) -> list[LeadPipelineItemModel]:
        """Every lead of the org (or of one batch), oldest first."""
        async with self.async_session() as session:
            query = select(LeadPipelineItemModel).where(
                LeadPipelineItemModel.organization_id == organization_id
            )
            if batch_id is not None:
                query = query.where(LeadPipelineItemModel.batch_id == batch_id)
            result = await session.execute(
                query.order_by(LeadPipelineItemModel.id).execution_options(
                    populate_existing=True
                )
            )
            return list(result.scalars().all())

    async def get_lead_dashboard_runs(
        self, organization_id: int, run_ids: Iterable[int]
    ) -> dict[int, dict[str, Any]]:
        """The call records the dashboard shows, for runs in this org's campaigns."""
        run_ids = list({int(r) for r in run_ids if r})
        if not run_ids:
            return {}
        async with self.async_session() as session:
            rows = await session.execute(
                select(
                    WorkflowRunModel.id,
                    WorkflowRunModel.name,
                    WorkflowRunModel.mode,
                    WorkflowRunModel.created_at,
                    WorkflowRunModel.is_completed,
                    WorkflowRunModel.workflow_id,
                    WorkflowRunModel.gathered_context,
                    WorkflowRunModel.recording_url,
                    WorkflowRunModel.transcript_url,
                    WorkflowRunModel.annotations,
                )
                .join(CampaignModel, CampaignModel.id == WorkflowRunModel.campaign_id)
                .where(
                    WorkflowRunModel.id.in_(run_ids),
                    CampaignModel.organization_id == organization_id,
                )
            )
            return {r.id: dict(r._mapping) for r in rows.all()}

    async def get_lead_dashboard_campaigns(
        self, organization_id: int, campaign_ids: Iterable[int]
    ) -> dict[int, dict[str, Any]]:
        """Campaign name, agent id and agent name for the dashboard."""
        campaign_ids = list({int(c) for c in campaign_ids if c})
        if not campaign_ids:
            return {}
        async with self.async_session() as session:
            rows = await session.execute(
                select(
                    CampaignModel.id,
                    CampaignModel.name,
                    CampaignModel.workflow_id,
                    WorkflowModel.name.label("workflow_name"),
                )
                .join(WorkflowModel, WorkflowModel.id == CampaignModel.workflow_id)
                .where(
                    CampaignModel.id.in_(campaign_ids),
                    CampaignModel.organization_id == organization_id,
                )
            )
            return {r.id: dict(r._mapping) for r in rows.all()}

    async def get_lead_items_by_legacy_ids(
        self, organization_id: int, legacy_ids: Iterable[str]
    ) -> dict[str, LeadPipelineItemModel]:
        legacy_ids = list(set(legacy_ids))
        if not legacy_ids:
            return {}
        async with self.async_session() as session:
            result = await session.execute(
                select(LeadPipelineItemModel).where(
                    LeadPipelineItemModel.organization_id == organization_id,
                    LeadPipelineItemModel.legacy_lead_id.in_(legacy_ids),
                )
            )
            return {i.legacy_lead_id: i for i in result.scalars().all()}

    async def get_workflow_run_ids_in_org(
        self, organization_id: int, run_ids: Iterable[int]
    ) -> set[int]:
        """Which of these workflow run ids exist in this organization (legacy import)."""
        run_ids = list({int(r) for r in run_ids})
        if not run_ids:
            return set()
        async with self.async_session() as session:
            rows = await session.execute(
                select(WorkflowRunModel.id)
                .join(CampaignModel, CampaignModel.id == WorkflowRunModel.campaign_id)
                .where(
                    WorkflowRunModel.id.in_(run_ids),
                    CampaignModel.organization_id == organization_id,
                )
            )
            return {r[0] for r in rows.all()}
