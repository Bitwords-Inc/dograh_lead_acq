/**
 * The dashboard's API calls, sent to Dograh's backend with the signed-in
 * user's token. The ported dograh_caller components call paths like
 * `/api/summary`; they map to `/api/v1/lead-pipeline/dashboard/summary`.
 */
import { client } from '@/client/client.gen';

let tokenGetter: (() => Promise<string>) | null = null;

export function setDashboardTokenGetter(getter: (() => Promise<string>) | null): void {
    tokenGetter = getter;
}

export async function dashFetch(path: string, init: RequestInit = {}): Promise<Response> {
    const base = String(client.getConfig().baseUrl ?? '').replace(/\/+$/, '');
    const headers = new Headers(init.headers);
    if (tokenGetter) {
        const token = await tokenGetter();
        if (token) headers.set('Authorization', `Bearer ${token}`);
    }
    const tail = path.replace(/^\/api/, '');
    return fetch(`${base}/api/v1/lead-pipeline/dashboard${tail}`, { ...init, headers });
}

/** Upload a lead file (.xlsx/.csv/.json) as a new batch. */
export async function uploadLeadFile(
    file: File,
    opts: { score_only: boolean; retry_failed_calls: boolean },
): Promise<Response> {
    const base = String(client.getConfig().baseUrl ?? '').replace(/\/+$/, '');
    const form = new FormData();
    form.append('file', file);
    form.append('score_only', String(opts.score_only));
    form.append('retry_failed_calls', String(opts.retry_failed_calls));
    const headers = new Headers();
    if (tokenGetter) {
        const token = await tokenGetter();
        if (token) headers.set('Authorization', `Bearer ${token}`);
    }
    return fetch(`${base}/api/v1/lead-pipeline/runs/upload`, { method: 'POST', body: form, headers });
}
