"use client";

import { ArrowLeft, CheckCircle2, XCircle } from 'lucide-react';
import Link from 'next/link';
import { useCallback, useEffect, useState } from 'react';
import { toast } from 'sonner';

import {
    listProviderConnections,
    listTelephonyConfigurationsApiV1OrganizationsTelephonyConfigsGet,
} from '@/client/sdk.gen';
import { PageLayout, PageSection } from '@/components/layout/PageLayout';
import {
    leadPipelineApi,
    type LeadPipelineSettings,
    type SetupCheck,
} from '@/components/lead-pipeline/api';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from '@/components/ui/select';
import { Switch } from '@/components/ui/switch';
import { useAuth } from '@/lib/auth';

const list = (v: string) => v.split(',').map((s) => s.trim()).filter(Boolean);

/** Replaces dograh_caller's .env: streamer, Gemini, thresholds and call defaults. */
export default function LeadPipelineSettingsPage() {
    const { user, getAccessToken, redirectToLogin, loading } = useAuth();
    const [settings, setSettings] = useState<LeadPipelineSettings | null>(null);
    const [regionsText, setRegionsText] = useState('');
    const [extraFieldsText, setExtraFieldsText] = useState('');
    const [connections, setConnections] = useState<{ uuid: string; name: string; provider: string }[]>([]);
    const [telephony, setTelephony] = useState<{ id: number; name: string; is_default_outbound: boolean }[]>([]);
    const [check, setCheck] = useState<SetupCheck | null>(null);
    const [saving, setSaving] = useState(false);
    const [checking, setChecking] = useState(false);

    useEffect(() => {
        if (!loading && !user) redirectToLogin();
    }, [loading, user, redirectToLogin]);

    const load = useCallback(async () => {
        try {
            const token = await getAccessToken();
            const headers = { Authorization: `Bearer ${token}` };
            const [s, pc, tc] = await Promise.all([
                leadPipelineApi.settings(token),
                listProviderConnections({ headers }),
                listTelephonyConfigurationsApiV1OrganizationsTelephonyConfigsGet({ headers }),
            ]);
            setSettings(s);
            setRegionsText((s.allowed_phone_regions ?? []).join(', '));
            setExtraFieldsText((s.extra_fields ?? []).join(', '));
            setConnections(
                (pc.data ?? []).filter(
                    (c) =>
                        c.provider === 'google' ||
                        c.provider === 'google_realtime' ||
                        c.provider === 'google_vertex' ||
                        c.provider === 'google_vertex_realtime',
                ),
            );
            setTelephony(tc.data?.configurations ?? []);
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Failed to load settings');
        }
    }, [getAccessToken]);

    useEffect(() => {
        if (loading || !user) return;
        load();
    }, [loading, user, load]);

    const set = <K extends keyof LeadPipelineSettings>(key: K, value: LeadPipelineSettings[K]) =>
        setSettings((prev) => (prev ? { ...prev, [key]: value } : prev));

    const save = async () => {
        if (!settings) return;
        setSaving(true);
        try {
            const payload: LeadPipelineSettings = {
                ...settings,
                allowed_phone_regions: list(regionsText).map((r) => r.toUpperCase()),
                extra_fields: list(extraFieldsText),
            };
            const saved = await leadPipelineApi.saveSettings(await getAccessToken(), payload);
            setSettings(saved);
            setRegionsText((saved.allowed_phone_regions ?? []).join(', '));
            setExtraFieldsText((saved.extra_fields ?? []).join(', '));
            toast.success('Settings saved');
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Could not save the settings');
        } finally {
            setSaving(false);
        }
    };

    const runCheck = async () => {
        setChecking(true);
        try {
            setCheck(await leadPipelineApi.checkSetup(await getAccessToken()));
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Check failed');
        } finally {
            setChecking(false);
        }
    };

    if (!settings) {
        return <PageLayout title="Lead Pipeline settings"><div className="h-40 animate-pulse rounded bg-muted" /></PageLayout>;
    }

    const num = (key: keyof LeadPipelineSettings, opts: { min?: number; max?: number; step?: number } = {}) => (
        <Input type="number" {...opts} value={String(settings[key] ?? '')}
            onChange={(e) => set(key, (e.target.value === '' ? null : Number(e.target.value)) as never)} />
    );

    return (
        <PageLayout
            title="Lead Pipeline settings"
            description="Where leads come from, how Gemini qualifies them, and how qualified leads are called."
            actions={
                <div className="flex gap-2">
                    <Button variant="outline" asChild><Link href="/lead-pipeline"><ArrowLeft className="h-4 w-4" />Lead Pipeline</Link></Button>
                    <Button variant="outline" onClick={runCheck} disabled={checking}>{checking ? 'Checking…' : 'Check setup'}</Button>
                    <Button onClick={save} disabled={saving}>{saving ? 'Saving…' : 'Save'}</Button>
                </div>
            }
        >
            <div className="space-y-6">
                {check && (
                    <PageSection title={check.ok ? 'Everything is ready' : 'Setup needs attention'} description="Takes no leads and calls nobody.">
                        <ul className="space-y-2 text-sm">
                            {check.checks.map((c) => (
                                <li key={c.name} className="flex items-start gap-2">
                                    {c.ok ? <CheckCircle2 className="mt-0.5 h-4 w-4 text-green-600" /> : <XCircle className="mt-0.5 h-4 w-4 text-destructive" />}
                                    <span><span className="font-medium">{c.name}:</span> {c.message}</span>
                                </li>
                            ))}
                        </ul>
                    </PageSection>
                )}

                <PageSection title="Lead streamer" description="The scraper-side service that hands out new leads (GET /leads/next).">
                    <div className="grid gap-4 md:grid-cols-2">
                        <div className="space-y-1">
                            <Label>Streamer URL</Label>
                            <Input value={settings.lead_source_url} onChange={(e) => set('lead_source_url', e.target.value)} />
                        </div>
                        <div className="space-y-1">
                            <Label>Token (STREAM_TOKEN)</Label>
                            <Input type="password" autoComplete="off" value={settings.lead_source_token}
                                onChange={(e) => set('lead_source_token', e.target.value)} />
                        </div>
                        <div className="space-y-1">
                            <Label>Default leads per batch</Label>
                            {num('lead_batch_size', { min: 1, max: 1000 })}
                        </div>
                    </div>
                </PageSection>

                <PageSection title="Gemini qualification" description="Every lead is scored against each enabled service; the best score at or above the threshold wins.">
                    <div className="grid gap-4 md:grid-cols-2">
                        <div className="space-y-1">
                            <Label>Gemini API key from</Label>
                            <Select value={settings.gemini_provider_connection_uuid ?? 'inline'}
                                onValueChange={(v) => set('gemini_provider_connection_uuid', v === 'inline' ? null : v)}>
                                <SelectTrigger><SelectValue /></SelectTrigger>
                                <SelectContent>
                                    <SelectItem value="inline">Key below (or the server&apos;s GEMINI_API_KEY)</SelectItem>
                                    {connections.map((c) => <SelectItem key={c.uuid} value={c.uuid}>{c.name} ({c.provider})</SelectItem>)}
                                </SelectContent>
                            </Select>
                        </div>
                        {!settings.gemini_provider_connection_uuid && (
                            <div className="space-y-1">
                                <Label>Gemini API key</Label>
                                <Input type="password" autoComplete="off" value={settings.gemini_api_key}
                                    onChange={(e) => set('gemini_api_key', e.target.value)} />
                            </div>
                        )}
                        <div className="space-y-1">
                            <Label>Model</Label>
                            <Input value={settings.gemini_model} onChange={(e) => set('gemini_model', e.target.value)} />
                        </div>
                        <div className="space-y-1">
                            <Label>Thinking level</Label>
                            <Select value={settings.gemini_thinking_level} onValueChange={(v) => set('gemini_thinking_level', v)}>
                                <SelectTrigger><SelectValue /></SelectTrigger>
                                <SelectContent>
                                    {['MINIMAL', 'LOW', 'MEDIUM', 'HIGH'].map((l) => <SelectItem key={l} value={l}>{l}</SelectItem>)}
                                </SelectContent>
                            </Select>
                        </div>
                        <div className="space-y-1">
                            <Label>Qualification threshold (0.80 = 80%)</Label>
                            {num('interest_threshold', { min: 0.01, max: 1, step: 0.01 })}
                        </div>
                    </div>
                </PageSection>

                <PageSection title="Number checks">
                    <div className="grid gap-4 md:grid-cols-2">
                        <div className="space-y-1">
                            <Label>Allowed phone regions (comma separated)</Label>
                            <Input value={regionsText}
                                onChange={(e) => {
                                    setRegionsText(e.target.value);
                                    set('allowed_phone_regions', list(e.target.value).map((r) => r.toUpperCase()));
                                }} />
                        </div>
                        <label className="flex items-center gap-2 pt-6 text-sm">
                            <Switch checked={settings.skip_already_called} onCheckedChange={(v) => set('skip_already_called', v)} />
                            Never call a number that was already reached
                        </label>
                    </div>
                </PageSection>

                <PageSection title="Calling" description="Applied to the campaigns each batch creates.">
                    <div className="grid gap-4 md:grid-cols-2">
                        <div className="space-y-1">
                            <Label>Telephony configuration</Label>
                            <Select value={settings.telephony_configuration_id ? String(settings.telephony_configuration_id) : 'default'}
                                onValueChange={(v) => set('telephony_configuration_id', v === 'default' ? null : Number(v))}>
                                <SelectTrigger><SelectValue /></SelectTrigger>
                                <SelectContent>
                                    <SelectItem value="default">Organization default</SelectItem>
                                    {telephony.map((t) => <SelectItem key={t.id} value={String(t.id)}>{t.name}{t.is_default_outbound ? ' (default)' : ''}</SelectItem>)}
                                </SelectContent>
                            </Select>
                        </div>
                        <div className="space-y-1">
                            <Label>Max concurrent calls (empty = organization limit)</Label>
                            {num('max_concurrency', { min: 1 })}
                        </div>
                        <div className="space-y-1">
                            <Label>Calls started per second</Label>
                            {num('rate_limit_per_second', { min: 1 })}
                        </div>
                        <div className="space-y-1">
                            <Label>Extra lead fields sent to the agent (comma separated)</Label>
                            <Input value={extraFieldsText}
                                onChange={(e) => {
                                    setExtraFieldsText(e.target.value);
                                    set('extra_fields', list(e.target.value));
                                }} />
                        </div>
                        <label className="flex items-center gap-2 text-sm">
                            <Switch checked={settings.send_all_fields} onCheckedChange={(v) => set('send_all_fields', v)} />
                            Send every lead field to the agent
                        </label>
                    </div>
                </PageSection>

                <PageSection title="Calling hours" description="Each lead is called only inside this window in its own time zone (one campaign per zone). The course rule is 9 AM to 7 PM their time.">
                    <div className="grid gap-4 md:grid-cols-3">
                        <label className="flex items-center gap-2 text-sm">
                            <Switch checked={settings.calling_hours.enabled}
                                onCheckedChange={(v) => set('calling_hours', { ...settings.calling_hours, enabled: v })} />
                            Only call inside calling hours
                        </label>
                        <div className="space-y-1">
                            <Label>From (their time)</Label>
                            <Input type="time" value={settings.calling_hours.start_time}
                                onChange={(e) => set('calling_hours', { ...settings.calling_hours, start_time: e.target.value })} />
                        </div>
                        <div className="space-y-1">
                            <Label>Until (their time)</Label>
                            <Input type="time" value={settings.calling_hours.end_time}
                                onChange={(e) => set('calling_hours', { ...settings.calling_hours, end_time: e.target.value })} />
                        </div>
                        <div className="space-y-1 md:col-span-2">
                            <Label>Days</Label>
                            <div className="flex flex-wrap gap-3">
                                {['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((day, i) => (
                                    <label key={day} className="flex items-center gap-1 text-sm">
                                        <Switch checked={settings.calling_hours.days.includes(i)}
                                            onCheckedChange={(v) => set('calling_hours', {
                                                ...settings.calling_hours,
                                                days: v ? [...settings.calling_hours.days, i].sort() : settings.calling_hours.days.filter((d) => d !== i),
                                            })} />
                                        {day}
                                    </label>
                                ))}
                            </div>
                        </div>
                        <div className="space-y-1">
                            <Label>Time zone when a number&apos;s zone is unknown</Label>
                            <Input value={settings.calling_hours.fallback_timezone}
                                onChange={(e) => set('calling_hours', { ...settings.calling_hours, fallback_timezone: e.target.value })} />
                        </div>
                        <div className="space-y-1">
                            <Label>Closer named by course agents</Label>
                            <Input value={settings.closer_name} onChange={(e) => set('closer_name', e.target.value)} />
                        </div>
                        <div className="space-y-1">
                            <Label>Closer phone / SIP (for live transfer, optional)</Label>
                            <Input placeholder="+15551234567" value={settings.closer_phone ?? ''} onChange={(e) => set('closer_phone', e.target.value)} />
                        </div>
                    </div>
                </PageSection>

                <PageSection title="Retries" description="Quick retries happen inside the campaign; leads that still reach nobody can go into a follow-up batch.">
                    <div className="grid gap-4 md:grid-cols-3">
                        <label className="flex items-center gap-2 text-sm">
                            <Switch checked={settings.retry_config.enabled}
                                onCheckedChange={(v) => set('retry_config', { ...settings.retry_config, enabled: v })} />
                            Quick retries
                        </label>
                        <div className="space-y-1">
                            <Label>Quick retries per lead</Label>
                            <Input type="number" min={0} max={10} value={settings.retry_config.max_retries}
                                onChange={(e) => set('retry_config', { ...settings.retry_config, max_retries: Number(e.target.value) || 0 })} />
                        </div>
                        <div className="space-y-1">
                            <Label>Seconds between quick retries</Label>
                            <Input type="number" min={30} max={3600} value={settings.retry_config.retry_delay_seconds}
                                onChange={(e) => set('retry_config', { ...settings.retry_config, retry_delay_seconds: Number(e.target.value) || 120 })} />
                        </div>
                        {(['retry_on_busy', 'retry_on_no_answer', 'retry_on_voicemail'] as const).map((k) => (
                            <label key={k} className="flex items-center gap-2 text-sm">
                                <Switch checked={settings.retry_config[k]}
                                    onCheckedChange={(v) => set('retry_config', { ...settings.retry_config, [k]: v })} />
                                {k.replace('retry_on_', 'Retry on ').replace('_', ' ')}
                            </label>
                        ))}
                        <div className="space-y-1">
                            <Label>Follow-up batches per lead (max)</Label>
                            {num('retry_max_attempts', { min: 0, max: 10 })}
                        </div>
                    </div>
                </PageSection>
            </div>
        </PageLayout>
    );
}
