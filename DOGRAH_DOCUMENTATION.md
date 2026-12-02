# Dograh Platform, Lead Pipeline & Lead Streamer — Detailed Technical Documentation

> **Scope**: Architecture, data models, execution flows, API surfaces, and operational behavior of the Dograh Voice AI platform (`Dograh/dograh_lead_acq/`), its integrated **Lead Pipeline** module (`api/services/lead_pipeline/`), and the standalone **Lead Streamer** service (`lead_streamer/lead_streamer.py`).

---

## 1. Workspace Topology (`Task10/`)

| Component | Path | Purpose & Role |
|---|---|---|
| **Dograh Platform + Integrated Lead Pipeline** | `Dograh/dograh_lead_acq/` | Main FastAPI + ARQ + PostgreSQL/pgvector + Redis + S3/MinIO + Pipecat + Next.js 15 Voice AI platform. Current branch `feature/lead-pipeline` (`HEAD c71f00b7`). |
| **Lead Streamer Service** | `lead_streamer/` | Standalone Python HTTP service (`lead_streamer.py`, 2,099 lines) using stdlib + `psycopg` v3. Deployed on the scraper server next to PostgreSQL to serve `GET /leads/next`, `/stats`, and `/health`. |
| **Windows Local Dev Stack** | `Dograh/localdev/` | Non-Docker Windows stack running Postgres 16 + pgvector (`:5455`), in-memory `fakeredis` (`:6380`, `redis_server.py`), in-memory `moto` S3 (`:9010`), Dograh API (`:8010`), `run_campaign_orchestrator.py`, and Next.js UI (`:3000`). |
| **Legacy Standalone Caller** | `dograh_caller/` | Original standalone Python/Excel lead qualification & calling tool (also contains a copy of `lead_streamer/`). Superseded by `api/services/lead_pipeline/`. |
| **Ops Scripts & Reference Files** | Root (`Task10/`) | `Api_Access.py` (standalone Dograh campaign automation script via REST + presigned S3 upload), `reset_sent_leads.py` (CLI tool to clear `lead_stream.sent_leads` with `--dry-run`), `dograh_schema_sanitized.sql`, `System_flow.docx`, sample lead spreadsheets/CSVs, and service KB PDFs/DOCX. |

---

## 2. Core Dograh Platform (`Dograh/dograh_lead_acq/`)

### 2.1 Technology Stack & Repository Layout

```text
Dograh/dograh_lead_acq/
├── api/                    # FastAPI backend, SQLAlchemy async ORM, ARQ worker, Pipecat runners
│   ├── alembic/            # Database migrations (latest Lead Pipeline migration: b8c4e2a7d913)
│   ├── db/                 # Strict DB boundary: models.py, db_client.py, lead_pipeline/
│   ├── mcp_server/         # Streamable HTTP MCP server (/api/v1/mcp) + TS workflow validator bridge
│   ├── routes/             # 29+ FastAPI routers mounted under /api/v1
│   ├── services/           # Business logic: pipecat, workflow, campaign, telephony, lead_pipeline, etc.
│   ├── tasks/              # ARQ Redis background tasks & cron sweeps (arq.py)
│   └── tests/              # Pytest suites (including db_layer_boundary & lead_pipeline tests)
├── ui/                     # Next.js 15.3.3 + React 19.1.0 + TypeScript 5 + Tailwind v4 + @xyflow/react + Zustand
├── pipecat/                # Pipecat framework (git submodule)
├── sdk/                    # Generated Python (dograh-sdk) and TypeScript (@dograh/sdk) clients & typed builders
├── docker-compose.yaml     # Postgres (pgvector:pg17), Redis 7, MinIO, dograh-init, nginx, coturn, api, ui
└── scripts/                # Migrations, startup, OpenAPI dump, rolling update helpers
```

### 2.2 Infrastructure & Runtime Topology

From `docker-compose.yaml` and `api/app.py`:
- **PostgreSQL (`pgvector/pgvector:pg17`, port `5432`)**: Primary relational store and vector store for Knowledge Base chunk embeddings.
- **Redis 7 (port `6379`)**: ARQ background job queue, pub/sub cross-worker config sync (`WorkerSyncManager`), campaign event notifications, and call concurrency / rate-limit tracking.
- **MinIO (`:9000` / `:9001`, bucket `voice-audio`) or AWS S3**: Stores call audio recordings, transcripts, and campaign CSV/contact uploads via presigned URLs.
- **FastAPI API (`api/app.py`)**:
  - Mounts `api/routes/main.py` under `/api/v1`.
  - Mounts the MCP server (`api/mcp_server/`) at `/api/v1/mcp` over stateless Streamable HTTP (`X-API-Key` auth), enabling external coding agents to inspect, validate (via `ts_validator/`), create, and edit workflows and tools.
  - Manages startup warmup (`get_arq_redis`, Langfuse credential pre-registration, `WorkerSyncManager`, `call_event_delivery`, Prometheus metrics, and event-loop lag monitoring).
  - Exposes ops/autoscaling endpoints: `GET /api/v1/health`, `GET /api/v1/health/active-calls`, `GET /api/v1/health/autoscale-metric`, and `GET /api/v1/metrics` (guarded by `X-Dograh-Devops-Secret`).
