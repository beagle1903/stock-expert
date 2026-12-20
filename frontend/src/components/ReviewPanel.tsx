import type { ReviewSummary } from "../domain/dashboard";
import { openCloseSummaryDisplay, pickOpenCloseDisplay } from "../data/openCloseViewModel.mjs";
import { percent, reviewDate, valueTone } from "../format";

export function ReviewPanel({ review, expanded = false, title = "Last review", loading = false }: {
  review: ReviewSummary | null;
  expanded?: boolean;
  title?: string;
  loading?: boolean;
}) {
  if (loading) {
    return (
      <section className={`panel review-panel ${expanded ? "is-expanded" : ""}`} aria-labelledby="review-title" aria-live="polite">
        <h2 id="review-title">{title}</h2>
        <p className="review-loading">Loading persisted review details…</p>
      </section>
    );
  }
  if (!review) {
    return (
      <section className={`panel review-panel ${expanded ? "is-expanded" : ""}`} aria-labelledby="review-title">
        <h2 id="review-title">{title}</h2>
        <p>No persisted review is available yet.</p>
      </section>
    );
  }
  const openClose = openCloseSummaryDisplay(review.openToClose);
  return (
    <section className={`panel review-panel ${expanded ? "is-expanded" : ""}`} aria-labelledby="review-title">
      <h2 id="review-title">{title}</h2>
      <div className="review-dates">
        <strong>Review #{review.id}</strong>
        <span>Signal {reviewDate(review.signalDate)}</span>
        <span>Review {reviewDate(review.reviewDate)}</span>
      </div>
      <dl className="review-metrics">
        <div><dt>Average return</dt><dd className={valueTone(review.averageReturn)}>{percent(review.averageReturn)}</dd></div>
        <div><dt>Open to close (Yahoo)</dt><dd className={openClose.tone}>{openClose.text}</dd></div>
        <div><dt>Win rate</dt><dd className="neutral">{(review.winRate * 100).toFixed(0)}%</dd></div>
        <div><dt>Wins</dt><dd className="neutral">{review.wins} of {review.pickCount}</dd></div>
      </dl>
      <div className="threshold">
        <span>Minimum win threshold</span>
        <strong>+{(review.minimumWinReturn * 100).toFixed(0)}%</strong>
      </div>
      <p className="open-close-note">
        Return is the stored open to close; daily_csv opens are the previous close, so it includes the overnight gap.
        Open to close (Yahoo) is a secondary figure from optional Yahoo OHLCV bars; gap is return minus it. {openClose.detail}
      </p>
      <h3>Reviewed outcomes</h3>
      {review.outcomes.length === 0 ? (
        <p className="review-empty-outcomes">No pick outcomes were recorded for this review.</p>
      ) : (
        <table className="outcome-table" aria-label="Reviewed pick outcomes">
          <thead>
            <tr><th scope="col">Pick</th><th scope="col">Return</th><th scope="col">Open to close (Yahoo)</th><th scope="col">Gap</th><th scope="col">Result</th></tr>
          </thead>
          <tbody>
            {review.outcomes.map((outcome) => {
              const secondary = pickOpenCloseDisplay(outcome.openToClose);
              return (
                <tr key={outcome.ticker}>
                  <td><strong>{outcome.ticker}</strong></td>
                  <td className={valueTone(outcome.returnPct)}>{percent(outcome.returnPct)}</td>
                  <td className={secondary.tone}>{secondary.text}</td>
                  <td className={secondary.gapTone}>{secondary.gapText}</td>
                  <td className={outcome.won ? "positive" : "negative"}>{outcome.won ? "Win" : "Loss"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}
