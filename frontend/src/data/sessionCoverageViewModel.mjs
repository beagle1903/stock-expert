const REASON_LABELS = {
  unreviewed: "Unreviewed",
  pending: "Pending review",
  superseded: "Superseded",
  non_session: "Non-session date",
};

const REASON_DETAILS = {
  unreviewed: "The target trade date has passed and no review row points at this basket.",
  pending: "The target trade date is on or after the report date, so it is not reviewable yet.",
  superseded: "A newer operational snapshot exists for the same signal date; review reads that one.",
  non_session: "The signal date is a weekend or holiday, so this basket is never reviewed.",
};

const NEWEST_WITHOUT_PICKS_DETAIL =
  "The newest snapshot for this signal date has no picks, so this basket is never reviewed.";

const SIGNAL_DATE_ALREADY_REVIEWED_DETAIL =
  "The signal date was already reviewed from another snapshot; reviewed evidence is immutable, so this basket is never reviewed.";

export function coverageReasonLabel(reason) {
  return REASON_LABELS[reason] ?? reason;
}

export function coverageReasonDetail(reason, newestSnapshotHasNoPicks = false, signalDateAlreadyReviewed = false) {
  if (reason === "superseded" && signalDateAlreadyReviewed) return SIGNAL_DATE_ALREADY_REVIEWED_DETAIL;
  if (reason === "superseded" && newestSnapshotHasNoPicks) return NEWEST_WITHOUT_PICKS_DETAIL;
  return REASON_DETAILS[reason] ?? "";
}

export function coverageWindowLabel(coverage) {
  if (!coverage) return "";
  if (!coverage.start) return `No operational snapshots on or before ${coverage.asOf}.`;
  return `${coverage.start} → ${coverage.asOf}`;
}

export function coverageSummaryItems(coverage) {
  const summary = coverage?.summary;
  if (!summary) return [];
  return [
    { key: "missingSessions", label: "Missing sessions", value: summary.missingSessions, attention: summary.missingSessions > 0 },
    { key: "unreviewedBaskets", label: "Unreviewed baskets", value: summary.unreviewedBaskets, attention: summary.unreviewedBaskets > 0 },
    { key: "pendingBaskets", label: "Pending baskets", value: summary.pendingBaskets, attention: false },
    { key: "supersededBaskets", label: "Superseded baskets", value: summary.supersededBaskets, attention: false },
    { key: "nonSessionBaskets", label: "Non-session baskets", value: summary.nonSessionBaskets ?? 0, attention: false },
    { key: "nonSessionSnapshots", label: "Non-session snapshots", value: summary.nonSessionSnapshots, attention: summary.nonSessionSnapshots > 0 },
  ];
}

export function coverageIsComplete(coverage) {
  if (!coverage) return false;
  const summary = coverage.summary;
  return summary.missingSessions === 0
    && summary.unreviewedBaskets === 0
    && summary.nonSessionSnapshots === 0;
}

export function coverageBasketRows(coverage) {
  if (!coverage) return [];
  return [...coverage.unreviewedBaskets]
    .sort((left, right) => (
      right.signalDate.localeCompare(left.signalDate) || right.snapshotId - left.snapshotId
    ))
    .map((basket) => ({
      ...basket,
      reasonLabel: coverageReasonLabel(basket.reason),
      reasonDetail: coverageReasonDetail(
        basket.reason,
        basket.newestSnapshotHasNoPicks === true,
        basket.signalDateAlreadyReviewed === true,
      ),
    }));
}

export function coverageMissingSessions(coverage) {
  if (!coverage) return [];
  return [...coverage.missingSessions].sort((left, right) => right.localeCompare(left));
}