- **ARQ Worker (`api/tasks/arq.py`)**: Runs async background jobs (`max_jobs = 10`) and cron sweeps with exponential-backoff Redis retry (`Retry(ExponentialBackoff(cap=10, base=0.1), retries=12)`):
  - **Functions**: `process_builder_run` (900s), `run_integrations_post_workflow_run`, `process_workflow_completion` (300s), `sync_campaign_source`, `process_campaign_batch`, `process_knowledge_base_document`, `deliver_webhook`, `complete_inactive_text_chat_session`, `finalize_completed_text_chat`, `process_lead_batch` (1800s), `pull_lead_batch` (2400s).
  - **Cron Jobs**: `sweep_builder_runs` (every 1m at `:45`s), `sweep_workflow_completions` (every 15m at `:15`s), `sweep_webhook_deliveries` (every 5m at `:00`s), `sweep_inactive_text_chat_sessions` (configurable interval at `:30`s), and `sweep_lead_pipeline` (every 1m at `:20`s).
- **Singleton Background Services**: `ari_manager` (Asterisk ARI bridge, gated by `ENABLE_ARI_MANAGER`) and `campaign_orchestrator` (outbound campaign loop, gated by `ENABLE_CAMPAIGN_ORCHESTRATOR`).

### 2.3 Database Layer & API Surface

- **Strict DB Layer Boundary**: All SQLAlchemy models, async sessions, and queries reside in `api/db/`. Core models live in `api/db/models.py` (users, organizations, API keys, configurations, provider connections, workflows, workflow definitions, recordings, tools, knowledge base documents/chunks, workflow runs, campaigns, queued runs, embed sessions, triggers, webhook deliveries). Lead Pipeline tables live in `api/db/lead_pipeline/models.py` and are imported at the end of `api/db/models.py` (`lines 1721-1725`).
- **API Routers (`api/routes/main.py`)**: Mounts routers for `auth`, `user`, `organization`, `organization_usage`, `service_keys`, `credentials`, `model_connections`, `workflow`, `workflow_builder`, `workflow_text_chat`, `workflow_recording`, `workflow_embed`, `agent_stream`, `node_types`, `tool`, `knowledge_base`, `telephony`, `webrtc_signaling`, `turn_credentials`, `campaign`, `lead_pipeline`, `reports`, `s3_signed_url`, `tts_cache`, `folder`, `superuser`, `public_*`, plus dynamic integration routers (`all_routers()`).

### 2.4 Voice Pipeline & Workflow Execution

- **Workflow Graph Compilation (`api/services/workflow/workflow_graph.py`)**: Visual ReactFlow graphs (`globalNode`, `startCall`, `agentNode`, `endCall`, `trigger`, `webhook`, `qa`, etc.) compile into `WorkflowGraph`. Outgoing edges from nodes become LLM transition tool calls.
- **Pipecat Call Pipeline (`api/services/pipecat/pipeline_builder.py` & `run_pipeline.py`)**:
  - **Cascade Mode**: The long-lived call pipeline wires:
    `transport.input() -> TerminationFunnelProcessor -> stt -> [answer_supervisor] -> [opening_input] -> user_context_aggregator -> [answer_supervisor.llm_gate()] -> call_monitor_processor -> AgentBridgeProcessor -> transport.output() -> CallAudioBufferProcessor -> assistant_context_aggregator -> pipeline_metrics_aggregator`.
  - Each agent node visit runs an isolated `AgentWorker` generation pipeline (`LLM -> GenerationCallbackProcessor -> [RecordingRouter] -> SpokenTextProcessor -> TTS`), enabling seamless model, prompt, and voice switches across workflow transitions.
  - **Realtime Mode**: Uses speech-to-speech services (`OpenAIRealtimeLLMService` / `GeminiLive`) with an auxiliary text LLM for post-call extraction and supervision.
- **Platform Call Limits (`api/services/pipecat/run_pipeline.py:733-734`)**: Enforces fixed platform-wide limits (`DEFAULT_MAX_CALL_DURATION_SECONDS` = 900s / 15 min, `DEFAULT_MAX_USER_IDLE_TIMEOUT_SECONDS` = 180s / 3 min), overriding legacy per-workflow stored values.
- **Provider Compatibility (`api/services/pipecat/service_factory.py` & `api/services/configuration/registry.py`)**:
  - `MiniMaxLLMService.run_inference()` strips leading `<think>...</think>` blocks.
  - `OpenAILLMService.build_chat_completion_params()` remaps `max_tokens` to `max_completion_tokens` for reasoning models (`OPENAI_MODELS` includes `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6-luna`, `gpt-6.1-terra`, `gpt-5*`, `gpt-4.1*`).
  - `elevenlabs_tts_transport()` routes `eleven_v3*` / `eleven_v4*` (any `eleven_v(\d+)` >= 3) to `"dialogue"` (Text-to-Dialogue) and v2/v1 models to `"stream"` (WebSocket TTS).
- **Post-Call Finalization (`api/tasks/workflow_completion.py`)**: `process_workflow_completion()` uses a durable claim token to run `run_final_extraction()`, register `mapped_call_disposition`, run `integrations`, report `billing` usage, sync `pbx` writeback, and invoke `"lead_pipeline"` (`lead_pipeline_hooks.on_workflow_run_completed`).

