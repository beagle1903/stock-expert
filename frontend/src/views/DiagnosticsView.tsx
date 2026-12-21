import { SpinnerGap } from "@phosphor-icons/react";
import { EvidencePanel, PickList } from "../components/PickPanels";
import {
  BreadthEvidencePanel,
  CandidateEvidencePanel,
  EvidenceWindowControl,
  FactorEvidencePanel,
  PilotPanel,
  PilotSessionTable,
  StrategyComparisonPanel,
  UniverseBenchmarkPanel,
} from "../components/StrategyLabPanels";
import { evidenceDisplayState, windowSessionLabel } from "../data/strategyEvidenceViewModel.mjs";
import type { Pick } from "../domain/dashboard";
import type { EvidenceWindow, StrategyEvidence } from "../domain/strategyEvidence";
import { displayDate } from "../format";

export function DiagnosticsView({
  picks,
  selectedPick,
  onSelect,
  evidence,
  evidenceStatus,
  evidenceError,
  evidenceWindow,
  onEvidenceWindowChange,
  onRetryEvidence,
}: {
  picks: Pick[];
  selectedPick: Pick | null;
  onSelect: (ticker: string) => void;
  evidence: StrategyEvidence | null;
  evidenceStatus: "idle" | "loading" | "loaded" | "error";
  evidenceError: string | null;
  evidenceWindow: EvidenceWindow;
  onEvidenceWindowChange: (window: EvidenceWindow) => void;
  onRetryEvidence: () => void;
}) {
  const displayState = evidenceDisplayState(evidence);
  return (
    <div className="diagnostics-view">
      <header className="strategy-lab-header">
        <div><h2>Strategy evidence lab</h2><p>Persisted reviews, universe benchmark, candidate outcomes, pilot sessions, and exact signal snapshots.</p></div>
        <EvidenceWindowControl value={evidenceWindow} onChange={onEvidenceWindowChange} />
      </header>
      {evidenceStatus === "loading" && !evidence && (
        <section className="panel evidence-loading" aria-live="polite"><SpinnerGap className="spin" size={24} /> Loading strategy evidence…</section>
      )}
      {evidenceStatus === "error" && (
        <section className="panel evidence-error" role="alert"><p>{evidenceError}</p><button type="button" className="secondary-action" onClick={onRetryEvidence}>Retry</button></section>
      )}
      {evidence && evidence.status === "empty" && evidenceStatus !== "error" && (
        <section className="panel evidence-empty"><h3>No persisted review evidence</h3><p>Run and review a persisted basket before using the Strategy Evidence Lab.</p></section>
      )}
      {evidence && evidence.status === "available" && evidenceStatus !== "error" && (
        <>
          <div className="evidence-window-meta" aria-live="polite">
            <span>{evidence.window.includedReviewCount} of {evidence.window.availableReviewCount} reviews</span>
            <span>{displayDate(evidence.window.startReviewDate ?? "—")} → {displayDate(evidence.window.endReviewDate ?? "—")}</span>
            {evidence.window.sessionSpan && (
              <span
                className={evidence.window.sessionSpan.missingSessionCount > 0 ? "evidence-missing-sessions needs-attention" : "evidence-missing-sessions"}
              >
                {windowSessionLabel(evidence)} · signal {displayDate(evidence.window.sessionSpan.startDate)} → review {displayDate(evidence.window.sessionSpan.endDate)}
              </span>
            )}
            {evidenceStatus === "loading" && <span><SpinnerGap className="spin" size={16} /> Updating</span>}
          </div>
          {displayState.notices.length > 0 && (
            <div className="evidence-notices" role="status">{displayState.notices.map((notice) => <p key={notice}>{notice}</p>)}</div>
          )}
          <div className="lab-summary-grid"><PilotPanel evidence={evidence} /><StrategyComparisonPanel evidence={evidence} /></div>
          <UniverseBenchmarkPanel evidence={evidence} />
          <CandidateEvidencePanel evidence={evidence} />
          <FactorEvidencePanel evidence={evidence} />
          <div className="lab-detail-grid"><BreadthEvidencePanel evidence={evidence} /><PilotSessionTable evidence={evidence} /></div>
        </>
      )}
      <div className="latest-pick-heading"><h3>Latest persisted pick evidence</h3><p>Normalized signals and bounded adjustments for the selected latest pick.</p></div>
      {selectedPick ? (
        <div className="latest-pick-grid"><PickList picks={picks} selectedTicker={selectedPick.ticker} onSelect={onSelect} /><EvidencePanel pick={selectedPick} /></div>
      ) : (
        <section className="panel evidence-empty"><h3>No latest persisted picks</h3><p>Strategy evidence remains available above; run the persisted routine to populate latest-pick diagnostics.</p></section>
      )}
    </div>
  );
}
