import { SpinnerGap } from "@phosphor-icons/react";
import { SnapshotDetailPanel, SnapshotHistoryList, SnapshotNavigator } from "../components/SnapshotPanels";
import { missingLinkedSnapshotNotice } from "../data/urlStateViewModel.mjs";
import type { SnapshotDetail, SnapshotHistoryItem } from "../domain/snapshotHistory";

export function SnapshotsView({
  snapshots,
  selectedDetail,
  selectedId,
  historyStatus,
  detailStatus,
  historyError,
  detailError,
  missingLinkedId = null,
  onSelect,
  onRetry,
}: {
  snapshots: SnapshotHistoryItem[];
  selectedDetail: SnapshotDetail | null;
  selectedId: number | null;
  historyStatus: "idle" | "loading" | "loaded" | "error";
  detailStatus: "idle" | "loading" | "loaded" | "error";
  historyError: string | null;
  detailError: string | null;
  missingLinkedId?: number | null;
  onSelect: (snapshotId: number) => void;
  onRetry: () => void;
}) {
  const revealDetail = () => {
    if (!window.matchMedia("(max-width: 820px)").matches) return;
    window.setTimeout(() => document.getElementById("snapshot-detail")?.scrollIntoView({
      behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
      block: "start",
    }), 0);
  };

  const selectSnapshot = (snapshotId: number) => {
    onSelect(snapshotId);
    revealDetail();
  };

  return (
    <div className="snapshots-view">
      <div className="view-intro">
        <p className="eyebrow">Published snapshot lineage</p>
        <h2>Snapshots</h2>
        <p>Inspect persisted import health, mapping failures, and comparison with the prior published snapshot. This view does not change strategy or launch routines.</p>
      </div>
      {missingLinkedId !== null && (
        <div className="evidence-notices" role="status"><p>{missingLinkedSnapshotNotice(missingLinkedId)}</p></div>
      )}
      {historyStatus === "loading" && snapshots.length === 0 && (
        <section className="panel evidence-loading" aria-live="polite">
          <SpinnerGap className="spin" size={24} /> Loading published snapshots…
        </section>
      )}
      {historyStatus === "error" && (
        <section className="panel evidence-error" role="alert">
          <p>{historyError}</p>
          <button type="button" className="secondary-action" onClick={onRetry}>Retry</button>
        </section>
      )}
      {historyStatus !== "error" && (
        <>
          <SnapshotNavigator
            snapshots={snapshots}
            selectedId={selectedId}
            loading={historyStatus === "loading" || detailStatus === "loading"}
            onSelect={selectSnapshot}
          />
          <div className="review-history-layout">
            <SnapshotHistoryList snapshots={snapshots} selectedId={selectedId} onSelect={selectSnapshot} />
            <div className="review-detail" id="snapshot-detail" aria-live="polite" aria-busy={detailStatus === "loading"}>
              <SnapshotDetailPanel
                detail={selectedDetail}
                selectedId={selectedId}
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
