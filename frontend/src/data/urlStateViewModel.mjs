// URL state for the Evidence Console: `?view=`, plus `review` and `snapshot`
// selections so a reload or a shared link reopens the same evidence.
// Read-only: these parameters only choose which persisted row to show.

export const DEFAULT_VIEW = "picks";

export function viewFromSearch(search, viewKeys, fallback = DEFAULT_VIEW) {
  const requested = new URLSearchParams(search).get("view");
  return viewKeys.includes(requested) ? requested : fallback;
}

export function idFromSearch(search, name) {
  const raw = new URLSearchParams(search).get(name);
  if (raw === null || !/^\d+$/.test(raw)) return null;
  const id = Number(raw);
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}

export function linkedSelectionFromSearch(search) {
  return {
    reviewId: idFromSearch(search, "review"),
    snapshotId: idFromSearch(search, "snapshot"),
  };
}

// Builds the query string for the current view and selection. `review` is kept
// only on the Reviews view and `snapshot` only on the Snapshots view, so a
// shared link never carries a selection the opened view does not show.
// Unrelated parameters are preserved.
export function consoleSearch(search, { view, reviewId = null, snapshotId = null }) {
  const params = new URLSearchParams(search);
  if (view === DEFAULT_VIEW) params.delete("view");
  else params.set("view", view);
  if (view === "reviews" && reviewId !== null) params.set("review", String(reviewId));
  else params.delete("review");
  if (view === "snapshots" && snapshotId !== null) params.set("snapshot", String(snapshotId));
  else params.delete("snapshot");
  const query = params.toString();
  return query ? `?${query}` : "";
}

// Resolves a linked id against the persisted rows. An id that is not in the
// list falls back to the default row and is reported, never silently swapped.
export function resolveLinkedSelection(requestedId, availableIds, fallbackId) {
  if (requestedId === null) return { selectedId: fallbackId, missingRequestedId: null };
  if (availableIds.includes(requestedId)) return { selectedId: requestedId, missingRequestedId: null };
  return { selectedId: fallbackId, missingRequestedId: requestedId };
}

export function missingLinkedReviewNotice(reviewId) {
  return `Review #${reviewId} from the link is not in the persisted review history. Showing the newest review instead.`;
}

export function missingLinkedSnapshotNotice(snapshotId) {
  return `Snapshot #${snapshotId} from the link is not a published snapshot. Showing the newest snapshot instead.`;
}
