import type { SignalWindowNotice } from "../data/signalWindowViewModel.mjs";
import type { DashboardData, Pick } from "../domain/dashboard";
import { fixed, signedFixed } from "../format";

export function PickList({ picks, selectedTicker, onSelect, windowNotice = null }: {
  picks: Pick[];
  selectedTicker: string;
  onSelect: (ticker: string) => void;
  windowNotice?: SignalWindowNotice | null;
}) {
  return (
    <section className="panel pick-panel" aria-labelledby="pick-list-title">
      <h2 id="pick-list-title">Today <span>• {picks.length} persisted ideas</span></h2>
      {windowNotice && (
        <div className={`evidence-notices signal-window-notice signal-window-notice-${windowNotice.tone}`} role="status">
          <span className={`evidence-status evidence-status-${windowNotice.tone}`}>{windowNotice.label}</span>
          <p>{windowNotice.text}</p>
        </div>
      )}
      <div className="pick-head" aria-hidden="true">
        <span>Rank</span><span>Ticker</span><span>Score</span><span>Risk</span>
      </div>
      <div className="pick-list" role="listbox" aria-label="Persisted pick list">
        {picks.map((pick) => (
          <button
            type="button"
            className={`pick-row ${selectedTicker === pick.ticker ? "is-selected" : ""}`}
            key={pick.ticker}
            onClick={() => onSelect(pick.ticker)}
            role="option"
            aria-selected={selectedTicker === pick.ticker}
          >
            <span className="rank">{pick.rank}</span>
            <strong>{pick.ticker}</strong>
            <span className="numeric">{fixed(pick.score)}</span>
            <span className={`risk risk-${pick.risk}`}>{pick.risk}</span>
          </button>
        ))}
      </div>
    </section>
  );
}

export function EvidencePanel({ pick, onOpenDiagnostics }: { pick: Pick; onOpenDiagnostics?: () => void }) {
  const fields = [
    ["Momentum", fixed(pick.signals.momentum)],
    ["Volume", fixed(pick.signals.volume)],
    ["Technical", signedFixed(pick.signals.technical)],
    ["Fundamental", signedFixed(pick.signals.fundamental)],
    ["Quality", signedFixed(pick.signals.quality)],
    ["Setup penalty", fixed(pick.signals.setupPenalty)],
    ["MA trend", fixed(pick.signals.maTrend)],
    ["Liquidity", fixed(pick.signals.liquidity)],
  ];

  return (
    <section className="panel evidence-panel" id="evidence-panel" aria-labelledby="evidence-title">
      <h2 id="evidence-title">{pick.ticker} evidence</h2>
      <div className="tag-row">
        <span className="tag tag-blue">{pick.selectionBucket}</span>
        <span className="tag tag-purple">{pick.horizon}</span>
      </div>
      <h3>Signal and adjustment values</h3>
      <dl className="metric-table">
        <div className="metric-head"><dt>Field</dt><dd>Value</dd></div>
        {fields.map(([label, value]) => (
          <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
        ))}
        <div className="metric-summary"><dt>Total boost</dt><dd>{signedFixed(pick.signals.totalBoost)}</dd></div>
        <div className="metric-final"><dt>Net adjustment</dt><dd>{signedFixed(pick.signals.netAdjustment)}</dd></div>
      </dl>
      {onOpenDiagnostics && (
        <button className="primary-action" type="button" onClick={onOpenDiagnostics}>
          Open full diagnostics
        </button>
      )}
    </section>
  );
}

export function ExposurePanel({ data }: { data: DashboardData }) {
  return (
    <section className="panel exposure-panel" aria-labelledby="exposure-title">
      <h2 id="exposure-title">Exposure policy</h2>
      <dl className="compact-list">
        <div><dt>Universe</dt><dd>{data.exposure.universeCount}</dd></div>
        <div><dt>Advancer ratio</dt><dd>{data.exposure.advancerRatio === null ? "—" : `${(data.exposure.advancerRatio * 100).toFixed(2)}%`}</dd></div>
        <div><dt>Pick count cap</dt><dd>{data.exposure.pickCountCap}</dd></div>
        <div><dt>Policy</dt><dd>{data.exposure.policy}</dd></div>
      </dl>
    </section>
  );
}
