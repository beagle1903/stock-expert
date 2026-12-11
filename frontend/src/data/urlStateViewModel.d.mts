export const DEFAULT_VIEW: "picks";

export function viewFromSearch<T extends string>(search: string, viewKeys: readonly T[], fallback?: T): T;
export function idFromSearch(search: string, name: string): number | null;
export function linkedSelectionFromSearch(search: string): {
  reviewId: number | null;
  snapshotId: number | null;
};
export function consoleSearch(
  search: string,
  selection: { view: string; reviewId?: number | null; snapshotId?: number | null },
): string;
export function resolveLinkedSelection(
  requestedId: number | null,
  availableIds: number[],
  fallbackId: number | null,
): { selectedId: number | null; missingRequestedId: number | null };
export function missingLinkedReviewNotice(reviewId: number): string;
export function missingLinkedSnapshotNotice(snapshotId: number): string;
