import { ArrowRight } from "@phosphor-icons/react";
import type { DashboardData } from "../domain/dashboard";
import { displayDate } from "../format";

export function SessionHeader({ data }: { data: DashboardData }) {
  return (
    <header className="session-header">
      <h1>Evidence Console</h1>
      <div className="date-route" aria-label={`Signal ${data.signalDate}, target trade ${data.tradeDate}`}>
        <div className="date-step">
          <span className="step-number">1</span>
          <span><b>Signal</b> {displayDate(data.signalDate)}</span>
        </div>
        <ArrowRight size={18} aria-hidden="true" />
        <div className="date-step">
          <span className="step-number">2</span>
          <span><b>Trade</b> {displayDate(data.tradeDate)}</span>
        </div>
      </div>
      <div className="snapshot-summary">
        <strong>Persisted snapshot #{data.snapshot.id}</strong>
        <span>Imported {data.snapshot.importedAt} from {data.snapshot.source}</span>
      </div>
      <p className="disclaimer">Persisted evidence · Ideas, not execution</p>
    </header>
  );
}
