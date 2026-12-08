import { useEffect, useRef } from "react";
import { ArrowRight, Robot, SpinnerGap, WarningCircle } from "@phosphor-icons/react";
import {
  LLM_DETAIL_FIRST_QUERY,
  LLM_PICK_CAPTION,
  LLM_SHADOW_NOTICE,
  armReturnLabel,
  formatCost,
  formatLatency,
  formatTokens,
  llmPilotDisplayState,
  llmRunNotices,
  pairStatusLabel,
  pairStatusTone,
  pairedEvidenceDisplay,
  pickReturnLabel,
  pilotOptionLabel,
  runDetailForSelection,
  runStatusLabel,
  runStatusTone,
  valueTone,
  wonLabel,
} from "../data/llmPilotViewModel.mjs";
import type {
  LlmPilotEvidence,
  LlmPilotPayload,
  LlmPilotSession,
  LlmPilotSummary,
  LlmRunDetail,
} from "../domain/llmPilot";

type LoadStatus = "idle" | "loading" | "loaded" | "error";

function displayDate(value: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  return new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short", year: "numeric" })
    .format(new Date(`${value}T12:00:00`));
}

function StatusChip({ tone, children }: { tone: string; children: string }) {
  return <span className={`evidence-status evidence-status-${tone}`}>{children}</span>;
}

function PilotHeader({ pilots, selected, loading, onSelectPilot }: {
  pilots: LlmPilotSummary[];
  selected: LlmPilotSummary;
  loading: boolean;
  onSelectPilot: (name: string) => void;
}) {
  return (
    <section className="panel llm-pilot-header" aria-labelledby="llm-pilot-title">
      <div className="llm-pilot-identity">
        <p className="eyebrow">Selected shadow pilot</p>
        <h3 id="llm-pilot-title">{selected.modelId}</h3>
        <div className="tag-row">
          <span className="tag">Prompt {selected.promptVersion}</span>
          <StatusChip tone={selected.status}>{selected.status.replaceAll("_", " ")}</StatusChip>
          {selected.isConfigured && <span className="tag tag-blue">Configured</span>}
        </div>
      </div>
      {pilots.length > 1 && (
        <label className="review-date-control llm-pilot-select">
          <span>Pilot (model · prompt version)</span>
          <select
            value={selected.name}
            disabled={loading}
            onChange={(event) => onSelectPilot(event.target.value)}
          >
            {pilots.map((pilot) => (
              <option value={pilot.name} key={pilot.name}>{pilotOptionLabel(pilot)}</option>
            ))}
          </select>
        </label>
      )}
    </section>
  );
}

function EvidenceKpis({ evidence }: { evidence: LlmPilotEvidence }) {
  const shown = pairedEvidenceDisplay(evidence)!;
  return (
    <section className="panel llm-kpi-panel" aria-labelledby="llm-kpi-title">
      <div className="lab-panel-heading">
        <h3 id="llm-kpi-title">Paired evidence</h3>
        <span className="llm-muted">Since signal date {displayDate(evidence.startedSignalDate)}</span>
      </div>
      <dl className="lab-kpi-grid">
        <div><dt>Paired sessions</dt><dd>{shown.sessions}</dd></div>
        <div><dt>LLM session wins</dt><dd>{shown.llmSessionWins}</dd></div>
        <div><dt>Quant compounded</dt><dd className={shown.quantCompounded.tone}>{shown.quantCompounded.text}</dd></div>
        <div><dt>LLM compounded</dt><dd className={shown.llmCompounded.tone}>{shown.llmCompounded.text}</dd></div>
        <div><dt>Edge (LLM − quant)</dt><dd className={shown.edge.tone}>{shown.edge.text}</dd></div>
        <div><dt>Incomplete sessions</dt><dd>{shown.incompleteSessions}</dd></div>
        <div><dt>Unpaired sessions</dt><dd>{shown.unpairedSessions}</dd></div>
      </dl>
      <p className="llm-muted llm-kpi-note">Only reviewed sessions where both arms are complete count toward the comparison.</p>
    </section>
  );
}

