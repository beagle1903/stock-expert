import { CheckCircle } from "@phosphor-icons/react";
import { RoutineLauncher } from "../components/RoutineLauncher";
import { RunTimeline } from "../components/RunTimeline";
import { SessionCoveragePanel } from "../components/SessionCoveragePanel";
import type { DashboardData } from "../domain/dashboard";
import type { useSessionCoverage } from "../hooks/useSessionCoverage";

export function RunsView({ data, reload, coverage }: {
  data: DashboardData;
  reload: () => Promise<void>;
  coverage: ReturnType<typeof useSessionCoverage>;
}) {
  return (
    <div className="runs-view">
      <RoutineLauncher onComplete={reload} />
      <SessionCoveragePanel
        coverage={coverage.coverage}
        status={coverage.status}
        error={coverage.error}
        onRetry={() => void coverage.reload()}
      />
      <section className="panel run-summary-panel">
        <p className="eyebrow">Displayed persisted evidence</p>
        <h2>Snapshot #{data.snapshot.id}</h2>
        <dl className="compact-list">
          <div><dt>Imported</dt><dd>{data.snapshot.importedAt}</dd></div>
          <div><dt>Source</dt><dd>{data.snapshot.source}</dd></div>
          <div><dt>Status</dt><dd><CheckCircle size={17} aria-hidden="true" /> {data.snapshot.status}</dd></div>
          <div><dt>Price basis</dt><dd>previous close → latest</dd></div>
        </dl>
      </section>
      <RunTimeline data={data} />
    </div>
  );
}