### 2.5 Telephony & Campaign Engine

- **Telephony Providers (`api/services/telephony/`)**: Abstracts `ari` (Asterisk ARI), `cloudonix`, `exotel`, `plivo`, `telnyx`, `twilio`, `vobiz`, `vonage`, and `whatsapp`. `status_processor.py` processes webhook callbacks/CDRs, releases org concurrency slots, schedules quick retries (`busy`/`no_answer`), records `gathered_context` on unconnected calls, and invokes `on_call_status_unconnected`.
- **Campaign Orchestrator & Dispatcher (`api/services/campaign/`)**:
  - `CampaignOrchestrator` enforces `schedule_config` calling windows, circuit breaking, and marks idle campaigns `completed`.
  - `CampaignCallDispatcher` claims `QueuedRunModel` rows, acquires org concurrency & rate-limiter tokens, creates `WorkflowRunModel` records, initiates outbound calls, handles interrupted/uncertain dispatches, and recovers stale dispatches.
  - `source_sync_factory.py` maps `source_type="csv"` to `CSVSyncService` and `source_type="lead-batch"` to `LeadBatchSyncService`.

---

## 3. How the Integrated Lead Pipeline Works

The Lead Pipeline (`api/services/lead_pipeline/` and `api/db/lead_pipeline/`) replaces the standalone `dograh_caller` (its Excel trackers, `services.yaml`, `pulled_batches/*.json`, and polling loop) with PostgreSQL tables, ARQ jobs, native Dograh campaigns, and React UI pages (`/lead-pipeline`).

### 3.1 Architecture & Strict Module Boundary

Core Dograh only touches the Lead Pipeline through explicit, minimal entry points enforced by AST inspection in `api/tests/lead_pipeline/test_module_boundary.py`:

| Core File | Entry Point / Purpose |
|---|---|
| `api/db/models.py` (`1718-1725`) | Imports the 4 `Lead*Model` classes so `Base.metadata` and Alembic see them. |
| `api/db/db_client.py` | Mixes `LeadPipelineClient` into `DBClient`. |
| `api/routes/main.py` (`38-40, 54`) | Mounts `lead_pipeline_router` at `/api/v1/lead-pipeline`. |
| `api/tasks/arq.py` (`61-65, 98-100, 128-133`) | Registers `process_lead_batch` (1800s), `pull_lead_batch` (2400s), and cron `sweep_lead_pipeline` (1m). |
| `api/tasks/function_names.py` | Defines `PROCESS_LEAD_BATCH` and `PULL_LEAD_BATCH`. |
| `api/enums.py` | Defines `LEAD_PIPELINE_CONFIG` and `LEAD_PIPELINE_RUNNER` org config keys. |
| `api/services/campaign/source_sync_factory.py` | Maps `"lead-batch"` -> `LeadBatchSyncService`. |
| `api/tasks/workflow_completion.py` (`75-80`) | Step `"lead_pipeline"` calls `hooks.on_workflow_run_completed` (raises on failure so ARQ retries). |
| `api/services/telephony/status_processor.py` | Unconnected terminal status calls `hooks.on_call_status_unconnected` (best-effort, logs warning). |
| `api/services/campaign/campaign_call_dispatcher.py` | Dispatch, queued-run failure, finish, and stale recovery call `hooks.py` (best-effort). |
| `api/services/campaign/campaign_orchestrator.py` | Campaign completion calls `hooks.on_campaign_completed` (best-effort). |
| `api/tests/test_future_model_support.py` | Allowed import of `decision_maker` for Gemini thinking-level version tests. |
| `ui/src/app/lead-pipeline/**/page.tsx` | Thin wrappers re-exporting `@/components/lead-pipeline/pages/*`. |
| `ui/src/components/layout/AppSidebar.tsx` | Sidebar navigation link to `/lead-pipeline`. |
| `ui/src/app/campaigns/[campaignId]/page.tsx` | "Open lead batch" link to `/lead-pipeline?batch=<id>`. |

All non-completion hooks in `hooks.py` catch exceptions and log warnings so they never interrupt core telephony or campaign execution; the 1-minute `sweep_lead_pipeline` cron acts as the safety net.

### 3.2 Database Schema (`api/db/lead_pipeline/models.py`, Migration `b8c4e2a7d913`)

1. **`lead_services`**:
   - Per-org service definitions (`service_key` unique per org, `name`, `description`, `good_fit`, `not_a_fit`, `workflow_id`, `enabled`, `sort_order`).
2. **`lead_batches`**:
   - Represents one batch (`batch_key` unique per org, `parent_batch_id` for retries).
   - `source_type`: `lead_streamer | xlsx_upload | csv_upload | json_upload | api | decision_retry | call_retry | legacy_import`.
   - `status`: `waiting | ingested | verifying | scoring | dispatching | dialing | completed | interrupted | failed`.
   - Flags & metadata: `score_only`, `retry_failed_calls`, `cancel_requested`, `is_legacy`, `settings_snapshot` (secrets stripped), `source_meta` (streamer metadata, `remaining_pulls`, `pull_plan`, `processing_attempts`), `lease_token`, `lease_until`, `last_error`.
   - Partial index `ix_lead_batches_active` covers active statuses (`ingested`, `verifying`, `scoring`, `dispatching`, `dialing`).
