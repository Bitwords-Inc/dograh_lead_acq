# Lead Pipeline

Lead acquisition built into Dograh. It replaces the standalone `dograh_caller`:
its Excel files, `services.yaml`, `pulled_batches/*.json`, dashboard and HTTP
polling are now Postgres tables, ARQ jobs, Dograh campaigns and the
**Lead Pipeline** pages in the UI (sidebar → Lead Pipeline).

```
streamer pull / .xlsx .csv .json upload / POST /runs/leads
        │  one transaction: lead_batches + lead_pipeline_items
        ▼
 process_lead_batch (ARQ, leased, resumable)
   1. number verifier  (US-only, fax never called, never redial a reached number)
   2. Gemini scoring   (one request per lead, all services; code applies the threshold)
   3. one campaign per (batch, service, lead time zone), source_type "lead-batch",
      held to calling hours (default 9 AM-7 PM weekdays, the lead's own time)
        │  Dograh's source sync turns waiting leads into queued_runs
        ▼
 Dograh campaign engine dials (retries, concurrency, telephony as usual)
        │
        ▼
 reconciler: workflow completion step + unconnected status callback + 1-min sweep
   → lead's call result, blocks_redial, batch completion, follow-up retry batch
```

## Where things are

Everything for the Lead Pipeline backend lives in `api/services/lead_pipeline/`
and `api/db/lead_pipeline/`, with tests in `api/tests/lead_pipeline/` and UI in
`ui/src/components/lead-pipeline/`.

| What | Where |
|---|---|
| Tables | `api/db/lead_pipeline/models.py` (`LeadServiceModel`, `LeadBatchModel`, `LeadPipelineItemModel`, `LeadBatchCampaignModel`), registered in `api/db/models.py`, migration `b8c4e2a7d913` |
| Queries (all SQL) | `api/db/lead_pipeline/client.py` (`LeadPipelineClient` mixin) |
| Settings (was `.env`) | `api/services/lead_pipeline/settings.py`, org config key `LEAD_PIPELINE_CONFIG` |
| Ported caller logic | `lead_fields.py`, `number_verifier.py`, `decision_maker.py`, `call_context.py` |
| Batch processing | `processor.py`, `runs.py` (start / stop / chain / resume), `retries.py` |
| Campaigns | `launcher.py`, `campaign_source.py` (`LeadBatchSyncService`) |
| Call results | `outcome.py` (pure rules), `reconciler.py` (reconciliation + sweep) |
| Core entry points | `hooks.py` (the only functions core Dograh calls) |
| Calling agents | `agent_templates.py` (Built to Close scripts), `agents.py`, `seed/services.yaml` |
| Excel in / out | `ingestion.py` (uploads), `exporter.py` (downloads), `legacy_importer.py` |
| API | `api/services/lead_pipeline/routes.py` + `schemas.py` → `/api/v1/lead-pipeline/*` |
| Jobs | `api/services/lead_pipeline/tasks.py` (`process_lead_batch`, `pull_lead_batch`, cron `sweep_lead_pipeline`) |
| Import script | `api/services/lead_pipeline/scripts/import_dograh_caller_data.py` |
| UI | `ui/src/components/lead-pipeline/` (`api.ts`, `dashboard/`, `pages/`, `index.ts`), routed via thin wrappers in `ui/src/app/lead-pipeline/` |

## Module boundary

Core Dograh only points into the module through these short `# Lead Pipeline module`
/ `// Lead Pipeline module` lines (enforced by `api/tests/lead_pipeline/test_module_boundary.py`):

| Core file | Pointer / entry point |
|---|---|
| `api/db/models.py` | End-of-file import from `api.db.lead_pipeline.models` so `Base.metadata` sees the 4 tables |
| `api/db/db_client.py` | `LeadPipelineClient` mixin imported from `api.db.lead_pipeline` |
| `api/routes/main.py` | Includes `router` from `api.services.lead_pipeline.routes` |
| `api/tasks/arq.py` | Registers `process_lead_batch`, `pull_lead_batch`, `sweep_lead_pipeline` from `api.services.lead_pipeline.tasks` |
| `api/tasks/function_names.py` | Job-name constants (`PROCESS_LEAD_BATCH`, `PULL_LEAD_BATCH`) |
| `api/enums.py` | Org config keys (`LEAD_PIPELINE_CONFIG`, `LEAD_PIPELINE_RUNNER`) |
| `api/services/campaign/source_sync_factory.py` | Maps `"lead-batch"` to `LeadBatchSyncService` from `api.services.lead_pipeline.campaign_source` |
| `api/tasks/workflow_completion.py` | Completion step `"lead_pipeline"` calls `hooks.on_workflow_run_completed` |
| `api/services/telephony/status_processor.py` | Unconnected terminal status calls `hooks.on_call_status_unconnected` |
| `api/services/campaign/campaign_call_dispatcher.py` | Dispatch / failure / recovery call `hooks.on_campaign_call_dispatched`, `hooks.on_queued_run_failed`, `hooks.on_campaign_call_finished`, `hooks.on_stale_dispatch_recovered` |
| `api/services/campaign/campaign_orchestrator.py` | Campaign completion calls `hooks.on_campaign_completed` |
| `api/alembic/versions/b8c4e2a7d913_add_lead_pipeline_tables.py` | Alembic migration for the 4 `lead_*` tables |
| `ui/src/app/lead-pipeline/**/page.tsx` | One-line re-exports from `@/components/lead-pipeline/pages/*` |
| `ui/src/components/layout/AppSidebar.tsx` | Sidebar entry for `/lead-pipeline` |
| `ui/src/app/campaigns/[campaignId]/page.tsx` | "Open lead batch" link to `/lead-pipeline?batch=...` |

