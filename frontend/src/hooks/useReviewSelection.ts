import { useEffect, useRef, useState } from "react";
import type { DashboardRepository } from "../data/dashboardRepository";
import { resolveLinkedSelection } from "../data/urlStateViewModel.mjs";
import type { DashboardData, ReviewSummary, ViewKey } from "../domain/dashboard";
import type { StrategyPlayback } from "../domain/strategyPlayback";

// Selected review and its point-in-time playback. `linkedReviewId` comes from
// the URL; it is honoured on every dashboard load until the user picks another
// review or a routine run reloads the dashboard, so StrictMode's double load
// keeps the linked review but a fresh routine result is never hidden.
// Without a link, loads return to the newest review as before.
export function useReviewSelection(
  repository: DashboardRepository,
  data: DashboardData | null,
  activeView: ViewKey,
  linkedReviewId: number | null,
) {
  const [selectedReviewId, setSelectedReviewId] = useState<number | null>(null);
  const [selectedReview, setSelectedReview] = useState<ReviewSummary | null>(null);
  const [selectedPlayback, setSelectedPlayback] = useState<StrategyPlayback | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [missingLinkedId, setMissingLinkedId] = useState<number | null>(null);
  const reviewRequestId = useRef(0);
  const pendingLinkedId = useRef(linkedReviewId);

  useEffect(() => {
    const requestId = ++reviewRequestId.current;
    const latestId = data?.review?.id ?? null;
    const { selectedId, missingRequestedId } = data
      ? resolveLinkedSelection(
        pendingLinkedId.current,
        data.reviewHistory.map((review) => review.id),
        latestId,
      )
      : { selectedId: null, missingRequestedId: null };
    setLoading(false);
    setSelectedReviewId(selectedId);
    setSelectedReview(selectedId !== null && selectedId === latestId ? data?.review ?? null : null);
    setSelectedPlayback(null);
    setError(null);
    setMissingLinkedId(missingRequestedId);
    if (activeView === "reviews" && selectedId !== null) {
      setLoading(true);
      void repository.loadPlayback(selectedId)
        .then((playback) => {
          if (requestId !== reviewRequestId.current) return;
          setSelectedPlayback(playback);
          setSelectedReview(playback.review);
        })
        .catch((loadError) => {
          if (requestId !== reviewRequestId.current) return;
          setError(loadError instanceof Error ? loadError.message : "The selected playback could not be loaded.");
        })
        .finally(() => {
          if (requestId === reviewRequestId.current) setLoading(false);
        });
    }
  }, [data]);

  const revealReviewDetail = () => {
    if (!window.matchMedia("(max-width: 820px)").matches) return;
    window.setTimeout(() => document.getElementById("review-detail")?.scrollIntoView({
      behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
      block: "start",
    }), 0);
  };

  const selectReview = async (reviewId: number) => {
    pendingLinkedId.current = null;
    setMissingLinkedId(null);
    if (selectedPlayback?.review.id === reviewId) {
      revealReviewDetail();
      return;
    }
    const requestId = ++reviewRequestId.current;
    setSelectedReviewId(reviewId);
    setError(null);
    setLoading(true);
    revealReviewDetail();
    try {
      const playback = await repository.loadPlayback(reviewId);
      if (requestId === reviewRequestId.current) {
        setSelectedPlayback(playback);
        setSelectedReview(playback.review);
      }
    } catch (loadError) {
      if (requestId === reviewRequestId.current) {
        setSelectedPlayback(null);
        setSelectedReview(null);
        setError(loadError instanceof Error ? loadError.message : "The selected playback could not be loaded.");
      }
    } finally {
      if (requestId === reviewRequestId.current) setLoading(false);
    }
  };

  // Called when the Reviews view opens: load playback for a selection made
  // while another view was active (including one restored from the URL).
  const ensurePlayback = () => {
    if (selectedReviewId !== null && selectedPlayback?.review.id !== selectedReviewId) {
      void selectReview(selectedReviewId);
    }
  };

  // A completed routine should show its newest review, not the old link.
  const forgetLink = () => {
    pendingLinkedId.current = null;
  };

  return {
    selectedReviewId,
    selectedReview,
    selectedPlayback,
    loading,
    error,
    missingLinkedId,
    selectReview,
    ensurePlayback,
    forgetLink,
  };
}
