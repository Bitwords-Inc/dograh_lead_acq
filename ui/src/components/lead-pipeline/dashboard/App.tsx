"use client";

import Link from "next/link";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { BatchHistoryDropdown } from "./components/BatchHistoryDropdown";
import { BatchRunnerModal } from "./components/BatchRunnerModal";
import { CloseIcon, PhoneForwardIcon, PlayIcon, StopIcon } from "./components/Icons";
import { LeadDetailModal } from "./components/LeadDetailModal";
import { PipelineFlow } from "./components/PipelineFlow";
import { TransferredPanel } from "./components/TransferredPanel";
import { ViewModal } from "./components/ViewModal";
import { dashFetch } from "./lib/api";
import { formatClock, minutesSince, plural } from "./lib/format";
import { BatchInfo, OpenLeadRequest, OpenViewRequest, RunnerStatus, SummaryResponse, TransferredRow } from "./types";

const QUIET_AFTER_MINUTES = 30;

function headline(
  summary: SummaryResponse | null,
  runner: RunnerStatus | null,
  selectedBatch: BatchInfo | null,
  effectiveBatchId: string | null,
): React.ReactNode {
  if (runner?.active && (!summary || summary.nodes.incoming.total === 0) && (!effectiveBatchId || effectiveBatchId === runner.batch_id)) {
    return (
      <>
        <h2>Starting new batch</h2>
        <p>Pulling leads from the reverse proxy — only this job&apos;s leads will appear here.</p>
      </>
    );
  }
  if (!summary || !summary.tracker_found || summary.nodes.incoming.total === 0) {
    return (
      <>
        <h2>Your lead pipeline is ready</h2>
        <p>As soon as leads arrive, you will see each one checked, scored by AI and called here.</p>
      </>
    );
  }
  const { incoming, qualified, call_results, transferred } = summary.nodes;
  const inProgress =
    summary.activity.verifying + summary.activity.deciding + summary.activity.queued + summary.activity.calling;
  const scopeLabel =
    effectiveBatchId === "all"
      ? "across all batches"
      : selectedBatch
        ? `in ${selectedBatch.label}`
        : "";
  return (
    <>
      <h2>
        <em>{plural(transferred.total, "conversation")}</em> handed to your team from{" "}
        <em>{plural(incoming.total, "lead")}</em>
        {scopeLabel ? ` ${scopeLabel}` : ""}
      </h2>
      <p>
        {qualified.total.toLocaleString()} qualified · {plural(call_results.called, "call")} completed
        {inProgress > 0 ? ` · ${inProgress.toLocaleString()} in progress` : ""}
      </p>
    </>
  );
}