3. **`lead_pipeline_items`**:
   - One row per lead per batch (`lead_ref` unique per org, e.g., `L<15 hex chars>`, `source_key` = `lead:<id>` or `hash:<sha256[:16]>`, `previous_item_id`, `times_processed`).
   - Lifecycle: `stage`, `status`, `status_detail`, `is_final`, timestamps (`received_at`, `verified_at`, `decided_at`, `queued_at`, `call_started_at`, `finished_at`).
   - Verification: `phone_raw`, `phone_e164`, `phone_location`, `phone_timezone`, `verification_result`, `verification_reason`, `blocks_redial` (with partial index `ix_lead_items_redial_block` on `(organization_id, phone_e164) WHERE blocks_redial IS TRUE`).
   - Scoring: `decision_result`, `assigned_service_id/name`, `best_service_id/name`, `best_probability`, `threshold_used`, `decision_model`, `decision_summary`, `decision_verdict`, `service_scores` JSONB.
   - Call Read-Model (derived by `reconciler.py` from `queued_runs` / `workflow_runs`): `campaign_id`, `queued_run_id`, `workflow_run_id`, `call_attempts`, `call_status`, `call_disposition`, `mapped_call_disposition`, `call_duration_s`, `call_tags`, `call_transferred`, `transferred_at`, `extracted_variables`, `raw_payload`, `legacy_call`.
4. **`lead_batch_campaigns`**:
   - Links `(batch_id, lead_service_id)` to `campaign_id` (unique on `campaign_id`) and tracks `total_queued`.

### 3.3 Configuration (`api/services/lead_pipeline/settings.py`)

Stored per organization under `OrganizationConfigurationKey.LEAD_PIPELINE_CONFIG` (with secret fields `lead_source_token` and `gemini_api_key` masked on read and preserved when masked values are saved back):
- **Streamer**: `lead_source_url` (default `https://ai-sdr.grobots.ai`, validated against SSRF via `validate_user_configured_service_url`), `lead_source_token`, `lead_source_timeout_seconds` (`180`, range `30..600`).
- **Gemini Scoring**: `gemini_provider_connection_uuid`, `gemini_api_key`, `gemini_model` (`gemini-3.8-flash`), `gemini_thinking_level` (`MEDIUM`; valid: `MINIMAL | LOW | MEDIUM | HIGH`), `gemini_timeout_seconds` (`60`), `gemini_max_attempts` (`4`), `decision_concurrency` (`8`, range `1..32`), `interest_threshold` (`0.80`), `lead_max_field_chars` (`2000`), `lead_max_state_chars` (`12000`).
  - **Gemini Auth Precedence (`resolve_gemini_auth`)**: Org Google/Vertex provider connection -> inline `gemini_api_key` -> server env `GEMINI_API_KEY` / `GEMINI_API`.
- **Phone Verification & Batches**: `allowed_phone_regions` (`["US"]`), `skip_already_called` (`True`), `lead_batch_size` (`300`, `1..1000`), `retry_max_attempts` (`3`, `0..10`).
- **Campaigns & Calling Hours**: `telephony_configuration_id`, `max_concurrency`, `rate_limit_per_second` (`1`), `retry_config` (`LeadRetryConfig`: `enabled=True, max_retries=1, retry_delay_seconds=120, retry_on_busy=True, retry_on_no_answer=True, retry_on_voicemail=False`), `calling_hours` (`CallingHours`: `enabled=True, start_time="09:00", end_time="19:00", days=[0,1,2,3,4], fallback_timezone="America/New_York"`), `closer_name` (`"Ryan"`), `closer_phone` (`""`), `campaign_user_id`.
- **Outcome Rules**: `not_reached_dispositions` (`busy`, `no-answer`, `no_answer`, `failed`, `error`, `canceled`, `cancelled`, `voicemail`, `voicemail_detected`, `machine`), `transfer_dispositions` (`transfer_call`, `call_transferred`).

### 3.4 End-to-End Pipeline Execution Flow

