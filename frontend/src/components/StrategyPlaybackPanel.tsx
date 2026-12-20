import { ArrowRight, SpinnerGap } from "@phosphor-icons/react";
import { openCloseArmText, openCloseSummaryDisplay, pickOpenCloseDisplay } from "../data/openCloseViewModel.mjs";
import { playbackNotices } from "../data/strategyPlaybackViewModel.mjs";
import type { OpenCloseSummary } from "../domain/openClose";
import type { StrategyPlayback } from "../domain/strategyPlayback";
import { displayDate, fixed, label, percent, ratioPercent, valueTone } from "../format";

export function StrategyPlaybackPanel({ playback, loading }: {
  playback: StrategyPlayback | null;
  loading: boolean;
}) {
  if (loading) {
    return (
      <section className="panel playback-panel playback-loading" aria-live="polite">
        <SpinnerGap className="spin" size={22} aria-hidden="true" /> Loading point-in-time playback…
      </section>
    );
  }
  if (!playback) return null;

  const notices = playbackNotices(playback);
  return (
    <section className="panel playback-panel" aria-labelledby="playback-title">
      <div className="playback-heading">
        <div><p className="eyebrow">Point-in-time evidence</p><h2 id="playback-title">Historical strategy playback</h2></div>
        <span className={`evidence-status evidence-status-${playback.signal.status}`}>{playback.signal.status}</span>
      </div>
      <div className="playback-route" aria-label="Playback dates">
        <div><span>Signal snapshot</span><strong>{displayDate(playback.signal.signalDate)}</strong><small>{playback.signal.snapshotId ? `#${playback.signal.snapshotId}` : "Not captured"}</small></div>
        <ArrowRight size={20} aria-hidden="true" />
        <div><span>Review outcome</span><strong>{displayDate(playback.signal.targetTradeDate)}</strong><small>Review #{playback.review.id}</small></div>
      </div>
      <dl className="playback-context">
        <div><dt>Strategy</dt><dd>{label(playback.strategy.selectedStrategy)}</dd></div>
        <div><dt>Version</dt><dd>{playback.strategy.version}</dd></div>
        <div><dt>Universe</dt><dd>{playback.signal.status === "available" ? playback.signal.universeCount : "—"}</dd></div>
        <div><dt>Advancers</dt><dd>{playback.signal.advancerRatio === null ? "—" : ratioPercent(playback.signal.advancerRatio)}</dd></div>
        <div>
          <dt>Signal weights</dt>
          <dd>
            {playback.strategy.momentumWeight === null || playback.strategy.volumeWeight === null
              ? "—"
              : `${fixed(playback.strategy.momentumWeight)} / ${fixed(playback.strategy.volumeWeight)}`}
            {playback.strategy.weightDate && <small> effective {displayDate(playback.strategy.weightDate)}</small>}
          </dd>
        </div>
        <div><dt>Source</dt><dd>{playback.signal.source ?? "Unavailable"}</dd></div>
      </dl>
      {notices.length > 0 && (
        <div className="playback-notices" role="status">{notices.map((notice) => <p key={notice}>{notice}</p>)}</div>
      )}
      <div className="playback-section-heading">
        <h3>Preserved operational basket</h3>
        <span className={`evidence-status evidence-status-${playback.basket.attributionStatus}`}>{playback.basket.attributionStatus} attribution</span>
      </div>
      {playback.basket.picks.length === 0 ? (
        <p className="evidence-empty-inline">No reviewed basket rows were stored.</p>
      ) : (
        <div className="table-scroll">
          <table className="evidence-table playback-table">
            <thead><tr><th>Pick</th><th>Candidate</th><th>Bucket</th><th>Score</th><th>Outcome</th><th><abbr title="Open to close (Yahoo)" aria-label="Open to close (Yahoo)">Yahoo O→C</abbr></th><th>Gap</th></tr></thead>
            <tbody>
              {playback.basket.picks.map((pick) => {
                const secondary = pickOpenCloseDisplay(pick.openToClose);
                return (
                <tr key={pick.ticker}>
                  <td><strong>{pick.ticker}</strong>{pick.signals && <small>mom {fixed(pick.signals.momentum)} · vol {fixed(pick.signals.volume)} · penalty {fixed(pick.signals.setupPenalty)}</small>}</td>
                  <td>{pick.candidateRank === null ? "—" : `#${pick.candidateRank}`}</td>
                  <td>{pick.selectionBucket ? label(pick.selectionBucket) : "—"}</td>
                  <td>{fixed(pick.score)}</td>
                  <td className={valueTone(pick.outcome.returnPct)}>{percent(pick.outcome.returnPct)} <small>{pick.outcome.won ? "win" : "loss"}</small></td>
                  <td className={secondary.tone}>{secondary.text}</td>
                  <td className="neutral">{secondary.gapText}</td>
                </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <div className="playback-section-heading pilot-heading">
        <h3>Stored pilot comparison</h3>
        <span className={`evidence-status evidence-status-${playback.pilotComparison.status}`}>{playback.pilotComparison.status}</span>
      </div>
      {playback.pilotComparison.arms.length > 0 ? (
        <div className="playback-arm-grid">
          {playback.pilotComparison.arms.map((arm) => (
            <div key={arm.strategy}><span>{label(arm.strategy)}</span><strong className={valueTone(arm.averageReturn)}>{percent(arm.averageReturn)}</strong><small>{arm.wins}/{arm.evaluatedCount} wins · {arm.isComplete ? "complete" : "incomplete"}</small><OpenCloseArmNote summary={arm.openToClose} /></div>
          ))}
        </div>
      ) : <p className="evidence-empty-inline">This signal snapshot has no stored paired pilot session.</p>}
    </section>
  );
}

function OpenCloseArmNote({ summary }: { summary: OpenCloseSummary | undefined }) {
  const secondary = openCloseSummaryDisplay(summary);
  return (
    <small className={`open-close-inline ${secondary.tone}`} title={secondary.detail}>
      {openCloseArmText(summary)}
    </small>
  );
}
