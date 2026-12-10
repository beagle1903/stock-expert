# Feature: Session Coverage

GitHub issue #44. A read-only report of where the persisted evidence has gaps.
It never imports, ranks, reviews, backfills, or writes anything.

## What it reports

Only operational snapshots count (`source_label` `daily_csv` or `legacy`, the
same allow-list ranking and review use). Yahoo and any other source label are
ignored entirely. Rows dated after the as-of date are ignored, so the report
never reads future evidence.

- **Missing sessions**: BIST trading sessions (from `stock_expert/trading_calendar.py`)
  from the start up to but excluding the as-of date with no operational
  snapshot. The default start is the earliest operational snapshot date. The
  as-of day is left out because its snapshot is normally imported by that
  day's own routine.
- **Baskets without a review**: pick-owning operational snapshots that no
  `review_runs` row points at through `signal_snapshot_id`. Older review rows
  without a snapshot id cover the newest pick-owning snapshot of their signal
  date. Only review rows with `review_date` on or before the as-of date count,
  so a historical report (for example `coverage --date 2026-06-01` after the
  2026-06-01 basket was reviewed on 06-02) still shows the basket as pending.
  Each basket shows its snapshot id, signal date, target trade date
  (`next_trading_session(signal date)`), and a reason, checked in this order:
  - `non_session`: the signal date is a weekend or holiday, so the basket is
    never reviewed (for example snapshot 176 on 2026-11-07).
  - `superseded`: the basket is not the newest operational snapshot of its
    signal date. Review reads `get_latest_snapshot_id(signal date)`, the newest
    operational snapshot whether or not it owns picks. When that newest
    snapshot owns no picks the basket is still `superseded` and carries
    `newest_snapshot_has_no_picks` (`newestSnapshotHasNoPicks` in the API), so
    the operator can see why it will never be reviewed.
    A basket is also `superseded` when its signal date already has a review
    row (by `signal_snapshot_id` or the legacy signal-date fallback) from
    another snapshot, even if the basket is the newest snapshot: review
    identity is unique on signal and review dates and reviewed evidence is
    immutable, so a later import for that date is never reviewed. Such baskets
    carry `signal_date_already_reviewed` (`signalDateAlreadyReviewed` in the
    API), matching `llm_pilot_api._is_superseded`.
  - `pending`: the target trade date is on or after the as-of date, so it is not reviewable yet.
  - `unreviewed`: otherwise; the target trade date has passed with no review.
- **Non-session snapshots**: operational snapshots stored under a weekend or
  holiday date (for example snapshot 176 on 2026-11-07).
- **Calendar warnings**: `calendar_coverage_warnings` for every year from the
  start to the as-of date that has no confirmed variable-holiday entry.
- **Summary counts**: missing sessions, unreviewed, pending, superseded, and
  non-session baskets, and non-session snapshots. Only `unreviewed` counts as
  an unreviewed basket.

## Surfaces

- CLI: `python -m stock_expert coverage [--date AS_OF] [--from START]`
  (as-of defaults to today). A start after the as-of date or a malformed date
  prints `coverage: ...` on stderr and exits 1.
- `routine`: after the prior-session review step it prints at most one
  stderr line (prefix `routine:`) for each of:
  1. the previous trading session before the routine date has no operational
     snapshot, so no basket targets the routine date and none can be reviewed;
  2. the newest reviewable basket (the newest operational snapshot of a
     trading session, when it owns picks) whose target trade date is before
     the routine date has no review. Superseded and non-session baskets never
     qualify, and a signal date already reviewed from another snapshot counts
     as reviewed.
  If the check itself fails, the routine prints `routine: session coverage
  check failed (...); continuing.` and carries on.
  These lines are evidence only: review, ranking, picks, and the stdout
  sections and JSON header are unchanged (the header is printed before the
  review, so the warnings are not added to it).
- Web API: `GET /api/coverage?date=YYYY-MM-DD&from=YYYY-MM-DD` (both optional)
  returns `{"coverage": {asOf, start, summary: {missingSessions,
  unreviewedBaskets, pendingBaskets, supersededBaskets, nonSessionBaskets,
  nonSessionSnapshots}, missingSessions, unreviewedBaskets: [{snapshotId,
  signalDate, targetTradeDate, reason, newestSnapshotHasNoPicks,
  signalDateAlreadyReviewed}], nonSessionSnapshots: [{snapshotId, snapshotDate}],
  calendarWarnings}}`. Invalid dates or `from` after `date` return 400 with
  `{"error": ...}`. It never invokes ranking.
- Evidence Console: a read-only "Session coverage" panel in Data & Runs, below
  the routine launcher. See `docs/features/dashboard.md`.

## Code

- `stock_expert/session_coverage.py`: pure `trading_sessions_between`,
  `missing_sessions_in_span`, `assess_session_coverage`, and
  `routine_coverage_warnings`.
- `stock_expert/database.py`: `load_session_coverage_inputs` (plain SELECTs).
- `stock_expert/services.py`: `session_coverage`, `coverage_output`,
  `routine_session_coverage_warnings`.
- Tests: `tests/test_session_coverage.py`, `frontend/tests/session-coverage.test.mjs`.

## Strategy Lab window span (issue #77)

`/api/strategy-evidence` adds `window.sessionSpan` (`null` when the window has
no reviews): `startDate` is the earliest included review's signal date
(`as_of_date`), `endDate` the latest included review's `review_date`, both
inclusive. It lists `sessionCount`, `missingSessionCount`, and
`missingSessions`: BIST sessions in that span with no operational
(`daily_csv`/`legacy`) snapshot. Sessions between non-adjacent reviews count,
and so does the end date if its snapshot is not stored yet. It is computed on
read with `missing_sessions_in_span` and `load_session_coverage_inputs`; it
never ranks or writes. Strategy Lab shows the count next to the window and a
"Degraded evidence" notice (up to five dates, then "+N more") when above zero.

## Out of scope

Backfilling missing sessions and any change to the signal-window coverage of
issue #45.
