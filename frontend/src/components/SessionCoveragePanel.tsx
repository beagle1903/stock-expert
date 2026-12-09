import { CalendarX, CheckCircle, SpinnerGap, WarningCircle } from "@phosphor-icons/react";
import {
  coverageBasketRows,
  coverageIsComplete,
  coverageMissingSessions,
  coverageSummaryItems,
  coverageWindowLabel,
} from "../data/sessionCoverageViewModel.mjs";
import type { SessionCoverage } from "../domain/sessionCoverage";

type LoadStatus = "idle" | "loading" | "loaded" | "error";

export function SessionCoveragePanel({
  coverage,
  status,
  error,
  onRetry,
}: {
  coverage: SessionCoverage | null;
  status: LoadStatus;
  error: string | null;
  onRetry: () => void;
}) {
  const baskets = coverageBasketRows(coverage);
  const missing = coverageMissingSessions(coverage);
  return (
    <section className="panel session-coverage-panel" aria-labelledby="session-coverage-title">
      <div className="session-coverage-heading">
        <div>
          <p className="eyebrow">Persisted snapshots and reviews</p>
          <h2 id="session-coverage-title"><CalendarX size={20} aria-hidden="true" /> Session coverage</h2>
          <p className="session-coverage-intro">
            Read-only. Lists BIST sessions before the report date with no operational snapshot and baskets no review points at. It never imports, ranks, or backfills.
          </p>
        </div>
        {coverage && <p className="session-coverage-window">{coverageWindowLabel(coverage)}</p>}
      </div>

      {status === "loading" && !coverage && (
        <p className="evidence-loading-inline" aria-live="polite"><SpinnerGap className="spin" size={18} aria-hidden="true" /> Loading session coverage…</p>
      )}
      {status === "error" && (
        <div className="session-coverage-error" role="alert">
          <p><WarningCircle size={18} aria-hidden="true" /> {error ?? "Session coverage could not be loaded."}</p>
          <button type="button" className="secondary-action" onClick={onRetry}>Retry</button>
        </div>
      )}

      {coverage && status !== "error" && (
        <>
          <dl className="session-coverage-summary">
            {coverageSummaryItems(coverage).map((item) => (
              <div key={item.key} className={item.attention ? "needs-attention" : undefined}>
                <dt>{item.label}</dt>
                <dd>{item.value}</dd>
              </div>
            ))}
          </dl>

          {coverageIsComplete(coverage) && (
            <p className="session-coverage-complete"><CheckCircle size={18} aria-hidden="true" /> Every trading session in this window has an operational snapshot, and every past basket has a review.</p>
          )}

          <div className="session-coverage-grid">
            <div>
              <h3>Missing sessions</h3>
              {missing.length === 0 ? (
                <p className="evidence-empty-inline">No trading session is missing an operational snapshot.</p>
              ) : (
                <ul className="session-coverage-dates" tabIndex={0} aria-label={`${missing.length} missing trading sessions`}>
                  {missing.map((day) => <li key={day}>{day}</li>)}
                </ul>
              )}
            </div>
            <div>
              <h3>Non-session snapshots</h3>
              {coverage.nonSessionSnapshots.length === 0 ? (
                <p className="evidence-empty-inline">No operational snapshot is stored under a weekend or holiday.</p>
              ) : (
                <ul className="session-coverage-dates" tabIndex={0} aria-label={`${coverage.nonSessionSnapshots.length} non-session snapshots`}>
                  {coverage.nonSessionSnapshots.map((item) => (
                    <li key={item.snapshotId}>Snapshot #{item.snapshotId} · {item.snapshotDate}</li>
                  ))}
                </ul>
              )}
            </div>
          </div>

          <h3>Baskets without a review</h3>
          {baskets.length === 0 ? (
            <p className="evidence-empty-inline">Every pick-owning operational snapshot has a review.</p>
          ) : (
            <div className="table-scroll session-coverage-table-scroll" tabIndex={0} aria-label="Baskets without a review">
              <table className="evidence-table session-coverage-table">
                <thead><tr><th>Snapshot</th><th>Signal date</th><th>Target trade date</th><th>Reason</th></tr></thead>
                <tbody>
                  {baskets.map((basket) => (
                    <tr key={basket.snapshotId}>
                      <td>#{basket.snapshotId}</td>
                      <td>{basket.signalDate}</td>
                      <td>{basket.targetTradeDate}</td>
                      <td className="coverage-reason-cell">
                        <span className={`coverage-reason coverage-reason-${basket.reason}`}>{basket.reasonLabel}</span>
                        <small>{basket.reasonDetail}</small>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {coverage.calendarWarnings.length > 0 && (
            <ul className="session-coverage-warnings">
              {coverage.calendarWarnings.map((warning) => <li key={warning}><WarningCircle size={16} aria-hidden="true" /> {warning}</li>)}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
