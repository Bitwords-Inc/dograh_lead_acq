"""Campaign source for Lead Pipeline batches (``source_type="lead-batch"``).

The campaign's ``source_id`` is ``"<batch_id>:<lead_service_id>"``. Syncing
turns that batch's qualified leads for that service into queued runs; each
queued run carries ``lead_pipeline_item_id`` in its context so every call
(and every retry, which copies the context) links back to its lead.
"""

from loguru import logger

from api.db import db_client
from api.services.campaign.source_sync import (
    CampaignSourceSyncService,
    ValidationError,
    ValidationResult,
)


class LeadBatchSyncService(CampaignSourceSyncService):
    async def validate_source(
        self,
        source_id: str,
        organization_id: int | None = None,
        *,
        require_e164: bool = True,
    ) -> ValidationResult:
        from api.services.lead_pipeline.launcher import parse_campaign_source_id

        try:
            batch_id, service_id, _zone = parse_campaign_source_id(source_id)
        except (TypeError, ValueError):
            return ValidationResult(
                is_valid=False,
                error=ValidationError(message="Invalid lead batch source id"),
            )
        if organization_id is not None:
            batch = await db_client.get_lead_batch(batch_id, organization_id)
            service = await db_client.get_lead_service(service_id, organization_id)
            if batch is None or service is None:
                return ValidationResult(
                    is_valid=False,
                    error=ValidationError(message="Lead batch or service not found"),
                )
        return ValidationResult(is_valid=True)

    async def sync_source_data(self, campaign_id: int) -> int:
        from api.services.lead_pipeline.launcher import campaign_rows

        campaign = await db_client.get_campaign_by_id(campaign_id)
        if not campaign:
            raise ValueError(f"Campaign {campaign_id} not found")
        batch_id, service_id, rows = await campaign_rows(db_client, campaign)
        created = await db_client.queue_lead_items_for_campaign(
            campaign_id,
            campaign.organization_id,
            batch_id,
            service_id,
            rows,
        )
        await db_client.update_campaign(
            campaign_id=campaign_id, source_sync_status="completed"
        )
        logger.info(
            f"Lead batch {batch_id}: queued {created} lead(s) in campaign {campaign_id}"
        )
        return created
