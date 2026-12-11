import { EvidencePanel, ExposurePanel, PickList } from "../components/PickPanels";
import { ReviewPanel } from "../components/ReviewPanel";
import { RunTimeline } from "../components/RunTimeline";
import { StatusView } from "../components/StatusView";
import { latestBasketSignalWindowNotice } from "../data/signalWindowViewModel.mjs";
import type { DashboardData, Pick } from "../domain/dashboard";

export function PicksView({ data, selectedPick, onSelect, onOpenDiagnostics, onRetry }: {
  data: DashboardData;
  selectedPick: Pick | null;
  onSelect: (ticker: string) => void;
  onOpenDiagnostics: () => void;
  onRetry: () => void;
}) {
  if (!selectedPick) return <StatusView kind="empty" onRetry={onRetry} />;

  return (
    <div className="dashboard-view">
      <div className="evidence-grid">
        <PickList
          picks={data.picks}
          selectedTicker={selectedPick.ticker}
          onSelect={onSelect}
          windowNotice={latestBasketSignalWindowNotice(data.signalWindow)}
        />
        <EvidencePanel pick={selectedPick} onOpenDiagnostics={onOpenDiagnostics} />
        <div className="right-stack"><ExposurePanel data={data} /><ReviewPanel review={data.review} /></div>
      </div>
      <RunTimeline data={data} />
    </div>
  );
}
