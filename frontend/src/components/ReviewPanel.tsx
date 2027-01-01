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
        <div><dt>Win rate</dt><dd className="neutral">{(review.winRate * 100).toFixed(0)}%</dd></div>
        <div><dt>Wins</dt><dd className="neutral">{review.wins} of {review.pickCount}</dd></div>
      </dl>
      <div className="threshold">
        <span>Minimum win threshold</span>
        <strong>+{(review.minimumWinReturn * 100).toFixed(0)}%</strong>
      </div>
      <div className="threshold open-close-summary">
        <span>Open to close</span>
        <strong className={openClose.tone}>
          {openClose.text}{openClose.coverageText && <small> ({openClose.coverageText})</small>}
        </strong>
      </div>
      <p className="open-close-note">
        Return runs from the stored open, which for daily_csv is the previous close, so it includes the overnight gap.
        O→C is a secondary open-to-close figure from a separate opening-price source; gap is return minus it (approximate: different sources). {openClose.detail}
      </p>
      <h3>Reviewed outcomes</h3>
      {review.outcomes.length === 0 ? (
        <p className="review-empty-outcomes">No pick outcomes were recorded for this review.</p>
      ) : (
        <div className="table-scroll">
        <table className="outcome-table" aria-label="Reviewed pick outcomes">
          <thead>
            <tr><th scope="col">Pick</th><th scope="col">Return</th><th scope="col"><abbr title="Open to close" aria-label="Open to close">O→C</abbr></th><th scope="col">Gap</th><th scope="col">Result</th></tr>
          </thead>
          <tbody>
            {review.outcomes.map((outcome) => {
              const secondary = pickOpenCloseDisplay(outcome.openToClose);
              return (
                <tr key={outcome.ticker}>
                  <td><strong>{outcome.ticker}</strong></td>
                  <td className={valueTone(outcome.returnPct)}>{percent(outcome.returnPct)}</td>
                  <td className={secondary.tone}>{secondary.text}{secondary.sourceText && <small className="neutral"> {secondary.sourceText}</small>}</td>
                  <td className="neutral">{secondary.gapText}</td>
                  <td className={outcome.won ? "positive" : "negative"}>{outcome.won ? "Win" : "Loss"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
        </div>
      )}
    </section>
  );
}
