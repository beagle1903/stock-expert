import { beatingUniverseLabel, evidenceWindowOptions, factorCoverageLabel, factorIcStrength, findStrategySummary, guardrailDisplay } from "../data/strategyEvidenceViewModel.mjs";
import { OpenCloseArmLine } from "./OpenCloseArmLine";
import type { EvidenceWindow, PilotSessionArm, StrategyEvidence } from "../domain/strategyEvidence";
import { displayDate, fixed, label, percent, ratioPercent, signedFixed, valueTone } from "../format";

export function EvidenceWindowControl({ value, onChange }: {
  value: EvidenceWindow;
  onChange: (value: EvidenceWindow) => void;
}) {
  return (
    <fieldset className="evidence-window-control">
      <legend>Review window</legend>
      <div>
        {evidenceWindowOptions.map((option) => (
          <button
            type="button"
            key={option}
            className={value === option ? "is-selected" : ""}
            aria-pressed={value === option}
            onClick={() => onChange(option)}
          >
            {option === "all" ? "All" : `Last ${option}`}
          </button>
        ))}
      </div>
    </fieldset>
  );
}

export function PilotPanel({ evidence }: { evidence: StrategyEvidence }) {
  const pilot = evidence.pilot;
  return (
    <section className="panel lab-pilot-panel" aria-labelledby="pilot-status-title">
      <div className="lab-panel-heading">
        <h3 id="pilot-status-title">Pilot status</h3>
        <span className={`evidence-status evidence-status-${pilot.status}`}>{label(pilot.status)}</span>
      </div>
      <dl className="lab-kpi-grid">
        <div><dt>Complete sessions</dt><dd>{pilot.completedSessions}/{pilot.thresholds.sessionTarget}</dd></div>
        <div><dt>Bucketed wins</dt><dd>{pilot.bucketedSessionWins}/{pilot.thresholds.minimumBucketedSessionWins}</dd></div>
        <div><dt>Compounded edge</dt><dd className={valueTone(pilot.compoundedEdge)}>{percent(pilot.compoundedEdge)}</dd></div>
        <div><dt>Active strategy</dt><dd>{label(pilot.selectedStrategy)}</dd></div>
      </dl>
      <dl className="compact-list lab-thresholds">
        <div><dt>Promotion edge</dt><dd>{percent(pilot.thresholds.promotionEdge)}</dd></div>
        <div><dt>Rollback edge</dt><dd>{percent(pilot.thresholds.rollbackEdge)}</dd></div>
        <div><dt>Decision</dt><dd>{label(pilot.decisionReason)}</dd></div>
      </dl>
    </section>
  );
}

export function StrategyComparisonPanel({ evidence }: { evidence: StrategyEvidence }) {
  const score = findStrategySummary(evidence, "score_ranked");
  const bucketed = findStrategySummary(evidence, "bucketed");
  return (
    <section className="panel lab-comparison-panel" aria-labelledby="strategy-comparison-title">
      <div className="lab-panel-heading">
        <h3 id="strategy-comparison-title">Paired strategy comparison</h3>
        <span className={`evidence-status evidence-status-${evidence.comparison.status}`}>{evidence.comparison.status}</span>
      </div>
      <div className="strategy-compare-grid">
        {[score, bucketed].map((strategy) => strategy && (
          <article key={strategy.strategy}>
            <h4>{label(strategy.strategy)}</h4>
            <strong className={valueTone(strategy.compoundedReturn)}>{percent(strategy.compoundedReturn)}</strong>
            <span>Compounded return</span>
            <dl>
              <div><dt>Average session</dt><dd>{percent(strategy.averageSessionReturn)}</dd></div>
              <div><dt>Pick win rate</dt><dd>{ratioPercent(strategy.pickWinRate)}</dd></div>
              <div><dt>Evaluated picks</dt><dd>{strategy.evaluatedCount}</dd></div>
            </dl>
          </article>
        ))}
      </div>
      <p className="evidence-coverage">
        {evidence.comparison.completePairedSessions} complete paired sessions · {evidence.comparison.bucketedSessionWins} bucketed session wins
        {evidence.comparison.incompletePairedSessions > 0 && ` · ${evidence.comparison.incompletePairedSessions} incomplete`}
        {evidence.comparison.unpairedSessions > 0 && ` · ${evidence.comparison.unpairedSessions} unpaired`}
      </p>
    </section>
  );
}

