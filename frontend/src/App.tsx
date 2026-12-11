import { useEffect, useMemo, useState } from "react";
import { dashboardBootKind } from "./data/dashboardViewModel.mjs";
import { dashboardRepository } from "./data/dashboardRepository";
import { llmPilotRepository } from "./data/llmPilotRepository";
import { sessionCoverageRepository } from "./data/sessionCoverageRepository";
import { snapshotHistoryRepository } from "./data/snapshotHistoryRepository";
import { strategyEvidenceRepository } from "./data/strategyEvidenceRepository";
import { appContentMode } from "./data/strategyEvidenceViewModel.mjs";
import {
  consoleSearch,
  linkedSelectionFromSearch,
  viewFromSearch,
} from "./data/urlStateViewModel.mjs";
import { LlmPilotView } from "./components/LlmPilotView";
import { SessionHeader } from "./components/SessionHeader";
import { Sidebar } from "./components/Sidebar";
import { StatusView } from "./components/StatusView";
import type { ViewKey } from "./domain/dashboard";
import { useDashboard } from "./hooks/useDashboard";
import { useLlmPilot } from "./hooks/useLlmPilot";
import { useReviewSelection } from "./hooks/useReviewSelection";
import { useSessionCoverage } from "./hooks/useSessionCoverage";
import { useSnapshotHistory } from "./hooks/useSnapshotHistory";
import { useStrategyEvidence } from "./hooks/useStrategyEvidence";
import { navigation } from "./navigation";
import { DiagnosticsView } from "./views/DiagnosticsView";
import { OverviewView } from "./views/OverviewView";
import { PicksView } from "./views/PicksView";
import { ReviewsView } from "./views/ReviewsView";
import { RunsView } from "./views/RunsView";
import { SnapshotsView } from "./views/SnapshotsView";

const viewKeys: ViewKey[] = navigation.map(({ key }) => key);

export function App() {
  const [linked] = useState(() => linkedSelectionFromSearch(window.location.search));
  const { data, status, error, reload } = useDashboard(dashboardRepository);
  const [activeView, setActiveView] = useState<ViewKey>(() => viewFromSearch(window.location.search, viewKeys));
  const strategyEvidence = useStrategyEvidence(
    strategyEvidenceRepository,
    activeView === "diagnostics",
  );
  const snapshotHistory = useSnapshotHistory(
    snapshotHistoryRepository,
    activeView === "snapshots",
    linked.snapshotId,
  );
  const llmPilot = useLlmPilot(llmPilotRepository, activeView === "llm");
  const sessionCoverage = useSessionCoverage(sessionCoverageRepository, activeView === "runs");
  const reviews = useReviewSelection(dashboardRepository, data, activeView, linked.reviewId);
  const [selectedTicker, setSelectedTicker] = useState("");

  // The URL mirrors the active view and its selection, so a reload or a shared
  // link reopens the same review or snapshot. A linked id is kept until its
  // list has loaded and resolved it.
  const urlReviewId = reviews.selectedReviewId ?? (data ? null : linked.reviewId);
  const urlSnapshotId = snapshotHistory.selectedId
    ?? (snapshotHistory.status === "loaded" ? null : linked.snapshotId);
  useEffect(() => {
    const url = new URL(window.location.href);
    const search = consoleSearch(url.search, { view: activeView, reviewId: urlReviewId, snapshotId: urlSnapshotId });
    if (search !== url.search) {
      window.history.replaceState({}, "", `${url.pathname}${search}${url.hash}`);
    }
  }, [activeView, urlReviewId, urlSnapshotId]);

  const selectedPick = useMemo(
    () => data?.picks.find((pick) => pick.ticker === selectedTicker) ?? data?.picks[0],
    [data, selectedTicker],
  );

  const selectPick = (ticker: string) => {
    setSelectedTicker(ticker);
    if (window.matchMedia("(max-width: 760px)").matches) {
      window.setTimeout(() => document.getElementById("evidence-panel")?.scrollIntoView({ behavior: "smooth" }), 0);
    }
  };

  const navigate = (view: ViewKey) => {
    setActiveView(view);
    if (view === "reviews") reviews.ensurePlayback();
  };

  const contentMode = appContentMode(activeView, data !== null);
  const renderView = () => {
    if (contentMode === "snapshot_history") {
      return (
        <SnapshotsView
          snapshots={snapshotHistory.history}
          selectedDetail={snapshotHistory.detail}
          selectedId={snapshotHistory.selectedId}
          historyStatus={snapshotHistory.status}
          detailStatus={snapshotHistory.detailStatus}
          historyError={snapshotHistory.error}
          detailError={snapshotHistory.detailError}
          missingLinkedId={snapshotHistory.missingLinkedId}
          onSelect={snapshotHistory.selectSnapshot}
          onRetry={() => void snapshotHistory.reload()}
        />
      );
    }
    if (contentMode === "llm_pilot") {
      return (
        <LlmPilotView
          payload={llmPilot.payload}
          detail={llmPilot.detail}
          selectedRunId={llmPilot.selectedRunId}
          status={llmPilot.status}
          detailStatus={llmPilot.detailStatus}
          error={llmPilot.error}
          detailError={llmPilot.detailError}
          onSelectRun={llmPilot.selectRun}
          onSelectPilot={llmPilot.selectPilot}
          onRetry={() => void llmPilot.reload()}
        />
      );
    }
    if (contentMode === "strategy_lab") {
      return (
        <DiagnosticsView
          picks={data?.picks ?? []}
          selectedPick={selectedPick ?? null}
          onSelect={selectPick}
          evidence={strategyEvidence.evidence}
          evidenceStatus={strategyEvidence.status}
          evidenceError={strategyEvidence.error}
          evidenceWindow={strategyEvidence.window}
          onEvidenceWindowChange={strategyEvidence.setWindow}
          onRetryEvidence={() => void strategyEvidence.reload()}
        />
      );
    }
    if (contentMode === "dashboard_unavailable" || !data) {
      const bootKind = dashboardBootKind(status, Boolean(data));
      return (
        <StatusView
          kind={bootKind === "error" ? "error" : "loading"}
          message={error}
          onRetry={() => void reload()}
        />
      );
    }
    if (activeView === "overview") return <OverviewView data={data} onNavigate={navigate} />;
    if (activeView === "reviews") {
      return (
        <ReviewsView
          reviews={data.reviewHistory}
          selectedReview={reviews.selectedReview}
          selectedPlayback={reviews.selectedPlayback}
          selectedReviewId={reviews.selectedReviewId}
          loading={reviews.loading}
          error={reviews.error}
          missingLinkedId={reviews.missingLinkedId}
          onSelect={(reviewId) => void reviews.selectReview(reviewId)}
        />
      );
    }
    if (activeView === "runs") return <RunsView data={data} coverage={sessionCoverage} reload={async () => {
      reviews.forgetLink();
      await Promise.all([reload(), strategyEvidence.reload(), sessionCoverage.reload()]);
    }} />;
    return (
      <PicksView
        data={data}
        selectedPick={selectedPick ?? null}
        onSelect={selectPick}
        onOpenDiagnostics={() => navigate("diagnostics")}
        onRetry={() => void reload()}
      />
    );
  };

  return (
    <div className={`app-shell${contentMode === "dashboard_unavailable" ? " boot-shell" : ""}`}>
      <Sidebar activeView={activeView} onNavigate={navigate} />
      <main className="workspace">
        {data && <SessionHeader data={data} />}
        {renderView()}
      </main>
    </div>
  );
}
