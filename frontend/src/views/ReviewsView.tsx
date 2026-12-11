import { MissedMoverExplorer } from "../components/MissedMoverExplorer";
import { ReviewHistoryList, ReviewNavigator } from "../components/ReviewHistory";
import { ReviewPanel } from "../components/ReviewPanel";
import { StrategyPlaybackPanel } from "../components/StrategyPlaybackPanel";
import type { ReviewHistoryItem, ReviewSummary } from "../domain/dashboard";
import type { StrategyPlayback } from "../domain/strategyPlayback";
import { missingLinkedReviewNotice } from "../data/urlStateViewModel.mjs";
import { displayDate } from "../format";

export function ReviewsView({
  reviews,
  selectedReview,
  selectedPlayback,
  selectedReviewId,
  loading,
  error,
  missingLinkedId = null,
  onSelect,
}: {
  reviews: ReviewHistoryItem[];
  selectedReview: ReviewSummary | null;
  selectedPlayback: StrategyPlayback | null;
  selectedReviewId: number | null;
  loading: boolean;
  error: string | null;
  missingLinkedId?: number | null;
  onSelect: (reviewId: number) => void;
}) {
  return (
    <div className="reviews-view">
      <div className="view-intro"><p className="eyebrow">Persisted performance</p><h2>Review past picks</h2><p>Replay each preserved signal basket, its exact market snapshot, and eventual recorded outcome.</p></div>
      {missingLinkedId !== null && (
        <div className="evidence-notices" role="status"><p>{missingLinkedReviewNotice(missingLinkedId)}</p></div>
      )}
      <ReviewNavigator reviews={reviews} selectedId={selectedReviewId} loading={loading} onSelect={onSelect} />
      <div className="review-history-layout">
        <ReviewHistoryList reviews={reviews} selectedId={selectedReviewId} onSelect={onSelect} />
        <div className="review-detail" id="review-detail" aria-live="polite" aria-busy={loading}>
          {error && <p className="review-error" role="alert">{error}</p>}
          <StrategyPlaybackPanel playback={selectedPlayback} loading={loading} />
          <ReviewPanel
            review={selectedReview}
            title={selectedReview ? `Picks from ${displayDate(selectedReview.signalDate)}` : "Review details"}
            expanded
            loading={loading}
          />
          {!loading && !error && selectedReview && (
            <MissedMoverExplorer key={selectedReview.id} review={selectedReview} />
          )}
        </div>
      </div>
    </div>
  );
}