/** The Lead Pipeline dashboard (dograh_caller's dashboard, running inside Dograh). */
export const LeadPipelineDashboard: React.FC<{ initialBatchId?: string | null }> = ({ initialBatchId = null }) => {
  const [summary, setSummary] = useState<SummaryResponse | null>(null);
  const [runner, setRunner] = useState<RunnerStatus | null>(null);
  const [selectedBatchId, setSelectedBatchId] = useState<string | null>(initialBatchId);
  const [apiUnreachable, setApiUnreachable] = useState(false);
  const [transferredRows, setTransferredRows] = useState<TransferredRow[]>([]);
  const [activeView, setActiveView] = useState<OpenViewRequest | null>(null);
  const [activeLead, setActiveLead] = useState<OpenLeadRequest | null>(null);
  const [panelOpen, setPanelOpen] = useState(false);
  const [batchModalOpen, setBatchModalOpen] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [batchBusyId, setBatchBusyId] = useState<string | null>(null);
  const [savedScoreOnly, setSavedScoreOnly] = useState(false);
  const [batchActionError, setBatchActionError] = useState<string | null>(null);
  const [dismissedRunKey, setDismissedRunKey] = useState<string | null>(null);
  const runnerSeqRef = useRef(0);
  const selectedBatchRef = useRef<string | null>(initialBatchId);
  selectedBatchRef.current = selectedBatchId;

  const fetchSummary = useCallback(async (batchOverride?: string | null) => {
    const seqBefore = runnerSeqRef.current;
    const targetBatch = batchOverride !== undefined ? batchOverride : selectedBatchRef.current;
    const qs = targetBatch ? `?batch_id=${encodeURIComponent(targetBatch)}` : "";
    try {
      const resp = await dashFetch(`/api/summary${qs}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const json = (await resp.json()) as SummaryResponse;
      if (targetBatch === selectedBatchRef.current) {
        setSummary(json);
      }
      if (json.runner && runnerSeqRef.current === seqBefore) {
        setRunner(json.runner);
      }
      setApiUnreachable(false);
    } catch {
      setApiUnreachable(true);
    }
  }, []);

  const fetchTransferred = useCallback(async (batchId?: string | null) => {
    const qs = batchId ? `&batch_id=${encodeURIComponent(batchId)}` : "";
    try {
      const resp = await dashFetch(`/api/leads?view=transferred&page_size=200&sort=lead_id&order=desc${qs}`);
      if (!resp.ok) return;
      const json = await resp.json();
      setTransferredRows(Array.isArray(json.rows) ? json.rows : []);
    } catch {
      // Keep the current list through a brief connection problem.
    }
  }, []);

  const batches = summary?.batches ?? [];
  const effectiveBatchId = selectedBatchId ?? summary?.selected_batch_id ?? null;
  const selectedBatch = useMemo(
    () => (effectiveBatchId && effectiveBatchId !== "all" ? batches.find((b) => b.batch_id === effectiveBatchId) ?? null : null),
    [batches, effectiveBatchId],
  );
  const latestBatch = batches[0] ?? null;
  const startableBatches = useMemo(() => batches.filter((b) => b.can_start), [batches]);
  const anyBatchActive = Boolean(runner?.active || batches.some((b) => b.is_active));
  const viewingHistory = Boolean(
    (effectiveBatchId === "all" && batches.length > 1) ||
      (selectedBatch && latestBatch && selectedBatch.batch_id !== latestBatch.batch_id),
  );

  useEffect(() => {
    fetchSummary();
  }, [fetchSummary]);

  useEffect(() => {
    if (summary?.tracker_found) fetchTransferred(effectiveBatchId);
    else if (summary) setTransferredRows([]);
  }, [summary?.data_as_of, summary?.tracker_found, effectiveBatchId, fetchTransferred]);

  useEffect(() => {
    const interval = anyBatchActive ? 1500 : Math.max(2000, (summary?.refresh_seconds ?? 5) * 1000);
    const timer = setInterval(() => {
      if (!document.hidden) fetchSummary();
    }, interval);
    return () => clearInterval(timer);
  }, [anyBatchActive, summary?.refresh_seconds, fetchSummary]);

  const handleRunnerStarted = useCallback(
    (nextStatus: RunnerStatus) => {
      runnerSeqRef.current += 1;
      setRunner(nextStatus);
      setDismissedRunKey(null);
      setBatchModalOpen(false);
      setActiveView(null);
      setActiveLead(null);
      if (nextStatus.batch_id) {
        selectedBatchRef.current = nextStatus.batch_id;
        setSelectedBatchId(nextStatus.batch_id);
        setTransferredRows([]);
        fetchSummary(nextStatus.batch_id);
      } else {
        fetchSummary();
      }
    },
    [fetchSummary],
  );

  const handleSelectBatch = useCallback(
    (batchId: string) => {
      selectedBatchRef.current = batchId;
      setSelectedBatchId(batchId);
      setBatchActionError(null);
      setActiveView(null);
      setActiveLead(null);
      fetchSummary(batchId);
    },
    [fetchSummary],
  );

  const handleBatchAction = useCallback(
    async (batchId: string, action: "start" | "stop" | "rerun-errors") => {
      setBatchBusyId(batchId);
      setBatchActionError(null);
      try {
        const resp = await dashFetch(`/api/batches/${encodeURIComponent(batchId)}/${action}`, {
          method: "POST",
          ...(action === "start"
            ? {
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ score_only: savedScoreOnly }),
              }
            : {}),
        });
        const payload = await resp.json().catch(() => null);
        if (!resp.ok) {
          const msg =
            (payload && typeof payload === "object" && "detail" in payload && typeof payload.detail === "string"
              ? payload.detail
              : null) ?? `Action failed (HTTP ${resp.status}).`;
          setBatchActionError(msg);
          return;
        }
        selectedBatchRef.current = batchId;
        setSelectedBatchId(batchId);
        setSummary(payload as SummaryResponse);
        if (payload && typeof payload === "object" && "runner" in payload && payload.runner) {
          setRunner(payload.runner as RunnerStatus);
        }
      } catch {
        setBatchActionError("Could not reach the dashboard server.");
      } finally {
        setBatchBusyId(null);
      }
    },
    [savedScoreOnly],
  );

  const handleStopRunner = useCallback(async () => {
    if (stopping) return;
    setStopping(true);
    try {
      const resp = await dashFetch("/api/runner/stop", { method: "POST" });
      if (resp.ok) {
        const nextStatus = (await resp.json()) as RunnerStatus;
        runnerSeqRef.current += 1;
        setRunner(nextStatus);
      }
      fetchSummary();
    } catch {
      // Keep UI responsive; next summary poll reconciles state.
    } finally {
      setStopping(false);
    }
  }, [stopping, fetchSummary]);

  const status = useMemo(() => {
    if (apiUnreachable) return { text: "Reconnecting", tone: "bad" };
    if (!summary) return { text: "Loading", tone: "quiet" };
    if (summary.stale) return { text: "Showing last saved data", tone: "warn" };
    if (!summary.tracker_found) return { text: "Waiting for first leads", tone: "quiet" };
    const a = summary.activity;
    const working = a.verifying + a.deciding + a.queued + a.calling > 0;
    if (!working) return { text: "Up to date", tone: "good" };
    const quietFor = minutesSince(summary.data_as_of);
    if (quietFor !== null && quietFor > QUIET_AFTER_MINUTES) return { text: "No recent activity", tone: "warn" };
    return { text: "Working live", tone: "live" };
  }, [apiUnreachable, summary]);

  const closeView = useCallback(() => setActiveView(null), []);
  const closeLead = useCallback(() => setActiveLead(null), []);
  const openView = useCallback((request: OpenViewRequest) => setActiveView(request), []);
  const openLead = useCallback((request: OpenLeadRequest) => setActiveLead(request), []);
  const navigateLead = useCallback(
    (id: string) => setActiveLead((current) => (current ? { ...current, id, section: undefined } : current)),
    [],
  );

  const runKey = runner ? `${runner.state}:${runner.started_at ?? ""}:${runner.finished_at ?? ""}` : null;
  const showRunnerStrip = Boolean(
    runner && (runner.active || (runner.state !== "idle" && dismissedRunKey !== runKey)),
  );
  const runnerProgressPct = useMemo(() => {
    if (!runner || runner.total_batches <= 0) return 0;
    if (runner.state === "completed") return 100;
    const completed = runner.batches_completed;
    const activeFraction = runner.active ? Math.max(completed, Math.max(0, runner.current_batch - 1) + 0.35) : completed;
    return Math.min(100, Math.round((activeFraction / runner.total_batches) * 100));
  }, [runner]);

  return (
    <div className="app-shell">
      <header className="top-bar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            <span />
            <span />
            <span />
          </span>
          <h1>Lead Pipeline</h1>
          {summary?.demo && <span className="demo-chip">Demo data</span>}
        </div>
        <div className="top-status">
          <span className="rule-chip">Qualifies at {Math.round((summary?.threshold ?? 0.8) * 100)}%+</span>
          {summary?.data_as_of && <span className="updated">Updated {formatClock(summary.data_as_of)}</span>}
          <span className={`status-pill tone-${status.tone}`} role="status">
            <span className="status-light" aria-hidden="true" />
            {status.text}
          </span>
          <BatchHistoryDropdown
            batches={batches}
            selectedBatchId={effectiveBatchId}
            onSelect={handleSelectBatch}
          />
          {runner?.active ? (
            <div className="runner-top-controls">
              <span className="runner-mini-progress">
                Batch {Math.max(1, runner.current_batch)}/{runner.total_batches}
              </span>
              <button
                type="button"
                className="runner-btn tone-stop"
                disabled={runner.state === "stopping" || stopping}
                onClick={handleStopRunner}
              >
                <StopIcon size={13} />
                {runner.state === "stopping" || stopping ? "Stopping..." : "Stop"}
              </button>
            </div>
          ) : (
            <button
              type="button"
              className="runner-btn tone-start"
              onClick={() => setBatchModalOpen(true)}
            >
              <PlayIcon size={13} />
              Start Batch
            </button>
          )}
          <Link href="/lead-pipeline/services" className="top-link">Services</Link>
          <Link href="/lead-pipeline/settings" className="top-link">Settings</Link>
          <button type="button" className="panel-toggle" onClick={() => setPanelOpen((open) => !open)} aria-expanded={panelOpen}>
            <PhoneForwardIcon size={15} />
            {summary?.nodes.transferred.total ?? 0}
            <span className="sr-only"> transferred calls</span>
          </button>
        </div>
      </header>

      <div className="workspace">
        <main className="main-pane">
          {apiUnreachable && (
            <div className="notice tone-bad" role="alert">
              The dashboard lost its connection. It will reconnect automatically.
            </div>
          )}
          {summary?.stale && !apiUnreachable && (
            <div className="notice tone-warn" role="status">
              Showing the last saved data while new results are being written.
            </div>
          )}
          {showRunnerStrip && runner && (
            <section className={`runner-strip state-${runner.state}`} aria-live="polite" aria-label="Batch run status">
              <div className="runner-strip-top">
                <div className="runner-strip-title">
                  <span className={`runner-strip-badge state-${runner.state}`}>
                    <span className="runner-strip-dot" aria-hidden="true" />
                    {runner.state === "running"
                      ? "Running"
                      : runner.state === "stopping"
                        ? "Stopping"
                        : runner.state === "completed"
                          ? "Completed"
                          : runner.state === "stopped"
                            ? "Stopped"
                            : "Error"}
                  </span>
                  <strong className="runner-strip-batch">
                    {runner.active
                      ? `Batch ${Math.max(1, runner.current_batch)} of ${runner.total_batches}`
                      : `${runner.batches_completed} of ${runner.total_batches} ${runner.total_batches === 1 ? "batch" : "batches"}`}
                  </strong>
                  <span className="runner-strip-counts">
                    {runner.leads_fetched.toLocaleString()} fetched · {runner.leads_processed.toLocaleString()} processed
                  </span>
                </div>
                <div className="runner-strip-right">
                  {runner.message && (
                    <span className="runner-strip-msg">{runner.error || runner.message}</span>
                  )}
                  {!runner.active && runKey && (
                    <button
                      type="button"
                      className="icon-btn runner-strip-close"
                      onClick={() => setDismissedRunKey(runKey)}
                      aria-label="Dismiss batch run status"
                    >
                      <CloseIcon size={14} />
                    </button>
                  )}
                </div>
              </div>
              <div className="runner-progress-track" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={runnerProgressPct}>
                <span
                  className={`runner-progress-fill ${runner.active ? "is-active" : ""}`}
                  style={{ width: `${runnerProgressPct}%` }}
                />
              </div>
            </section>
          )}
          {viewingHistory && latestBatch && (
            <div className="history-banner" role="status">
              <span>
                Viewing{" "}
                <strong>
                  {effectiveBatchId === "all" ? "All Batches" : selectedBatch?.label ?? "previous batch"}
                </strong>
                .{" "}
                {runner?.active
                  ? "A new batch is currently running."
                  : "Switch back to see the latest batch."}
              </span>
              <button
                type="button"
                className="history-banner-btn"
                onClick={() => handleSelectBatch(latestBatch.batch_id)}
              >
                {runner?.active ? "View Live Batch" : "Switch to Latest"}
              </button>
            </div>
          )}
          {(selectedBatch?.can_start ||
            selectedBatch?.can_rerun_errors ||
            (selectedBatch?.is_active && selectedBatch.source_type !== "lead_streamer") ||
            (!selectedBatch && startableBatches.length > 0) ||
            startableBatches.length > 0) && (
            <section className="saved-batches-bar" aria-label="Saved and active batch controls">
              <div className="saved-batches-info">
                {selectedBatch?.is_active && selectedBatch.source_type !== "lead_streamer" ? (
                  <>
                    <span className="batch-badge tone-live">Running</span>
                    <strong>{selectedBatch.label}</strong>
                    <span className="saved-batches-meta">
                      {selectedBatch.unfinished_leads ?? selectedBatch.in_progress} lead(s) remaining
                    </span>
                  </>
                ) : selectedBatch?.can_start ? (
                  <>
                    <span className="batch-badge tone-warn">
                      {selectedBatch.status === "failed"
                        ? "Failed"
                        : selectedBatch.status === "interrupted"
                          ? "Stopped"
                          : "Not started"}
                    </span>
                    <strong>{selectedBatch.label}</strong>
                    <span className="saved-batches-meta">
                      {(selectedBatch.unfinished_leads ?? selectedBatch.total_leads).toLocaleString()} lead(s) ready
                      {selectedBatch.last_error ? ` · ${selectedBatch.last_error}` : ""}
                    </span>
                  </>
                ) : selectedBatch?.can_rerun_errors ? (
                  <>
                    <span className="batch-badge tone-warn">Needs retry</span>
                    <strong>{selectedBatch.label}</strong>
                    <span className="saved-batches-meta">
                      {selectedBatch.decision_errors} Gemini scoring error(s)
                    </span>
                  </>
                ) : (
                  <>
                    <span className="batch-badge tone-warn">Saved batches</span>
                    <strong>
                      {startableBatches.length} waiting {startableBatches.length === 1 ? "batch" : "batches"}
                    </strong>
                    <span className="saved-batches-meta">
                      Pick a saved batch to inspect or start it:
                    </span>
                    <div className="saved-batches-chips">
                      {startableBatches.slice(0, 6).map((b) => (
                        <button
                          key={b.batch_id}
                          type="button"
                          className="history-banner-btn"
                          onClick={() => handleSelectBatch(b.batch_id)}
                        >
                          #{b.batch_id} ({b.unfinished_leads ?? b.total_leads})
                        </button>
                      ))}
                    </div>
                  </>
                )}
              </div>
              <div className="saved-batches-actions">
                {selectedBatch?.can_start && (
                  <>
                    <label className="saved-score-only">
                      <input
                        type="checkbox"
                        checked={savedScoreOnly}
                        disabled={batchBusyId === selectedBatch.batch_id}
                        onChange={(e) => setSavedScoreOnly(e.target.checked)}
                      />
                      <span>Score only</span>
                    </label>
                    <button
                      type="button"
                      className="runner-btn tone-start"
                      disabled={batchBusyId === selectedBatch.batch_id}
                      onClick={() => handleBatchAction(selectedBatch.batch_id, "start")}
                    >
                      <PlayIcon size={12} />
                      {batchBusyId === selectedBatch.batch_id
                        ? "Starting..."
                        : selectedBatch.status === "waiting"
                          ? "Start Batch"
                          : "Resume Batch"}
                    </button>
                  </>
                )}
                {selectedBatch?.is_active && selectedBatch.source_type !== "lead_streamer" && (
                  <button
                    type="button"
                    className="runner-btn tone-stop"
                    disabled={batchBusyId === selectedBatch.batch_id}
                    onClick={() => handleBatchAction(selectedBatch.batch_id, "stop")}
                  >
                    <StopIcon size={12} />
                    {batchBusyId === selectedBatch.batch_id ? "Stopping..." : "Stop Batch"}
                  </button>
                )}
                {selectedBatch?.can_rerun_errors && (
                  <button
                    type="button"
                    className="history-banner-btn"
                    disabled={batchBusyId === selectedBatch.batch_id}
                    onClick={() => handleBatchAction(selectedBatch.batch_id, "rerun-errors")}
                  >
                    {batchBusyId === selectedBatch.batch_id
                      ? "Retrying..."
                      : `Retry ${selectedBatch.decision_errors} error(s)`}
                  </button>
                )}
              </div>
              {batchActionError && (
                <div className="saved-batches-error" role="alert">
                  {batchActionError}
                  {!savedScoreOnly && batchActionError.toLowerCase().includes("calls cannot be placed") && (
                    <> Tick <strong>Score only</strong> to score this batch without placing calls, or configure Telephony in Settings.</>
                  )}
                </div>
              )}
            </section>
          )}
          <div className="headline">{headline(summary, runner, selectedBatch, effectiveBatchId)}</div>
          <PipelineFlow summary={summary} onOpen={openView} />
        </main>

        <TransferredPanel
          total={summary?.nodes.transferred.total ?? 0}
          rows={transferredRows}
          services={summary?.services ?? []}
          openOnSmallScreens={panelOpen}
          onCloseSmallScreen={() => setPanelOpen(false)}
          onSelectLead={openLead}
          onOpenAll={() => setActiveView({ view: "transferred" })}
        />
      </div>

      {batchModalOpen && (
        <BatchRunnerModal
          defaultBatchSize={runner?.batch_size || 300}
          defaultNumBatches={runner?.total_batches || 1}
          sourceUrl={runner?.source_url ?? null}
          demo={Boolean(summary?.demo)}
          defaultRetryFailedCalls={Boolean(runner?.retry_failed_calls)}
          pendingLeads={runner?.pending_leads ?? 0}
          onClose={() => setBatchModalOpen(false)}
          onStarted={handleRunnerStarted}
        />
      )}

      {activeView && summary && (
        <ViewModal
          key={`${effectiveBatchId ?? "latest"}:${activeView.view}:${activeView.filter ?? ""}`}
          view={activeView.view}
          batchId={effectiveBatchId}
          initialFilter={activeView.filter}
          summary={summary}
          isDetailOpen={activeLead !== null}
          onClose={closeView}
          onSelectLead={openLead}
        />
      )}

      {activeLead && (
        <LeadDetailModal
          leadId={activeLead.id}
          leadIds={activeLead.list}
          section={activeLead.section}
          dataAsOf={summary?.data_as_of ?? null}
          services={summary?.services ?? []}
          onNavigate={navigateLead}
          onClose={closeLead}
        />
      )}
    </div>
  );
};
