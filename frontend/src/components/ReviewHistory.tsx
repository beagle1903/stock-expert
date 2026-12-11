import { useEffect, useRef } from "react";
import { CaretLeft, CaretRight } from "@phosphor-icons/react";
import type { ReviewHistoryItem } from "../domain/dashboard";
import { displayDate, percent, reviewDate, valueTone } from "../format";

export function ReviewHistoryList({ reviews, selectedId, onSelect }: {
  reviews: ReviewHistoryItem[];
  selectedId: number | null;
  onSelect: (reviewId: number) => void;
}) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const selectedRowRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    const list = listRef.current;
    const row = selectedRowRef.current;
    if (!list || !row) return;
    const listRect = list.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    if (rowRect.top < listRect.top || rowRect.bottom > listRect.bottom) {
      list.scrollTop += rowRect.top - listRect.top - (listRect.height - rowRect.height) / 2;
    }
  }, [selectedId]);

  return (
    <section className="panel review-history-panel" aria-labelledby="review-history-title">
      <h2 id="review-history-title">Review history <span>• {reviews.length}</span></h2>
      <div className="review-history-columns" aria-hidden="true"><span>Signal date</span><span>Avg</span><span>Wins</span></div>
      {reviews.length === 0 ? (
        <p className="review-history-empty">No persisted review history is available yet.</p>
      ) : (
        <div className="review-history-list" ref={listRef} aria-label="Previous pick reviews">
          {reviews.map((review) => (
            <button
              type="button"
              className={`review-history-row ${selectedId === review.id ? "is-selected" : ""}`}
              key={review.id}
              ref={selectedId === review.id ? selectedRowRef : undefined}
              onClick={() => onSelect(review.id)}
              aria-current={selectedId === review.id ? "date" : undefined}
              aria-label={`Review ${review.id}, signal ${review.signalDate}, average return ${percent(review.averageReturn)}, ${review.wins} wins out of ${review.pickCount}`}
            >
              <span className="history-row-date">
                <strong>{reviewDate(review.signalDate)}</strong>
                <small>Reviewed {reviewDate(review.reviewDate)}</small>
              </span>
              <span className={`${valueTone(review.averageReturn)} history-return`}>{percent(review.averageReturn)}</span>
              <span className="history-wins">{review.wins}/{review.pickCount}<small>wins</small></span>
            </button>
          ))}
        </div>
      )}
    </section>
  );
}

export function ReviewNavigator({ reviews, selectedId, loading, onSelect }: {
  reviews: ReviewHistoryItem[];
  selectedId: number | null;
  loading: boolean;
  onSelect: (reviewId: number) => void;
}) {
  const selectedIndex = reviews.findIndex((review) => review.id === selectedId);
  const newerReview = selectedIndex > 0 ? reviews[selectedIndex - 1] : null;
  const olderReview = selectedIndex >= 0 && selectedIndex < reviews.length - 1 ? reviews[selectedIndex + 1] : null;
  const position = selectedIndex >= 0 ? selectedIndex + 1 : 0;

  return (
    <section className="panel review-navigator" aria-labelledby="review-navigator-title">
      <div className="review-navigator-copy">
        <p className="eyebrow">Browse history</p>
        <h2 id="review-navigator-title">Choose a signal date</h2>
        <p>{reviews.length === 0 ? "No persisted reviews" : `${position} of ${reviews.length} · newest first`}</p>
      </div>
      <div className="review-navigator-controls">
        <button
          type="button"
          className="review-step-button"
          disabled={loading || !newerReview}
          onClick={() => newerReview && onSelect(newerReview.id)}
          aria-label={newerReview ? `Newer review, signal ${newerReview.signalDate}` : "No newer review"}
        >
          <CaretLeft size={18} aria-hidden="true" /> Newer
        </button>
        <label className="review-date-control">
          <span>Signal date</span>
          <select
            value={selectedId ?? ""}
            disabled={loading || reviews.length === 0}
            onChange={(event) => onSelect(Number(event.target.value))}
          >
            {reviews.map((review) => (
              <option value={review.id} key={review.id}>
                {displayDate(review.signalDate)} · {percent(review.averageReturn)} avg · {review.wins}/{review.pickCount} wins
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          className="review-step-button"
          disabled={loading || !olderReview}
          onClick={() => olderReview && onSelect(olderReview.id)}
          aria-label={olderReview ? `Older review, signal ${olderReview.signalDate}` : "No older review"}
        >
          Older <CaretRight size={18} aria-hidden="true" />
        </button>
      </div>
    </section>
  );
}