The 1-minute `sweep_lead_pipeline` cron catches anything a hook misses, so the
non-completion hooks stay best-effort and never interrupt Dograh's campaign or
telephony paths.

## Safety rules (kept from dograh_caller)

- Nothing is pulled or called until someone starts a batch. Streamer leads
  are stored in one transaction before any work, because the streamer marks
  them as sent when it hands them out. `preflight()` checks services, the
  Gemini key and telephony **before** pulling.
- A number that was answered, transferred, or dialed with an unknown result
  (`blocks_redial`) is never dialed again by any batch in the organization.
  A number that reached nobody (busy, no answer, voicemail…) is not blocked.
- Only one batch per organization is verified/scored at a time.
- A Gemini failure is `decision_error`, never a low score; it can be re-scored.
- Stop pauses the batch's campaigns; calls already on the line finish and are
  recorded; leads not yet dialed become `interrupted` and can be resumed.
- Score-only batches never create a campaign.

## Services and calling agents

`seed/services.yaml` holds the standard services: **Draftliner**, **Paradise
Estimating** and **Growth Engine**. Lead Pipeline → Services → *Load standard
services* adds the ones an organization is missing (it never changes existing
ones); they start disabled because they have no agent yet.

*Create course agent* builds a Dograh agent for a service from the
"Built to Close" calling course (`agent_templates.py`) and turns the service on:

- a global node with the course's rules: one question at a time, mirror and
  label, honest that it is an AI and that the call is recorded, never quote a
  price/rate/turnaround, never promise wins, never say "free", stop and mark
  do-not-call when asked, and the objection answers;
- a first-call node with the seven steps (open, up-front contract, situation,
  how they do it now, make it real, prescribe, next step); Growth Engine asks
  the 8 facts and says no to the monthly program when the contractor can't
  staff/insure what they win or carry a retainer;
- a wrap-up node that confirms the next step with a time and extracts the
  facts in the contractor's words;
- call outcomes from the course's logging table: `drawings_coming`,
  `walkthrough_booked`, `callback_set`, `not_now`, `not_interested`,
  `do_not_call`, `wrong_number`, `voicemail_detected`.

Lead fields in the prompts all have fallbacks (`{{company | their company}}`),
so a lead is never left out for a missing city or name. The closer's name
(default Ryan) and the calling hours are in Lead Pipeline → Settings. The agent
uses the organization's default voice and models: review it in Agents before
calling real leads.

## Deploying (for DevOps)

No new containers or services. The change ships in the existing API, ARQ
worker and UI images.

1. **Python packages**: `api/requirements.txt` adds `phonenumbers`, `openpyxl`
   and `PyYAML`; rebuild the API/worker image.
2. **Migration** `b8c4e2a7d913` (after `f3a9c21b7e40`) creates the four
   `lead_*` tables. It only adds tables. Run the normal `./scripts/migrate.sh`;
   an older database applies every migration it is behind in order.
   Rollback: `alembic downgrade f3a9c21b7e40` drops the four tables (and
   their data).
3. **Restart the ARQ worker** with the API: it registers `process_lead_batch`,
   `pull_lead_batch` and the 1-minute cron `sweep_lead_pipeline`.
4. **The campaign orchestrator must be running** (as for any Dograh
   campaign); it dials lead-batch campaigns and enforces calling hours.
5. **Gemini**: an org Google provider connection, a key in Lead Pipeline
   settings, or `GEMINI_API_KEY` in the API environment.
6. **UI build**: `next build` of the full app needs more than Node's default
   heap on small build machines; use `NODE_OPTIONS=--max-old-space-size=8192`
   if the build runs out of memory.
7. Optional one-time import of the old caller's spreadsheets: see below.

## Moving over from dograh_caller

1. **Stop the old caller first** (its dashboard, `pull_leads.py`, `main.py`)
   so it can't dial or pull while its files are imported.
2. Deploy this branch and run the migration (`./scripts/migrate.sh`).
3. Dry run the import (writes nothing), then apply:

   ```bash
   set -a && source api/.env && set +a
   python -m api.services.lead_pipeline.scripts.import_dograh_caller_data --org-id <ORG> \
       --services-yaml ../dograh_caller/services.yaml \
       --map-service draftliner=<workflow id> --map-service paradise=<workflow id> \
       --caller-folder dc=../dograh_caller/output --caller-folder root=../output \
       --lead-sheet ../recovered_data_2026-11-17.xlsx
   # ...same command with --apply
   ```

   Imported caller batches are stored as finished history; the unfinished
   `.pending.json` batch and stand-alone lead sheets are stored as
   **waiting** batches — nothing is scored or called until you press Start.
   Services whose agent isn't found in this Dograh are imported disabled.
4. In the UI: Lead Pipeline → Settings (streamer URL + token, Gemini key,
   telephony) → **Check setup** → start a **score-only** batch first.
5. Keep the lead streamer as it is on the scraper server.

## Tests

`api/tests/lead_pipeline/test_*.py`: rules (no DB), the batch flow with an
in-memory DB, real-DB queries and hooks, API routes, and the module boundary
guard (`test_module_boundary.py`). None of them places a call or contacts the
streamer or Gemini.