export function CandidateEvidencePanel({ evidence }: { evidence: StrategyEvidence }) {
  const candidates = evidence.candidateEvidence;
  return (
    <section className="panel candidate-evidence-panel" aria-labelledby="candidate-evidence-title">
      <div className="lab-panel-heading">
        <h3 id="candidate-evidence-title">Candidate evidence</h3>
        <span className={`evidence-status evidence-status-${candidates.status}`}>{candidates.status}</span>
      </div>
      <p className="evidence-coverage">{candidates.candidateCount} candidates across {candidates.sessionCount} captured sessions</p>
      <div className="candidate-evidence-grid">
        <div>
          <h4>Cutoff analysis</h4>
          <div className="table-scroll">
            <table className="evidence-table">
              <thead><tr><th>Cutoff</th><th>Count</th><th>Avg return</th><th>Win rate</th></tr></thead>
              <tbody>
                {candidates.cutoffAnalysis.cutoffs.map((row) => (
                  <tr key={row.cutoff} className={candidates.cutoffAnalysis.bestCutoff === row.cutoff ? "is-best" : ""}>
                    <td>{label(row.cutoff)}{candidates.cutoffAnalysis.bestCutoff === row.cutoff && <span className="best-mark">Best</span>}</td>
                    <td>{row.count}</td><td className={valueTone(row.averageReturn)}>{percent(row.averageReturn)}</td><td>{ratioPercent(row.winRate)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
        <div>
          <h4>Rank bands</h4>
          <div className="rank-band-list">
            {candidates.rankBands.map((row) => (
              <div key={row.band}>
                <strong>{row.band}</strong>
                <span>{row.count} candidates</span>
                <b className={valueTone(row.averageReturn)}>{percent(row.averageReturn)}</b>
                <span>{ratioPercent(row.winRate)} wins</span>
              </div>
            ))}
          </div>
          <h4>Setup penalty</h4>
          <div className="setup-compare-list">
            {([
              ["Penalized", candidates.setupPenalty.penalized],
              ["No penalty", candidates.setupPenalty.unpenalized],
            ] as const).map(([name, row]) => (
              <div key={name}>
                <strong>{name}</strong><span>{row.count} candidates</span>
                <b className={valueTone(row.averageReturn)}>{percent(row.averageReturn)}</b>
                <span>{ratioPercent(row.winRate)} wins</span>
              </div>
            ))}
          </div>
          <p className="evidence-coverage">Average stored penalty {fixed(candidates.setupPenalty.averagePenalty)}</p>
        </div>
      </div>
    </section>
  );
}

function optionalPercent(value: number | null) {
  return value === null ? "—" : percent(value);
}

function optionalRatio(value: number | null) {
  return value === null ? "—" : ratioPercent(value);
}

// Issue #43: read-only descriptive factor evidence; nothing here ranks or selects.
export function FactorEvidencePanel({ evidence }: { evidence: StrategyEvidence }) {
  const factor = evidence.factorEvidence;
  if (!factor) return null;
  const bands = factor.fields[0]?.rankBands.map((row) => row.band) ?? [];
  return (
    <section className="panel factor-evidence-panel" aria-labelledby="factor-evidence-title">
      <div className="lab-panel-heading">
        <h3 id="factor-evidence-title">Factor evidence</h3>
        <span className={`evidence-status evidence-status-${factor.status}`}>{factor.status}</span>
      </div>
      <p className="evidence-coverage">Descriptive evidence, not a forecast · signal-date field vs next-session return · {factorCoverageLabel(factor)}</p>
      {factor.status === "available" ? (
        <div className="table-scroll">
          <table className="evidence-table factor-evidence-table">
            <caption className="visually-hidden">Per-field rank IC, hit rate and rank-band returns over the selected review window</caption>
            <thead>
              <tr>
                <th scope="col">Field</th>
                <th scope="col">Mean rank IC</th>
                <th scope="col">t</th>
                <th scope="col">IC &gt; 0</th>
                <th scope="col">Top {factor.hitRateTopN} hit rate</th>
                {bands.map((band) => <th scope="col" key={band}>Rank {band}</th>)}
              </tr>
            </thead>
            <tbody>
              {factor.fields.map((row) => (
                <tr key={row.field}>
                  <th scope="row">{label(row.field)}</th>
                  <td className={row.meanRankIc === null ? "neutral" : valueTone(row.meanRankIc)}>
                    {row.meanRankIc === null ? "—" : signedFixed(row.meanRankIc)}
                  </td>
                  <td className={`factor-t factor-t-${factorIcStrength(row)}`}>{row.tStat === null ? "—" : `${row.tStat > 0 ? "+" : ""}${row.tStat.toFixed(2)}`}</td>
                  <td>{optionalRatio(row.positiveIcShare)}<span className="factor-sub"> of {row.icSessionCount}</span></td>
                  <td>{optionalRatio(row.topHitRate)}</td>
                  {row.rankBands.map((band) => (
                    <td key={band.band} className={band.avgReturn === null ? "neutral" : valueTone(band.avgReturn)}>
                      {optionalPercent(band.avgReturn)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="evidence-coverage">No review in this window has enough stored candidates to measure rank correlation.</p>
      )}
      <p className="evidence-coverage">
        Base win rate {optionalRatio(factor.baseWinRate)} across all counted candidates. {factor.note}
      </p>
    </section>
  );
}

export function BreadthEvidencePanel({ evidence }: { evidence: StrategyEvidence }) {
  const breadth = evidence.breadth;
  return (
    <section className="panel breadth-evidence-panel" aria-labelledby="breadth-evidence-title">
      <div className="lab-panel-heading">
        <h3 id="breadth-evidence-title">Signal-snapshot breadth</h3>
        <span className={`evidence-status evidence-status-${breadth.status}`}>{breadth.status}</span>
      </div>
      <dl className="lab-kpi-grid breadth-kpis">
        <div><dt>Average advancers</dt><dd>{breadth.averageAdvancerRatio === null ? "—" : ratioPercent(breadth.averageAdvancerRatio)}</dd></div>
        <div><dt>Minimum</dt><dd>{breadth.minimumAdvancerRatio === null ? "—" : ratioPercent(breadth.minimumAdvancerRatio)}</dd></div>
        <div><dt>Maximum</dt><dd>{breadth.maximumAdvancerRatio === null ? "—" : ratioPercent(breadth.maximumAdvancerRatio)}</dd></div>
        <div><dt>Exact snapshots</dt><dd>{breadth.availableSessionCount}/{evidence.window.includedReviewCount}</dd></div>
      </dl>
      <div className="breadth-session-list">
        {breadth.sessions.map((session) => (
          <div key={session.reviewId}>
            <span>{displayDate(session.signalDate)}</span>
            <div className="breadth-bar" aria-label={session.advancerRatio === null ? "Breadth unavailable" : `${ratioPercent(session.advancerRatio)} advancers`}>
              <i style={{ width: `${(session.advancerRatio ?? 0) * 100}%` }} />
            </div>
            <strong>{session.advancerRatio === null ? "Unavailable" : ratioPercent(session.advancerRatio)}</strong>
          </div>
        ))}
      </div>
    </section>
  );
}

function PilotArmCell({ arm }: { arm: PilotSessionArm | null }) {
  if (!arm) return <td className="neutral">—</td>;
  return (
    <td className={valueTone(arm.averageReturn)}>
      {percent(arm.averageReturn)}
      <OpenCloseArmLine summary={arm.openToClose} />
    </td>
  );
}

export function PilotSessionTable({ evidence }: { evidence: StrategyEvidence }) {
  return (
    <section className="panel pilot-session-panel" aria-labelledby="pilot-session-title">
      <h3 id="pilot-session-title">Persisted pilot sessions</h3>
      {evidence.comparison.sessions.length === 0 ? (
        <p className="evidence-empty-inline">No persisted pilot sessions fall inside this review window.</p>
      ) : (
        <div className="table-scroll">
          <table className="evidence-table session-table">
            <thead><tr><th>Signal date</th><th>Pair</th><th>Score-ranked</th><th>Bucketed</th></tr></thead>
            <tbody>
              {evidence.comparison.sessions.map((session) => (
                <tr key={session.signalSnapshotId}>
                  <td>{displayDate(session.signalDate)}</td>
                  <td><span className={`evidence-status evidence-status-${session.pairStatus}`}>{session.pairStatus}</span></td>
                  <PilotArmCell arm={session.scoreRanked} />
                  <PilotArmCell arm={session.bucketed} />
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function UniverseBenchmarkPanel({ evidence }: { evidence: StrategyEvidence }) {
  const benchmark = evidence.universeBenchmark;
  const guardrail = guardrailDisplay(evidence.universeGuardrail);
  const optionalPercent = (value: number | null) => (value === null ? "—" : percent(value));
  const optionalTone = (value: number | null) => (value === null ? "neutral" : valueTone(value));
  return (
    <section className="panel universe-benchmark-panel" aria-labelledby="universe-benchmark-title">
      <div className="lab-panel-heading">
        <h3 id="universe-benchmark-title">Picks vs equal-weight universe</h3>
        <span className={`evidence-status evidence-status-${benchmark.status}`}>{label(benchmark.status)}</span>
      </div>
      <p className="evidence-coverage universe-benchmark-definition">
        Universe = equal-weight mean of every stock's stored return in the review-date snapshot, saved with each review. Excess = picks' average return minus the universe mean.
      </p>
      <dl className="lab-kpi-grid">
        <div><dt>Picks, compounded (captured)</dt><dd className={optionalTone(benchmark.picksCompoundedReturn)}>{optionalPercent(benchmark.picksCompoundedReturn)}</dd></div>
        <div><dt>Universe, compounded (captured)</dt><dd className={optionalTone(benchmark.universeCompoundedReturn)}>{optionalPercent(benchmark.universeCompoundedReturn)}</dd></div>
        <div><dt>Mean excess / session</dt><dd className={optionalTone(benchmark.meanExcessReturn)}>{optionalPercent(benchmark.meanExcessReturn)}</dd></div>
        <div><dt>Sessions beating universe</dt><dd>{beatingUniverseLabel(benchmark)}</dd></div>
      </dl>
      <div className={`universe-guardrail universe-guardrail-${guardrail.tone}`} role="status">
        <div>
          <strong>Rolling guardrail</strong>
          <span className={`evidence-status evidence-status-guardrail-${guardrail.tone}`}>{guardrail.title}</span>
        </div>
        <p>{guardrail.detail}</p>
      </div>
      {benchmark.sessions.length > 0 && (
        <div className="table-scroll universe-session-scroll" tabIndex={0} aria-label="Per-review picks versus universe">
          <table className="evidence-table universe-session-table" aria-label="Picks versus equal-weight universe per review">
            <thead><tr><th>Signal date</th><th>Review date</th><th>Picks</th><th>Universe mean</th><th>Universe median</th><th>Universe size</th><th>Excess</th></tr></thead>
            <tbody>
              {benchmark.sessions.map((session) => (
                <tr key={session.reviewId}>
                  <td>{displayDate(session.signalDate)}</td>
                  <td>{displayDate(session.reviewDate)}</td>
                  <td className={valueTone(session.picksReturn)}>{percent(session.picksReturn)}</td>
                  {session.status === "captured" ? (
                    <>
                      <td className={optionalTone(session.universeMeanReturn)}>{optionalPercent(session.universeMeanReturn)}</td>
                      <td className={optionalTone(session.universeMedianReturn)}>{optionalPercent(session.universeMedianReturn)}</td>
                      <td>{session.universeSize ?? "—"}</td>
                      <td className={optionalTone(session.excessReturn)}>{optionalPercent(session.excessReturn)}</td>
                    </>
                  ) : (
                    <td colSpan={4} className="universe-not-captured">Not captured (review predates the benchmark)</td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
