/**
 * Typed calls for the Lead Pipeline API (/api/v1/lead-pipeline).
 *
 * Uses the generated client instance (same base URL and auth handling as the
 * rest of the app). Once the backend is running, `npm run generate-client`
 * also produces SDK functions for these routes; these wrappers keep the pages
 * independent of the generated names.
 */
import { client } from '@/client/client.gen';
import { detailFromError } from '@/lib/apiError';

export type LeadStage =
    | 'incoming' | 'awaiting_decision' | 'qualified_waiting' | 'calling'
    | 'number_rejected' | 'non_qualified' | 'decision_error' | 'not_sent'
    | 'scored_qualified' | 'call_finished' | 'interrupted';

export interface LeadBatchCampaign {
    campaign_id: number;
    name: string;
    state: string;
    lead_service_id: number | null;
    total_queued: number;
}

export interface LeadBatch {
    id: number;
    batch_key: string;
    label: string | null;
    source_type: string;
    status: string;
    score_only: boolean;
    retry_failed_calls: boolean;
    cancel_requested: boolean;
    is_legacy: boolean;
    total_leads: number;
    parent_batch_id: number | null;
    last_error: string | null;
    source_meta: Record<string, unknown>;
    started_at: string | null;
    finished_at: string | null;
    created_at: string | null;
    campaigns: LeadBatchCampaign[];
}

export interface LeadItem {
    id: number;
    batch_id: number;
    lead_ref: string;
    business: string | null;
    stage: LeadStage;
    status: string | null;
    status_detail: string | null;
    phone_e164: string | null;
    phone_location: string | null;
    verification_reason: string | null;
    decision_result: string | null;
    assigned_service_name: string | null;
    best_service_name: string | null;
    best_probability: number | null;
    decision_verdict: string | null;
    campaign_id: number | null;
    workflow_run_id: number | null;
    call_status: string | null;
    call_disposition: string | null;
    call_duration_s: number | null;
    call_transferred: boolean;
    call_attempts: number;
    received_at: string | null;
    updated_at: string | null;
}

export interface ServiceScore {
    service_id: string;
    service_name: string;
    probability: number;
    reason: string;
}

export interface LeadItemDetail extends LeadItem {
    legacy_lead_id: string | null;
    source_key: string;
    source_lead_id: string | null;
    source_label: string | null;
    previous_item_id: number | null;
    times_processed: number;
    phone_raw: string | null;
    phone_timezone: string | null;
    verification_result: string | null;
    threshold_used: number | null;
    decision_model: string | null;
    decision_summary: string | null;
    service_scores: ServiceScore[];
    mapped_call_disposition: string | null;
    call_tags: string[];
    extracted_variables: Record<string, unknown> | null;
    transferred_at: string | null;
    verified_at: string | null;
    decided_at: string | null;
    queued_at: string | null;
    call_started_at: string | null;
    finished_at: string | null;
    blocks_redial: boolean;
    raw_payload: Record<string, unknown>;
    legacy_call: Record<string, unknown> | null;
    campaign_name: string | null;
    workflow_id: number | null;
}

export interface LeadService {
    id: number;
    service_key: string;
    name: string;
    description: string;
    good_fit: string;
    not_a_fit: string;
    workflow_id: number | null;
    workflow_name: string | null;
    required_variables: string[];
    enabled: boolean;
    sort_order: number;
}

export interface LeadPipelineSummary {
    counts: Record<string, number>;
    services: { service_id: number | null; service_name: string; qualified: number; called: number; transferred: number }[];
    active_batches: LeadBatch[];
}

export type LeadPipelineSettings = Record<string, unknown> & {
    lead_source_url: string;
    lead_source_token: string;
    gemini_provider_connection_uuid: string | null;
    gemini_api_key: string;
    gemini_model: string;
    gemini_thinking_level: string;
    interest_threshold: number;
    lead_batch_size: number;
    allowed_phone_regions: string[];
    skip_already_called: boolean;
    send_all_fields: boolean;
    extra_fields: string[];
    telephony_configuration_id: number | null;
    max_concurrency: number | null;
    rate_limit_per_second: number;
    retry_max_attempts: number;
    retry_config: {
        enabled: boolean;
        max_retries: number;
        retry_delay_seconds: number;
        retry_on_busy: boolean;
        retry_on_no_answer: boolean;
        retry_on_voicemail: boolean;
    };
    calling_hours: {
        enabled: boolean;
        start_time: string;
        end_time: string;
        days: number[];
        fallback_timezone: string;
    };
    closer_name: string;
    closer_phone: string;
};

export interface SetupCheck {
    ok: boolean;
    checks: { name: string; ok: boolean; message: string }[];
}

const BASE = '/api/v1/lead-pipeline';

type Method = 'get' | 'post' | 'put' | 'delete';