```text
  [1] Trigger: Streamer Pull (/runs/streamer) | Upload (.xlsx/.csv/.json) | API (/runs/leads)
        │  preflight() verifies services, agents, Gemini auth, and outbound telephony FIRST
        │  create_batch() writes lead_batches + lead_pipeline_items (stage="incoming") in 1 DB tx
        ▼
  [2] BatchProcessor.run() (ARQ process_lead_batch, 300s exclusive org lease)
        │  claim_lead_batch() ensures only 1 batch per org runs verify/score/dispatch at a time
        ▼
  [3] Stage 1 — NumberVerifier (number_verifier.py)
        │  - Walks nested dicts/lists/JSON text for phone fields
        │  - Strictly excludes fax fields, fax-typed dicts, and inline "Fax:" / "(fax)" labels
        │  - US-only E.164 normalization via phonenumbers (FIXED_LINE, MOBILE, FIXED_LINE_OR_MOBILE, TOLL_FREE)
        │  - Extracts US state + IANA timezone
        │  - Rejects org blocks_redial (dropped_already_called), other-batch in-flight, or intra-batch dupes
        │  - Passing -> stage="awaiting_decision" | Rejected -> stage="number_rejected" (is_final=True)
        ▼
  [4] Stage 2 — DecisionMaker (decision_maker.py, chunked 20, Semaphore(decision_concurrency))
        │  - lead_state() strips phones, emails, URLs, IDs, timestamps, bookkeeping, personal names
        │  - 1 Gemini structured-JSON call per lead (v1beta or Vertex AI; ThinkingConfig on Gemini 3+)
        │  - Python applies interest_threshold (0.80) across enabled services
        │  - Qualified -> stage="qualified_waiting" (or "scored_qualified" if score_only)
        │  - Below threshold -> stage="non_qualified" | Exception -> stage="decision_error" (never low score!)
        ▼
  [5] Stage 3 — Launcher & Campaign Source Sync (launcher.py + campaign_source.py)
        │  - Validates workflow required {{variables}} per lead (missing -> stage="not_sent")
        │  - Groups by (assigned_service_id, lead_zone(item)) -> 1 campaign per (batch, service, timezone)
        │  - Applies CallingHours.schedule_config(zone) & clamped org concurrency/rate limits
        │  - LeadBatchSyncService queues queued_runs with lead_pipeline_item_id -> stage="calling"
        ▼
  [6] Stage 4 — Reconciliation, Retries & Sequential Chaining (reconciler.py + outcome.py + retries.py)
        │  - Triggered by workflow_completion, status_processor, campaign_call_dispatcher,
        │    campaign_orchestrator, and 1-min sweep_lead_pipeline cron
        │  - Answered / transferred -> call_status="called", blocks_redial=True
        │  - Uncertain / stale dispatch -> call_status="call_timeout", blocks_redial=True
        │  - Unreached (busy/no-answer/voicemail/failed) -> call_status="call_failed", blocks_redial=False
        │  - When count_unfinished_lead_items == 0 -> settle_batch() marks batch completed,
        │    creates waiting retry batch (if applicable), and continue_chain() pulls next streamer batch
```

#### Key Safety & Operational Mechanics
- **Preflight Before Streamer Pull (`runs.py:29-62`)**: Because `lead_streamer` marks leads sent the instant it hands them out, `preflight()` checks enabled services, published workflows, Gemini credentials, and outbound telephony readiness *before* calling `GET /leads/next`.
- **Sequential Chaining (`runs.py:132-260`)**: When `batches = N > 1` is requested from the streamer, `pull_and_process()` pulls **one** batch, stores `remaining_pulls = N - 1`, and processes/dials it. Only when `settle_batch()` marks that batch `completed` does `continue_chain()` enqueue the next `PULL_LEAD_BATCH` job. Stopping a batch zeroes `remaining_pulls` and sets `cancel_requested=True`.
- **Idempotency & Resume (`processor.py`)**: Each stage skips already-processed items and commits in chunks (200 for verify, `SCORE_CHUNK=20` for score), renewing its 300s `lease_token`. Crashed jobs are re-enqueued by `sweep_lead_pipeline` up to `MAX_PROCESSING_ATTEMPTS = 3`.
- **Stop & Resume Semantics (`runs.py:321-474`)**:
  - `stop_batch()` sets `cancel_requested=True`, pauses active campaigns, withdraws un-dialed `queued` rows (`cancel_queued_lead_runs`), marks un-dialed items `interrupted`, and allows calls already on the line to finish and settle normally.
  - `start_waiting_batch()` resumes `waiting`, `interrupted`, or `failed` batches (resetting only un-dialed `interrupted` leads back to `incoming`, `awaiting_decision`, or `qualified_waiting`—never re-queuing leads with `call_attempts`, `blocks_redial`, or active `campaign_id`).
  - `rerun_decision_errors()` moves `decision_error` items back to `awaiting_decision` and restarts scoring.
- **Retry Batches (`retries.py`)**: Upon normal completion (`score_only=False`, `is_legacy=False`), `create_retry_batch()` creates a `waiting` `call_retry` batch containing `decision_error` leads, unplaced `call_failed` leads (`call_attempts == 0`), and (if `retry_failed_calls=True`) unreached `call_failed` leads (`blocks_redial=False`), up to `retry_max_attempts` (`3`).

### 3.5 Standard Services, Built-to-Close Agents, Exports & Legacy Import

- **Standard Services (`seed/services.yaml`, `agents.py`)**:
  - `draftliner` (persona: Danial), `paradise` (persona: Olivia), `growth_engine` (persona: Olivia).
  - *Load standard services* (`POST /services/seed`) inserts missing standard services in disabled state.
  - *Create course agent* (`POST /services/{id}/create-agent`) builds a 3-node workflow (`globalNode` -> `startCall` -> `endCall`) from `agent_templates.py`:
    - Attaches `full_document` Knowledge Base text (`SERVICE_KB_TEXTS` in `agents.py`) so agents answer factual questions accurately without vector setup.
    - Creates/attaches a reusable `Transfer to Closer` (`transfer_call`) tool if `closer_phone` is configured (`call_disposition = "call_transferred"`).
    - Configures 8 `CALL_DISPOSITIONS` (`drawings_coming`, `walkthrough_booked`, `callback_set`, `not_now`, `not_interested`, `do_not_call`, `wrong_number`, `voicemail_detected`) and 15 extraction variables (`trade_scope_area`, `job_size`, `bids_per_month`, `wins_per_month`, etc.).
    - Validates the graph via `WorkflowGraph` and enables the service.
