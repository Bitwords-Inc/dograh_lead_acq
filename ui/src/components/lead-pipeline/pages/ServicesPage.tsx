"use client";

import { ArrowLeft, FileUp, Library, Plus, Sparkles, Trash2 } from 'lucide-react';
import Link from 'next/link';
import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';

import { getWorkflowsSummaryApiV1WorkflowSummaryGet } from '@/client/sdk.gen';
import { PageLayout, PageSection } from '@/components/layout/PageLayout';
import { leadPipelineApi, type LeadService } from '@/components/lead-pipeline/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
    Dialog,
    DialogContent,
    DialogFooter,
    DialogHeader,
    DialogTitle,
} from '@/components/ui/dialog';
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
import { Textarea } from '@/components/ui/textarea';
import { useAuth } from '@/lib/auth';

type Draft = {
    id?: number;
    service_key: string;
    name: string;
    description: string;
    good_fit: string;
    not_a_fit: string;
    workflow_id: number | null;
    enabled: boolean;
    sort_order: number;
};

const EMPTY: Draft = {
    service_key: '', name: '', description: '', good_fit: '', not_a_fit: '',
    workflow_id: null, enabled: true, sort_order: 0,
};

/** The services Gemini scores every lead against (was services.yaml). */
export default function LeadServicesPage() {
    const { user, getAccessToken, redirectToLogin, loading } = useAuth();
    const [services, setServices] = useState<LeadService[]>([]);
    const [agents, setAgents] = useState<{ id: number; name: string }[]>([]);
    const [draft, setDraft] = useState<Draft | null>(null);
    const [saving, setSaving] = useState(false);
    const yamlInput = useRef<HTMLInputElement>(null);

    useEffect(() => {
        if (!loading && !user) redirectToLogin();
    }, [loading, user, redirectToLogin]);

    const load = useCallback(async () => {
        try {
            const token = await getAccessToken();
            const [list, workflows] = await Promise.all([
                leadPipelineApi.services(token),
                getWorkflowsSummaryApiV1WorkflowSummaryGet({ headers: { Authorization: `Bearer ${token}` } }),
            ]);
            setServices(list);
            setAgents((workflows.data ?? []).map((w) => ({ id: w.id, name: w.name })));
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Failed to load services');
        }
    }, [getAccessToken]);

    useEffect(() => {
        if (loading || !user) return;
        load();
    }, [loading, user, load]);

    const save = async () => {
        if (!draft) return;
        setSaving(true);
        try {
            const token = await getAccessToken();
            const { id, ...body } = draft;
            if (id) {
                await leadPipelineApi.updateService(token, id, {
                    ...body,
                    workflow_id: body.workflow_id ?? undefined,
                    clear_workflow: body.workflow_id === null,
                } as Partial<LeadService> & { clear_workflow: boolean });
            } else {
                await leadPipelineApi.createService(token, body as Partial<LeadService>);
            }
            toast.success('Service saved');
            setDraft(null);
            await load();
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Could not save the service');
        } finally {
            setSaving(false);
        }
    };

    const remove = async (service: LeadService) => {
        if (!window.confirm(`Delete service "${service.name}"? Leads already scored keep their results.`)) return;
        try {
            await leadPipelineApi.deleteService(await getAccessToken(), service.id);
            await load();
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Could not delete the service');
        }
    };

    const importYaml = async (file: File) => {
        try {
            const results = await leadPipelineApi.importYaml(await getAccessToken(), await file.text(), {});
            const disabled = results.filter((r) => r.enabled === false).length;
            toast.success(`Imported ${results.length} service(s)${disabled ? `; ${disabled} disabled until you pick their agent` : ''}`);
            await load();
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Import failed');
        }
    };

    const seed = async () => {
        try {
            const results = await leadPipelineApi.seedServices(await getAccessToken());
            const added = results.filter((r) => r.created).length;
            toast.success(added ? `Added ${added} standard service(s). Create their agents to turn them on.` : 'All standard services are already here.');
            await load();
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Could not load the standard services');
        }
    };

    const [creatingAgent, setCreatingAgent] = useState<number | null>(null);
    const createAgent = async (service: LeadService) => {
        if (service.workflow_id && !window.confirm(`"${service.name}" already has an agent. Create a new course agent and switch the service to it?`)) return;
        setCreatingAgent(service.id);
        try {
            const updated = await leadPipelineApi.createServiceAgent(await getAccessToken(), service.id);
            toast.success(`Created "${updated.workflow_name}" and turned the service on. Check its voice and models in Agents before calling real leads.`);
            await load();
        } catch (error) {
            toast.error(error instanceof Error ? error.message : 'Could not create the agent');
        } finally {
            setCreatingAgent(null);
        }
    };

    return (
        <PageLayout
            title="Lead services"
            description="What you sell. Gemini scores every lead against each enabled service; a lead at or above the threshold is called by that service's agent."
            actions={
                <div className="flex gap-2">
                    <Button variant="outline" asChild><Link href="/lead-pipeline"><ArrowLeft className="h-4 w-4" />Lead Pipeline</Link></Button>
                    <input ref={yamlInput} type="file" accept=".yaml,.yml" className="hidden"
                        onChange={(e) => { const f = e.target.files?.[0]; if (f) importYaml(f); e.target.value = ''; }} />
                    <Button variant="outline" onClick={seed}><Library className="h-4 w-4" />Load standard services</Button>
                    <Button variant="outline" onClick={() => yamlInput.current?.click()}><FileUp className="h-4 w-4" />Import services.yaml</Button>
                    <Button onClick={() => setDraft({ ...EMPTY, sort_order: services.length + 1 })}><Plus className="h-4 w-4" />Add service</Button>
                </div>
            }
        >
            <PageSection title="Services" description={`${services.length} service(s)`}>
                {services.length === 0 ? (
                    <p className="py-6 text-center text-muted-foreground">No services yet. Load the standard services (Draftliner, Paradise Estimating, Growth Engine), add one, or import dograh_caller&apos;s services.yaml.</p>
                ) : (
                    <div className="space-y-3">
                        {services.map((s) => (
                            <div key={s.id} className="flex flex-wrap items-start justify-between gap-3 rounded-md border p-4">
                                <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <span className="font-medium">{s.name}</span>
                                        <code className="text-xs text-muted-foreground">{s.service_key}</code>
                                        {s.enabled ? <Badge>enabled</Badge> : <Badge variant="outline">disabled</Badge>}
                                    </div>
                                    <p className="mt-1 text-sm text-muted-foreground">
                                        Agent: {s.workflow_name ?? <span className="text-destructive">none - leads for this service are not called</span>}
                                    </p>
                                    {s.required_variables.length > 0 && (
                                        <p className="mt-1 text-xs text-muted-foreground">
                                            The agent needs: {s.required_variables.map((v) => `{{${v}}}`).join(', ')} (leads without them are not sent)
                                        </p>
                                    )}
                                    <p className="mt-2 line-clamp-2 text-sm">{s.description}</p>
                                </div>
                                <div className="flex gap-2">
                                    <Button size="sm" variant="outline" disabled={creatingAgent === s.id} onClick={() => createAgent(s)}
                                            title="Build a calling agent from the Built to Close course and link it">
                                            <Sparkles className="h-4 w-4" />{creatingAgent === s.id ? 'Creating...' : 'Create course agent'}
                                        </Button>
                                    <Button size="sm" variant="outline" onClick={() => setDraft({ ...s })}>Edit</Button>
                                    <Button size="sm" variant="ghost" onClick={() => remove(s)}><Trash2 className="h-4 w-4" /></Button>
                                </div>
                            </div>
                        ))}
                    </div>
                )}
            </PageSection>

            <Dialog open={draft !== null} onOpenChange={(open) => { if (!open) setDraft(null); }}>
                <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
                    <DialogHeader><DialogTitle>{draft?.id ? 'Edit service' : 'Add service'}</DialogTitle></DialogHeader>
                    {draft && (
                        <div className="space-y-4">
                            <div className="grid grid-cols-2 gap-4">
                                <div className="space-y-1">
                                    <Label>Name</Label>
                                    <Input value={draft.name} onChange={(e) => setDraft({ ...draft, name: e.target.value })} />
                                </div>
                                <div className="space-y-1">
                                    <Label>Key (lowercase, digits, _)</Label>
                                    <Input value={draft.service_key}
                                        onChange={(e) => setDraft({ ...draft, service_key: e.target.value.toLowerCase().replace(/[^a-z0-9_]/g, '_') })} />
                                </div>
                            </div>
                            <div className="space-y-1">
                                <Label>Calling agent</Label>
                                <Select value={draft.workflow_id ? String(draft.workflow_id) : 'none'}
                                    onValueChange={(v) => setDraft({ ...draft, workflow_id: v === 'none' ? null : Number(v) })}>
                                    <SelectTrigger><SelectValue placeholder="Choose an agent" /></SelectTrigger>
                                    <SelectContent>
                                        <SelectItem value="none">No agent (don&apos;t call)</SelectItem>
                                        {agents.map((a) => <SelectItem key={a.id} value={String(a.id)}>{a.name}</SelectItem>)}
                                    </SelectContent>
                                </Select>
                                <p className="text-xs text-muted-foreground">Calls use the agent&apos;s published version; publish after every change.</p>
                            </div>
                            <div className="space-y-1">
                                <Label>What the service is</Label>
                                <Textarea rows={5} value={draft.description} onChange={(e) => setDraft({ ...draft, description: e.target.value })} />
                            </div>
                            <div className="space-y-1">
                                <Label>Good fit</Label>
                                <Textarea rows={4} value={draft.good_fit} onChange={(e) => setDraft({ ...draft, good_fit: e.target.value })} />
                            </div>
                            <div className="space-y-1">
                                <Label>Not a fit (say which leads belong to another service)</Label>
                                <Textarea rows={4} value={draft.not_a_fit} onChange={(e) => setDraft({ ...draft, not_a_fit: e.target.value })} />
                            </div>
                            <div className="flex items-center gap-6">
                                <label className="flex items-center gap-2 text-sm">
                                    <Switch checked={draft.enabled} onCheckedChange={(v) => setDraft({ ...draft, enabled: v })} />Enabled
                                </label>
                                <div className="flex items-center gap-2 text-sm">
                                    <Label>Order</Label>
                                    <Input className="w-20" type="number" value={draft.sort_order}
                                        onChange={(e) => setDraft({ ...draft, sort_order: Number(e.target.value) || 0 })} />
                                </div>
                            </div>
                        </div>
                    )}
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setDraft(null)}>Cancel</Button>
                        <Button onClick={save} disabled={saving || !draft?.name || !draft?.service_key || !draft?.description}>
                            {saving ? 'Saving…' : 'Save'}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </PageLayout>
    );
}