function SessionList({ sessions, totalSessions, sessionLimit, selectedRunId, onSelect }: {
  sessions: LlmPilotSession[];
  totalSessions: number;
  sessionLimit: number;
  selectedRunId: number | null;
  onSelect: (runId: number) => void;
}) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const selectedRowRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    const list = listRef.current;
    const row = selectedRowRef.current;
    if (!list || !row) return;
    const listRect = list.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    if (rowRect.top < listRect.top || rowRect.bottom > listRect.bottom) {
      list.scrollTop += rowRect.top - listRect.top - (listRect.height - rowRect.height) / 2;
    }
  }, [selectedRunId]);

  return (
    <section className="panel review-history-panel" aria-labelledby="llm-session-title">
      <h2 id="llm-session-title">Session history <span>• {totalSessions}</span></h2>
      {totalSessions > sessions.length && (
        <p className="llm-muted llm-session-bound">Showing the newest {sessionLimit} of {totalSessions} sessions.</p>
      )}
      <div className="review-history-columns llm-session-columns" aria-hidden="true">
        <span>Signal / trade</span><span>Quant / LLM</span><span>Pair</span>
      </div>
      {sessions.length === 0 ? (
        <p className="review-history-empty">No published LLM runs for this pilot yet.</p>
      ) : (
        <div className="review-history-list" ref={listRef} aria-label="Published LLM runs">
          {sessions.map((session) => {
            const selected = selectedRunId === session.runId;
            return (
              <button
                type="button"
                aria-current={selected ? "true" : undefined}
                className={`review-history-row llm-session-row ${selected ? "is-selected" : ""}`}
                key={session.runId}
                ref={selected ? selectedRowRef : undefined}
                onClick={() => onSelect(session.runId)}
                aria-label={`Run ${session.runId}, signal ${session.signalDate}, target trade ${session.targetTradeDate}, ${runStatusLabel(session.runStatus)}, ${pairStatusLabel(session.pairStatus)}`}
              >
                <span className="history-row-date">
                  <strong>{displayDate(session.signalDate)}</strong>
                  <small>Trade {displayDate(session.targetTradeDate)}</small>
                  <small>Run #{session.runId} <StatusChip tone={runStatusTone(session.runStatus)}>{runStatusLabel(session.runStatus)}</StatusChip></small>
                </span>
                <span className="history-wins">
                  <span className={valueTone(session.quant?.avgReturn)}>Q {armReturnLabel(session.quant)}</span>
                  <span className={valueTone(session.llm?.avgReturn)}>L {armReturnLabel(session.llm)}</span>
                </span>
                <span className="llm-pair-cell">
                  <StatusChip tone={pairStatusTone(session.pairStatus)}>{pairStatusLabel(session.pairStatus)}</StatusChip>
                </span>
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}

function ReturnCell({ value, reviewDate }: { value: number | null; reviewDate: string | null }) {
  return <td className={`numeric ${valueTone(value)}`}>{pickReturnLabel(value, reviewDate)}</td>;
}

function RunDetailPanel({ detail, selectedRunId, session, loading, error }: {
  detail: LlmRunDetail | null;
  selectedRunId: number | null;
  session: LlmPilotSession | null;
  loading: boolean;
  error: string | null;
}) {
  const shown = runDetailForSelection(detail, selectedRunId);
  if (loading && !shown) {
    return (
      <section className="panel llm-detail-panel" aria-live="polite">
        <h2>Run details</h2>
        <p className="review-loading">Loading the stored LLM run…</p>
      </section>
    );
  }
  if (error) {
    return (
      <section className="panel llm-detail-panel" role="alert">
        <h2>Run details</h2>
        <p>{error}</p>
      </section>
    );
  }
  if (!shown) {
    return (
      <section className="panel llm-detail-panel">
        <h2>Run details</h2>
        <p>No published LLM run is selected.</p>
      </section>
    );
  }

  const notices = llmRunNotices(shown);
  return (
    <section className="panel llm-detail-panel" aria-labelledby="llm-detail-title">
      <div className="playback-heading">
        <div>
          <p className="eyebrow">Stored LLM run</p>
          <h2 id="llm-detail-title">Run #{shown.runId}</h2>
        </div>
        <div className="llm-detail-chips">
          <StatusChip tone={runStatusTone(shown.status)}>{runStatusLabel(shown.status)}</StatusChip>
          {session && <StatusChip tone={pairStatusTone(session.pairStatus)}>{pairStatusLabel(session.pairStatus)}</StatusChip>}
        </div>
      </div>
      <div className="llm-route" aria-label={`Signal date ${shown.signalDate}, target trade date ${shown.targetTradeDate}`}>
        <div><span>Signal date</span><strong>{displayDate(shown.signalDate)}</strong><small>Snapshot #{shown.signalSnapshotId}</small></div>
        <ArrowRight size={18} aria-hidden="true" />
        <div><span>Target trade date</span><strong>{displayDate(shown.targetTradeDate)}</strong><small>{shown.reviewDate ? `Reviewed ${displayDate(shown.reviewDate)}` : "Not reviewed yet"}</small></div>
      </div>
      {(notices.length > 0 || shown.errorMessage) && (
        <div className="evidence-notices" role="status">
          {notices.map((notice) => <p key={notice}>{notice}</p>)}
          {shown.errorMessage && <p>Stored error: {shown.errorMessage}</p>}
        </div>
      )}

      <h3>LLM re-rank basket</h3>
      {shown.llmPicks.length === 0 ? (
        <p className="llm-muted">No LLM basket was published for this run.</p>
      ) : (
        <div className="table-scroll">
          <table className="evidence-table llm-pick-table">
            <caption>{LLM_PICK_CAPTION}</caption>
            <thead>
              <tr><th scope="col">Rank</th><th scope="col">Ticker</th><th scope="col">Quant rank</th><th scope="col">Rationale (stored)</th><th scope="col">Return</th><th scope="col">Outcome</th></tr>
            </thead>
            <tbody>
              {shown.llmPicks.map((pick) => (
                <tr key={`${pick.rank}-${pick.ticker}`}>
                  <td className="numeric">{pick.rank}</td>
                  <td><strong>{pick.ticker}</strong></td>
                  <td className="numeric">{pick.candidateRank ?? "—"}</td>
                  <td className="llm-rationale">{pick.rationale}</td>
                  <ReturnCell value={pick.returnPct} reviewDate={shown.reviewDate} />
                  <td>{wonLabel(pick.won)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <h3>Quant control basket</h3>
      {shown.quantControl.length === 0 ? (
        <p className="llm-muted">No quant control basket is stored for this run.</p>
      ) : (
        <div className="table-scroll">
          <table className="evidence-table llm-quant-table">
            <thead>
              <tr><th scope="col">Rank</th><th scope="col">Ticker</th><th scope="col">Return</th><th scope="col">Outcome</th></tr>
            </thead>
            <tbody>
              {shown.quantControl.map((pick) => (
                <tr key={`${pick.selectionRank}-${pick.ticker}`}>
                  <td className="numeric">{pick.selectionRank}</td>
                  <td><strong>{pick.ticker}</strong></td>
                  <ReturnCell value={pick.returnPct} reviewDate={shown.reviewDate} />
                  <td>{wonLabel(pick.won)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <h3>Call metadata</h3>
      <dl className="compact-list llm-meta-list">
        <div><dt>Model</dt><dd>{shown.modelId}</dd></div>
        <div><dt>Prompt version</dt><dd>{shown.promptVersion}</dd></div>
        <div><dt>Prompt hash</dt><dd title={shown.promptHash}>{shown.promptHash.slice(0, 12)}…</dd></div>
        <div><dt>Stored call time (UTC)</dt><dd>{shown.createdAt.replace("T", " ").replace(/\+00:00$|Z$/, "")}</dd></div>
        <div><dt>Tokens</dt><dd>{formatTokens(shown.promptTokens, shown.completionTokens)}</dd></div>
        <div><dt>Latency</dt><dd>{formatLatency(shown.latencyMs)}</dd></div>
        <div><dt>Finish reason</dt><dd>{shown.finishReason ?? "—"}</dd></div>
        <div><dt>Attempts</dt><dd>{shown.attempts ?? "—"}</dd></div>
        <div><dt>Cost</dt><dd>{formatCost(shown.costUsd)}</dd></div>
        <div><dt>Reused from</dt><dd>{shown.reusedFromRunId == null ? "—" : `Run #${shown.reusedFromRunId}`}</dd></div>
        <div><dt>Shortlist</dt><dd>{shown.candidateTickers.length} quant candidates</dd></div>
      </dl>

      <details className="llm-reasoning">
        <summary>Stored model reasoning</summary>
        {shown.reasoningText
          ? <pre>{shown.reasoningText}</pre>
          : <p className="llm-muted">No reasoning text was stored for this run.</p>}
      </details>
    </section>
  );
}

export function LlmPilotView({
  payload,
  detail,
  selectedRunId,
  status,
  detailStatus,
  error,
  detailError,
  onSelectRun,
  onSelectPilot,
  onRetry,
}: {
  payload: LlmPilotPayload | null;
  detail: LlmRunDetail | null;
  selectedRunId: number | null;
  status: LoadStatus;
  detailStatus: LoadStatus;
  error: string | null;
  detailError: string | null;
  onSelectRun: (runId: number) => void;
  onSelectPilot: (pilotName: string) => void;
  onRetry: () => void;
}) {
  const displayState = llmPilotDisplayState(status, payload);
  const selectedPilot = payload?.pilots.find((pilot) => pilot.name === payload.selectedPilot) ?? null;
  const selectedSession = payload?.sessions.find((session) => session.runId === selectedRunId) ?? null;

  const selectRun = (runId: number) => {
    onSelectRun(runId);
    if (!window.matchMedia(LLM_DETAIL_FIRST_QUERY).matches) return;
    window.setTimeout(() => document.getElementById("llm-run-detail")?.scrollIntoView({
      behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
      block: "start",
    }), 0);
  };

  return (
    <div className="llm-pilot-view">
      <div className="view-intro">
        <p className="eyebrow">Forward-only shadow pilot</p>
        <h2>LLM Pilot</h2>
        <p>Compare the stored LLM re-rank of the quant shortlist with the quant control basket, session by session. This view only reads persisted evidence.</p>
      </div>
      <p className="evidence-notices llm-shadow-notice" role="note">
        <Robot size={18} aria-hidden="true" /> {LLM_SHADOW_NOTICE}
      </p>
      {displayState === "loading" && (
        <section className="panel evidence-loading" aria-live="polite">
          <SpinnerGap className="spin" size={24} /> Loading persisted LLM pilot evidence…
        </section>
      )}
      {displayState === "error" && (
        <section className="panel status-view llm-status" role="alert">
          <WarningCircle size={32} aria-hidden="true" />
          <h2>Persisted evidence could not be loaded</h2>
          <p>{error ?? "The local API did not return LLM pilot evidence."}</p>
          <button type="button" className="secondary-action" onClick={onRetry}>Retry</button>
        </section>
      )}
      {displayState === "empty" && (
        <section className="panel evidence-empty">
          <Robot size={28} aria-hidden="true" />
          <h3>No LLM shadow pilot has been recorded</h3>
          <p>Sessions appear here after a routine publishes an LLM shadow basket next to the quant picks.</p>
        </section>
      )}
      {displayState === "ready" && payload && selectedPilot && payload.evidence && (
        <>
          <PilotHeader
            pilots={payload.pilots}
            selected={selectedPilot}
            loading={status === "loading"}
            onSelectPilot={onSelectPilot}
          />
          <EvidenceKpis evidence={payload.evidence} />
          <div className="review-history-layout">
            <SessionList
              sessions={payload.sessions}
              totalSessions={payload.totalSessions}
              sessionLimit={payload.sessionLimit}
              selectedRunId={selectedRunId}
              onSelect={selectRun}
            />
            <div className="review-detail" id="llm-run-detail" aria-live="polite" aria-busy={detailStatus === "loading"}>
              <RunDetailPanel
                detail={detail}
                selectedRunId={selectedRunId}
                session={selectedSession}
                loading={detailStatus === "loading"}
                error={detailError}
              />
            </div>
          </div>
        </>
      )}
    </div>
  );
}