- **Exports (`exporter.py`)**: Streams UTF-8-BOM CSVs or builds `openpyxl` XLSX files for `kind=results` and `kind=transferred`, neutralizing spreadsheet formula injection (prefixing leading `= + - @` with `'` in CSV and forcing string cell type `data_type="s"` for `=` in XLSX).
- **Legacy Import (`legacy_importer.py`, `scripts/import_dograh_caller_data.py`)**: Idempotently imports `dograh_caller` Excel trackers, `pulled_batches/*.json`, and `services.yaml` into PostgreSQL.

### 3.6 Lead Pipeline API & UI (`routes.py`, `ui/src/components/lead-pipeline/`)

Mounted at `/api/v1/lead-pipeline` (org-scoped):
- **Settings**: `GET /settings`, `PUT /settings`, `POST /settings/check` (live check of streamer `/health`, `/stats` auth, Gemini access, enabled services/published agents, and outbound telephony).
- **Services**: `GET /services`, `POST /services`, `PUT /services/{id}`, `DELETE /services/{id}`, `POST /services/seed`, `POST /services/import-yaml`, `POST /services/{id}/create-agent`.
- **Runs & Batches**: `POST /runs/streamer`, `POST /runs/upload`, `POST /runs/leads`, `GET /batches`, `GET /batches/{id}`, `POST /batches/{id}/start`, `POST /batches/{id}/stop`, `POST /batches/{id}/rerun-errors`.
- **Leads & Exports**: `GET /summary`, `GET /leads`, `GET /leads/{id}`, `GET /export`.
- **Dashboard Endpoints**: `/dashboard/summary`, `/dashboard/batches`, `/dashboard/batches/{id}/{start,stop,rerun-errors}`, `/dashboard/leads`, `/dashboard/leads/{id}`, `/dashboard/leads/{id}/transcript`, `/dashboard/runner`, `/dashboard/runner/start`, `/dashboard/runner/stop`.
- **UI Components (`ui/src/components/lead-pipeline/`)**: `DashboardPage.tsx`, `ServicesPage.tsx`, `SettingsPage.tsx`, `PipelineFlow.tsx`, `FunnelCard.tsx`, `TransferredPanel.tsx`, `BatchRunnerModal.tsx`, `BatchHistoryDropdown.tsx`, `LeadDetailModal.tsx`, `ViewModal.tsx`, `AttentionCard.tsx`, and typed API client `api.ts`.

---

## 4. How the Lead Streamer Works (`lead_streamer/lead_streamer.py`)

### 4.1 Design & Architectural Rules

`lead_streamer.py` is a single-file, zero-framework HTTP service (Python 3.10+ stdlib `http.server.ThreadingHTTPServer` + `psycopg` v3) deployed on the scraper server beside the `dataops` PostgreSQL database.

- **Zero scraper coupling**: Imports nothing from the scraper codebase.
- **Read-only on `public.*`**: Never writes to, alters, or indexes `public.leads`, `organizations`, `contacts`, `phones`, `emails`, or `locations`.
- **Isolated state table**: Owns only `lead_stream.sent_leads` in schema `lead_stream`, keeping it invisible to scraper Alembic migrations (`include_schemas=False`).
- **Pull-based HTTPS**: Listens on `127.0.0.1:8090` behind nginx TLS (`https://ai-sdr.grobots.ai`), governed by `lead-streamer.service` (`MemoryMax=300M`, `Restart=always`).
- **Single persistent connection**: Opens one `psycopg` connection (`autocommit=False`, `application_name='lead_streamer'`, `statement_timeout=DB_STATEMENT_TIMEOUT_MS`). Retries every 5s on startup outage and reconnects on next request if the socket drops.

### 4.2 Configuration & CLI

Settings resolve in priority order: **Environment variable -> `.env` in script directory -> script default**:

| Variable | Default | Notes |
|---|---|---|
| `PUBLIC_BASE_URL` | `https://ai-sdr.grobots.ai` | Must start with `https://` when set; enforces `Host` header match (`421`). |
| `DATABASE_URL` | *(required)* | Accepts `postgresql+psycopg://...` and normalizes to `postgresql://...`. |
| `STREAM_TOKEN` | *(required)* | Bearer secret; startup fails if `< 32` chars. |
| `BIND_HOST` / `BIND_PORT` | `127.0.0.1` / `8090` | Local bind behind nginx. |
| `BATCH_SIZE` | `300` | Clamped to `1..1000`. |
| `MAX_CONCURRENT_REQUESTS` | `8` | `BoundedSemaphore` capacity; overflow immediately gets `503 busy`. |
| `DB_STATEMENT_TIMEOUT_MS` | `15000` | Applied per SQL statement. |
| `REQUEST_TIMEOUT_SECONDS` | `30` | Client socket timeout. |
| `LOG_LEVEL` | `INFO` | `DEBUG | INFO | WARNING | ERROR`. |