async function call<T>(
    token: string,
    method: Method,
    path: string,
    options: { query?: Record<string, unknown>; body?: unknown; formData?: FormData } = {},
): Promise<T> {
    const query = options.query
        ? Object.fromEntries(Object.entries(options.query).filter(([, v]) => v !== undefined && v !== null && v !== ''))
        : undefined;
    const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
    const request = {
        url: `${BASE}${path}`,
        query,
        ...(options.formData
            ? { body: options.formData, bodySerializer: null, headers }
            : options.body !== undefined
                ? { body: options.body, headers: { ...headers, 'Content-Type': 'application/json' } }
                : { headers }),
    };
    // The generated client resolves to { data, error } and does not throw.
    const response = await (client[method] as (o: unknown) => Promise<{ data?: unknown; error?: unknown }>)(request);
    if (response.error) {
        throw new Error(detailFromError(response.error, 'Request failed'));
    }
    return response.data as T;
}

export const leadPipelineApi = {
    summary: (t: string, batchId?: number | null) =>
        call<LeadPipelineSummary>(t, 'get', '/summary', { query: { batch_id: batchId } }),
    batches: (t: string, limit = 50, offset = 0) =>
        call<{ batches: LeadBatch[]; total: number }>(t, 'get', '/batches', { query: { limit, offset } }),
    batch: (t: string, id: number) => call<LeadBatch>(t, 'get', `/batches/${id}`),
    startBatch: (t: string, id: number) => call<LeadBatch>(t, 'post', `/batches/${id}/start`),
    stopBatch: (t: string, id: number) => call<LeadBatch>(t, 'post', `/batches/${id}/stop`),
    rerunErrors: (t: string, id: number) => call<{ requeued: number }>(t, 'post', `/batches/${id}/rerun-errors`),
    leads: (t: string, q: { batch_id?: number | null; view?: string | null; service_id?: number | null; search?: string; limit?: number; offset?: number }) =>
        call<{ leads: LeadItem[]; total: number }>(t, 'get', '/leads', { query: q }),
    lead: (t: string, id: number) => call<LeadItemDetail>(t, 'get', `/leads/${id}`),
    startStreamer: (t: string, body: { batches: number; batch_size: number; score_only: boolean; retry_failed_calls: boolean }) =>
        call<{ started: boolean }>(t, 'post', '/runs/streamer', { body }),
    upload: (t: string, file: File, opts: { score_only: boolean; retry_failed_calls: boolean }) => {
        const form = new FormData();
        form.append('file', file);
        form.append('score_only', String(opts.score_only));
        form.append('retry_failed_calls', String(opts.retry_failed_calls));
        return call<LeadBatch>(t, 'post', '/runs/upload', { formData: form });
    },
    services: (t: string) => call<LeadService[]>(t, 'get', '/services'),
    createService: (t: string, body: Partial<LeadService>) => call<LeadService>(t, 'post', '/services', { body }),
    updateService: (t: string, id: number, body: Partial<LeadService> & { clear_workflow?: boolean }) =>
        call<LeadService>(t, 'put', `/services/${id}`, { body }),
    deleteService: (t: string, id: number) => call<{ deleted: boolean }>(t, 'delete', `/services/${id}`),
    importYaml: (t: string, yaml_text: string, workflow_map: Record<string, number>) =>
        call<Record<string, unknown>[]>(t, 'post', '/services/import-yaml', { body: { yaml_text, workflow_map } }),
    seedServices: (t: string) =>
        call<{ service_key: string; created: boolean; note?: string }[]>(t, 'post', '/services/seed'),
    createServiceAgent: (t: string, id: number) => call<LeadService>(t, 'post', `/services/${id}/create-agent`),
    settings: (t: string) => call<LeadPipelineSettings>(t, 'get', '/settings'),
    saveSettings: (t: string, body: Partial<LeadPipelineSettings>) =>
        call<LeadPipelineSettings>(t, 'put', '/settings', { body }),
    checkSetup: (t: string) => call<SetupCheck>(t, 'post', '/settings/check'),
};

/** Download an export (the browser saves the file). */
export async function downloadLeadExport(
    token: string,
    params: { kind: 'results' | 'transferred'; format: 'csv' | 'xlsx'; batch_id?: number | null; view?: string | null; search?: string },
): Promise<void> {
    const query = Object.fromEntries(
        Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== ''),
    ) as Record<string, string>;
    const response = await client.get({
        url: `${BASE}/export`,
        headers: { Authorization: `Bearer ${token}` },
        query,
        parseAs: 'blob',
    });
    if (response.error) {
        throw new Error(detailFromError(response.error, 'Export failed'));
    }
    const blob = response.data as Blob;
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `lead_pipeline_${params.kind}.${params.format}`;
    a.click();
    URL.revokeObjectURL(url);
}

export const STAGE_LABELS: Record<string, string> = {
    incoming: 'Incoming',
    awaiting_decision: 'Awaiting decision',
    qualified_waiting: 'Qualified, waiting',
    calling: 'Calling',
    number_rejected: 'Number rejected',
    non_qualified: 'Non-Qualified',
    decision_error: 'Decision error',
    not_sent: 'Not sent',
    scored_qualified: 'Scored qualified',
    call_finished: 'Call finished',
    interrupted: 'Interrupted',
};
