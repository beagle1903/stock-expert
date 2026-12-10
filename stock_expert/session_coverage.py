"""Session coverage: which BIST sessions and baskets the evidence is missing.

A read-only report over operational snapshots (``daily_csv`` and ``legacy``
source labels) and review rows. It lists trading sessions with no operational
snapshot, pick-owning baskets that no review row points at, and operational
snapshots stored under a weekend or holiday date. It never imports, ranks,
reviews, or backfills anything; callers pass rows already read from SQLite.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta

from stock_expert.trading_calendar import (
    calendar_coverage_warnings,
    is_trading_session,
    next_trading_session,
    previous_trading_session,
)


REASON_SUPERSEDED = "superseded"
REASON_PENDING = "pending"
REASON_UNREVIEWED = "unreviewed"
REASON_NON_SESSION = "non_session"


@dataclass(frozen=True)
class CoverageSnapshot:
    """One operational snapshot row: its id, stored date, and whether it owns picks."""

    snapshot_id: int
    snapshot_date: date
    has_picks: bool


@dataclass(frozen=True)
class UnreviewedBasket:
    snapshot_id: int
    signal_date: date
    target_trade_date: date
    reason: str
    # Only for ``superseded``: the newest operational snapshot of the signal
    # date, the one review reads, owns no picks, so this basket is never reviewed.
    newest_snapshot_has_no_picks: bool = False
    # Only for ``superseded``: the signal date already has a review row from
    # another snapshot. Review identity is unique on signal and review dates
    # and reviewed evidence is immutable, so this basket is never reviewed.
    signal_date_already_reviewed: bool = False


@dataclass(frozen=True)
class NonSessionSnapshot:
    snapshot_id: int
    snapshot_date: date


@dataclass(frozen=True)
class SessionCoverage:
    as_of: date
    start: date | None
    missing_sessions: tuple[date, ...] = ()
    unreviewed_baskets: tuple[UnreviewedBasket, ...] = ()
    non_session_snapshots: tuple[NonSessionSnapshot, ...] = ()
    calendar_warnings: tuple[str, ...] = field(default_factory=tuple)

    def _reason_count(self, reason: str) -> int:
        return sum(1 for basket in self.unreviewed_baskets if basket.reason == reason)

    @property
    def summary(self) -> dict[str, int]:
        return {
            "missing_sessions": len(self.missing_sessions),
            "unreviewed_baskets": self._reason_count(REASON_UNREVIEWED),
            "pending_baskets": self._reason_count(REASON_PENDING),
            "superseded_baskets": self._reason_count(REASON_SUPERSEDED),
            "non_session_baskets": self._reason_count(REASON_NON_SESSION),
            "non_session_snapshots": len(self.non_session_snapshots),
        }


def trading_sessions_between(start: date, end: date) -> list[date]:
    """Every open BIST session from ``start`` to ``end``, both inclusive."""
    sessions: list[date] = []
    day = start
    while day <= end:
        if is_trading_session(day):
            sessions.append(day)
        day += timedelta(days=1)
    return sessions


def missing_sessions_in_span(start: date, end: date, snapshot_dates: Iterable[date]) -> list[date]:
    """Open BIST sessions from ``start`` to ``end`` (both inclusive) with no snapshot date, ascending."""
    present = set(snapshot_dates)
    return [day for day in trading_sessions_between(start, end) if day not in present]


def _years_between(start: date, end: date) -> list[date]:
    return [date(year, 1, 1) for year in range(start.year, end.year + 1)]


def _reviewed_ids(
    snapshots: list[CoverageSnapshot],
    reviewed_snapshot_ids: Iterable[int],
    legacy_reviewed_signal_dates: Iterable[date],
) -> set[int]:
    """Snapshot ids that a review row covers.

    Reviews normally point at their basket through ``signal_snapshot_id``.
    Older review rows have no snapshot id; such a row covers the newest
    pick-owning snapshot of its signal date, the basket a review reads.
    """
    reviewed = {int(snapshot_id) for snapshot_id in reviewed_snapshot_ids}
    legacy_dates = set(legacy_reviewed_signal_dates)
    if legacy_dates:
        newest_by_date: dict[date, int] = {}
        for snapshot in snapshots:
            if snapshot.has_picks and snapshot.snapshot_date in legacy_dates:
                current = newest_by_date.get(snapshot.snapshot_date)
                if current is None or snapshot.snapshot_id > current:
                    newest_by_date[snapshot.snapshot_date] = snapshot.snapshot_id
        reviewed.update(newest_by_date.values())
    return reviewed


def _reviewed_signal_dates(
    snapshots: list[CoverageSnapshot],
    reviewed_ids: set[int],
    legacy_reviewed_signal_dates: Iterable[date],
    reviewed_signal_dates: Iterable[date],
) -> set[date]:
    """Signal dates that already have a review row, whichever snapshot it read."""
    dates = set(reviewed_signal_dates) | set(legacy_reviewed_signal_dates)
    dates.update(snapshot.snapshot_date for snapshot in snapshots if snapshot.snapshot_id in reviewed_ids)
    return dates


def _newest_snapshot_by_date(snapshots: Iterable[CoverageSnapshot]) -> dict[date, CoverageSnapshot]:
    """Newest operational snapshot per date, picks or not.

    This is the snapshot review reads for a signal date
    (``get_latest_snapshot_id``), so any other pick-owning snapshot of the
    same date is superseded.
    """
    newest: dict[date, CoverageSnapshot] = {}
    for snapshot in snapshots:
        current = newest.get(snapshot.snapshot_date)
        if current is None or snapshot.snapshot_id > current.snapshot_id:
            newest[snapshot.snapshot_date] = snapshot
    return newest


def _classify_basket(
    snapshot: CoverageSnapshot,
    newest_by_date: dict[date, CoverageSnapshot],
    reviewed_dates: set[date],
    as_of: date,
) -> UnreviewedBasket:
    """Why an unreviewed basket has no review (mirrors ``llm_pilot_api._is_superseded``)."""
    target_trade_date = next_trading_session(snapshot.snapshot_date)
    newest = newest_by_date[snapshot.snapshot_date]
    newest_has_no_picks = False
    already_reviewed = False
    if not is_trading_session(snapshot.snapshot_date):
        reason = REASON_NON_SESSION
    elif newest.snapshot_id != snapshot.snapshot_id:
        reason = REASON_SUPERSEDED
        newest_has_no_picks = not newest.has_picks
        already_reviewed = snapshot.snapshot_date in reviewed_dates
    elif snapshot.snapshot_date in reviewed_dates:
        reason = REASON_SUPERSEDED
        already_reviewed = True
    elif target_trade_date >= as_of:
        reason = REASON_PENDING
    else:
        reason = REASON_UNREVIEWED
    return UnreviewedBasket(
        snapshot_id=snapshot.snapshot_id,
        signal_date=snapshot.snapshot_date,
        target_trade_date=target_trade_date,
        reason=reason,
        newest_snapshot_has_no_picks=newest_has_no_picks,
        signal_date_already_reviewed=already_reviewed,
    )


def assess_session_coverage(
    as_of: date,
    start: date | None,
    snapshots: Iterable[CoverageSnapshot],
    reviewed_snapshot_ids: Iterable[int],
    legacy_reviewed_signal_dates: Iterable[date] = (),
    reviewed_signal_dates: Iterable[date] = (),
) -> SessionCoverage:
    """Describe session and review gaps between ``start`` and ``as_of``.

    Missing sessions are counted strictly before ``as_of``. Baskets are listed
    up to and including ``as_of``.

    ``reviewed_signal_dates`` are the signal dates of every review row; a
    basket on such a date that no review points at is superseded.

    ``snapshots`` must already be operational rows only. Rows dated after
    ``as_of`` or before ``start`` are ignored. Without ``start`` the window
    begins at the earliest operational snapshot; with no snapshot at all the
    report is empty apart from calendar warnings for ``as_of``.
    """
    if start is not None and start > as_of:
        raise ValueError(
            f"coverage start {start.isoformat()} is after the as-of date {as_of.isoformat()}"
        )
    in_window = sorted(
        (
            snapshot
            for snapshot in snapshots
            if snapshot.snapshot_date <= as_of and (start is None or snapshot.snapshot_date >= start)
        ),
        key=lambda snapshot: (snapshot.snapshot_date, snapshot.snapshot_id),
    )
    window_start = start if start is not None else (in_window[0].snapshot_date if in_window else None)
    if window_start is None:
        return SessionCoverage(
            as_of=as_of,
            start=None,
            calendar_warnings=tuple(calendar_coverage_warnings(as_of)),
        )

    snapshot_dates = {snapshot.snapshot_date for snapshot in in_window}
    # The as-of day is excluded: its snapshot is normally imported by that
    # day's own routine, so it is not a gap yet.
    missing = tuple(
        day
        for day in trading_sessions_between(window_start, as_of - timedelta(days=1))
        if day not in snapshot_dates
    )

    legacy_dates = set(legacy_reviewed_signal_dates)
    reviewed = _reviewed_ids(in_window, reviewed_snapshot_ids, legacy_dates)
    reviewed_dates = _reviewed_signal_dates(in_window, reviewed, legacy_dates, reviewed_signal_dates)
    newest_by_date = _newest_snapshot_by_date(in_window)
    baskets = [
        _classify_basket(snapshot, newest_by_date, reviewed_dates, as_of)
        for snapshot in in_window
        if snapshot.has_picks and snapshot.snapshot_id not in reviewed
    ]

    non_session = tuple(
        NonSessionSnapshot(snapshot_id=snapshot.snapshot_id, snapshot_date=snapshot.snapshot_date)
        for snapshot in in_window
        if not is_trading_session(snapshot.snapshot_date)
    )
    return SessionCoverage(
        as_of=as_of,
        start=window_start,
        missing_sessions=missing,
        unreviewed_baskets=tuple(baskets),
        non_session_snapshots=non_session,
        calendar_warnings=tuple(calendar_coverage_warnings(*_years_between(window_start, as_of))),
    )


def routine_coverage_warnings(
    routine_date: date,
    snapshots: Iterable[CoverageSnapshot],
    reviewed_snapshot_ids: Iterable[int],
    legacy_reviewed_signal_dates: Iterable[date] = (),
    reviewed_signal_dates: Iterable[date] = (),
) -> list[str]:
    """At most two warnings for the routine on ``routine_date``.

    1. The previous trading session has no operational snapshot, so no basket
       targets ``routine_date`` and none can be reviewed for it.
    2. The newest non-superseded pick-owning basket whose target trade date is
       before ``routine_date`` still has no review row. Baskets on a
       non-session signal date, or on a signal date that already has a review
       from another snapshot, are never reviewable and are skipped.
    """
    rows = [snapshot for snapshot in snapshots if snapshot.snapshot_date <= routine_date]
    warnings: list[str] = []
    previous_session = previous_trading_session(routine_date)
    if not any(snapshot.snapshot_date == previous_session for snapshot in rows):
        warnings.append(
            f"no operational snapshot is stored for the previous trading session "
            f"{previous_session.isoformat()}, so no basket targets {routine_date.isoformat()} "
            "and no review exists for it; run `python -m stock_expert coverage` for the full gap list."
        )

    legacy_dates = set(legacy_reviewed_signal_dates)
    reviewed = _reviewed_ids(rows, reviewed_snapshot_ids, legacy_dates)
    reviewed_dates = _reviewed_signal_dates(rows, reviewed, legacy_dates, reviewed_signal_dates)
    # A basket review can read: the newest operational snapshot of a trading
    # session, when it owns picks. Superseded and non-session baskets never
    # qualify. A signal date that already has a review from another snapshot
    # counts as reviewed: its newer basket can never be reviewed.
    candidates = [
        (signal_date, newest.snapshot_id)
        for signal_date, newest in _newest_snapshot_by_date(rows).items()
        if newest.has_picks
        and is_trading_session(signal_date)
        and next_trading_session(signal_date) < routine_date
    ]
    if candidates:
        signal_date, snapshot_id = max(candidates)
        if snapshot_id not in reviewed and signal_date not in reviewed_dates:
            warnings.append(
                f"the latest reviewable basket (snapshot {snapshot_id}, signal date "
                f"{signal_date.isoformat()}, target trade date "
                f"{next_trading_session(signal_date).isoformat()}) has no review; "
                "run `python -m stock_expert coverage` for the full gap list."
            )
    return warnings