- Running `python lead_streamer.py --check` (`check_setup()`) validates DB connectivity, verifies all `REQUIRED_COLUMNS` across the 6 `public.*` tables, counts total vs eligible leads, and verifies `lead_stream.sent_leads` / `CREATE` privilege without mutating state.

### 4.3 Database Contract & Schema Guard

On every connection, `PgStore` checks `information_schema.columns` against `REQUIRED_COLUMNS` (`lead_streamer.py:129-156`) for `leads`, `organizations`, `contacts`, `phones`, `emails`, and `locations`. Missing columns raise `SchemaMismatchError` and fail closed with `503 schema_mismatch`.

Owned schema (`lead_streamer.py:1138-1150`):
```sql
CREATE SCHEMA IF NOT EXISTS lead_stream;
CREATE TABLE IF NOT EXISTS lead_stream.sent_leads (
    lead_id      varchar(100) PRIMARY KEY,
    sent_version integer      NOT NULL,
    sent_at      timestamptz  NOT NULL DEFAULT now()
);
```

### 4.4 Eligibility, Batch Selection & Transaction Guarantees

`PgStore.fetch_next_batch()` executes inside two nested locks — process-wide `self.batch_lock` (held across DB fetch, JSON serialization, and HTTP socket write) and `self._conn_lock` — and one database transaction:

1. **Advisory Lock**: `SELECT pg_advisory_xact_lock(hashtext('lead_stream:next_batch'));` prevents two processes on the same DB from handing out overlapping batches.
2. **Due Selection (`_ELIGIBLE_SQL`)**:
   - Lead must have at least one non-empty, non-placeholder (`none`, `null`, `n/a`) phone in `l.lead_metadata->>'phone'`, `public.phones` (`organization_id`), or `public.phones` (`contact_id`).
   - Condition: `s.lead_id IS NULL` (`event: "new"`) OR `s.sent_version < l.content_version` (`event: "updated"`).
   - Order: `ORDER BY l.created_at ASC, l.id ASC LIMIT %(batch_size)s` (oldest first; updated older leads take priority over newer unsent leads).
   - If 0 rows are due, rolls back and returns `200 {"status": "no_new_leads", "message": "No new Leads available", "count": 0, "leads": []}`.
3. **Set-Based Enrichment (4 `= ANY(...)` queries)**:
   - Query 1: `leads` joined with `organizations` and `contacts` and `sent_leads` (`was_sent`).
   - Query 2: `phones` ordered by `is_primary DESC, created_at ASC`.
   - Query 3: `emails` ordered by `email_status` (`VALID` > `RISKY` > `UNVERIFIED` > `NULL`), `is_primary DESC`, `created_at ASC` (separating `INVALID` emails into exclusion sets).
   - Query 4: `locations` ordered by `is_headquarters DESC, created_at ASC`.
4. **Atomic Mark & Commit**:
   - Upserts `(lead_id, sent_version, sent_at)` into `lead_stream.sent_leads` via `unnest(...) ON CONFLICT (lead_id) DO UPDATE`.
   - Executes `conn.commit()` **before** writing the HTTP response bytes.
   - **Accepted Trade-off**: If a network drop or caller crash occurs after `COMMIT` while the response is in flight, those leads remain marked sent in `sent_leads`. Operators can reset them via `reset_sent_leads.py` or SQL (`DELETE` / `TRUNCATE` on `lead_stream.sent_leads`).

### 4.5 Payload Construction & Flattening (`_build_lead_payload`)

Each lead object is normalized to flat lowercase `snake_case`, stripping empty/placeholder values (`""`, `"none"`, `"null"`, `"n/a"`, empty lists/dicts):
- **Always present**: `lead_id`, `content_version`, `event` (`"new"` | `"updated"`).
- **Phones**: Prioritizes `lead_metadata.phone` (split on `,`/`;`), then contact `phones`, then direct org `phones` (falling back to all org `phones` if none found), deduplicated by digits while preserving original text. Populates `phone` and `phones`.
- **Emails**: Prioritizes `lead_metadata.email`, contact `emails`, then org `emails`, dropping any address matching an `INVALID` email row in scope. Populates `email` and `emails`.
- **Locations**: Primary location (`is_headquarters DESC, created_at ASC`) populates `address`, `city`, `state`, `postal_code`, `country`, `location`; remaining locations populate `other_locations`.
- **Extra Fields Flattening**: Merges `organizations.raw_data`, `contacts.raw_data`, and `lead_metadata`, unpacks wrapper objects (`extra`, `raw_data`, `scraped_data`, `metadata`, `details`, `custom_fields`, `properties`), drops already-mapped top-level and internal scraper keys (`retry_count`, `email_status`, `scrapper_code`, etc.), and flattens nested objects up to **depth 8** into `_`-joined top-level `snake_case` keys (prefixing `extra_` on scalar collisions). Values are sent in full without truncation.

### 4.6 HTTP Endpoints, Security & Memory Discipline

