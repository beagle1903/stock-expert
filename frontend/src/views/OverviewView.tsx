import { ExposurePanel } from "../components/PickPanels";
import { ReviewPanel } from "../components/ReviewPanel";
import { RunTimeline } from "../components/RunTimeline";
import type { DashboardData, ViewKey } from "../domain/dashboard";
import { displayDate } from "../format";

export function OverviewView({ data, onNavigate }: { data: DashboardData; onNavigate: (view: ViewKey) => void }) {
  return (
    <div className="overview-view">
      <section className="panel overview-hero">
        <p className="eyebrow">Target trade · {data.tradeDate}</p>
        <h2>{data.picks.length} persisted intraday ideas</h2>
        <p>Score-ranked from the {displayDate(data.signalDate)} snapshot. Exposure policy: {data.exposure.policy}.</p>
        <button type="button" className="primary-action" onClick={() => onNavigate("picks")}>Inspect today's picks</button>
      </section>
      <ExposurePanel data={data} />
      <ReviewPanel review={data.review} />
      <RunTimeline data={data} />
    </div>
  );
}