| Endpoint | Auth / Host Check | Response / Behavior |
|---|---|---|
| `GET /health` | No token, exempt from `Host` check | `200 {"status":"alive","database":"ok"|"unavailable"|"busy"|"schema_mismatch"}` (2s lock timeout; reveals no counts or PII). |
| `GET /leads/next[?limit=N\|batch_size=N]` | Bearer + `Host` check | `200` with `{"status":"ok","count","new","updated","served_at","leads":[...]}` or `no_new_leads`. Invalid `limit` (`<1` or non-int) returns `400`; `>1000` clamps to `1000`. |
| `GET /stats` | Bearer + `Host` check | `200 {"status":"ok","eligible","sent_current","updated_since_sent","never_sent","last_sent_at"}`. |

- **Security**: Constant-time `hmac.compare_digest` for Bearer tokens (`401`); normalized `Host` header match against `PUBLIC_BASE_URL` (`421 wrong_host`); `StructuredLogger` redacts DB passwords/tokens and never logs lead PII; client IP parsed from `X-Forwarded-For` only when peer is `127.0.0.1` / `::1`.
- **Memory & Shutdown**: No in-memory caches between requests; batch JSON is serialized once, sent, and `del`-dereferenced immediately; `SIGTERM`/`SIGINT` stops accept loop, drains active requests up to 20s, closes DB connection, and exits `0`.

---

## 5. End-to-End Interaction: Lead Streamer <-> Dograh Lead Pipeline

```text
  Dograh UI / API             Dograh ARQ Worker                  Lead Streamer (Scraper Host)
  ───────────────             ─────────────────                  ────────────────────────────
        │                             │                                       │
        ├─ POST /runs/streamer ──────►│                                       │
        │  (batches=N, batch_size)    │                                       │
        │                             ├─ preflight() (services/agents/Gemini/telephony)
        │                             │                                       │
        │                             ├─ GET /leads/next?limit=batch_size ───►│
        │                             │  Authorization: Bearer <STREAM_TOKEN> │
        │                             │                                       ├─ pg_advisory_xact_lock
        │                             │                                       ├─ select due leads (<=1000)
        │                             │                                       ├─ upsert lead_stream.sent_leads
        │                             │◄─ 200 {"status":"ok","leads":[...]} ──┴─ COMMIT before write
        │                             │
        │                             ├─ create_batch() -> 1 atomic DB tx (lead_batches + items)
        │                             ├─ BatchProcessor: Verify -> Gemini Score -> Launch Campaigns
        │                             │
        │                             │  ... Dograh campaigns dial within lead's local 9AM-7PM ...
        │                             │  ... Hooks + 1-min sweep reconcile outcomes & blocks_redial ...
        │                             │
        │                             ├─ settle_batch() -> status="completed"
        │                             ├─ create_retry_batch() (waiting)
        │                             └─ continue_chain() -> if remaining_pulls > 0, enqueue next pull
```

### Error Handling Matrix (`streamer_client.py`)

| Streamer HTTP / Network Result | `PingResult.kind` | Dograh Runner Action |
|---|---|---|
| `200` with `status="ok"` and non-empty `leads` | `BATCH` | Atomically stores batch and starts processing (`process_batch`). |
| `200` with `status="no_new_leads"` | `EMPTY` | Sets runner state to `completed`; stops chaining cleanly. |
| `401` (bad token) / `421` (wrong `Host`) / `503 schema_mismatch` | `FATAL` | Surfaces configuration error to operator (`state="error"`). |
| `503 busy` / `503 database_unavailable` / `404` / timeout / network error | `RETRY` | Surfaces transient error (`state="error"`) with note if timeout occurred after possible commit. |

---

## 6. Operations, Local Development & Companion Utilities

- **Windows Local Dev Stack (`Dograh/localdev/`)**:
  - Start: `powershell -ExecutionPolicy Bypass -File localdev\start_dograh.ps1`
  - Stop: `powershell -ExecutionPolicy Bypass -File dograh_lead_acq\scripts\stop_services.ps1` then `stop_local_infra.ps1`
  - Uses persistent Postgres data in `Dograh/localdev/pgdata/` (`:5455`), while in-memory Redis (`fakeredis` on `:6380`) and S3 (`moto` on `:9010`) reset on restart.
- **Resetting Sent Leads (`reset_sent_leads.py`)**:
  - Connects using `DATABASE_URL` from env or `/opt/lead_streamer/.env` (or `lead_streamer/.env`) and supports `--dry-run` before deleting/truncating `lead_stream.sent_leads`.
- **Standalone Campaign Script (`Api_Access.py`)**:
  - CLI utility for creating standard CSV/XLSX Dograh campaigns outside Lead Pipeline using `/api/v1` + presigned S3 upload, polling progress, and saving JSON results.
- **Testing & Architecture Guards (`Dograh/dograh_lead_acq/api/tests/`)**:
  - `api/tests/test_db_layer_boundary.py`: Enforces DB access isolation under `api/db/`.
  - `api/tests/lead_pipeline/test_module_boundary.py`: Enforces Lead Pipeline module boundary via AST checks.
  - `api/tests/lead_pipeline/test_*.py`: Covers phone verification (`test_number_verifier.py`), outcome/redial rules (`test_outcome.py`), Gemini decision parsing (`test_decision.py`), batch orchestration (`test_flow.py`), hooks (`test_hooks.py`), DB client queries (`test_db.py`), API routes (`test_routes.py`), agent generation (`test_agents.py`), and end-to-end flow (`test_e2e.py`).
