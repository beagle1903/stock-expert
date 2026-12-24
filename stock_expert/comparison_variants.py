"""Outcome bookkeeping for reporting-only comparison variants (#65).

Pure functions over review-owned ``candidate_outcomes`` rows. Nothing here ranks,
reads the database, or feeds selection. A pick without a stored outcome is always
reported as missing: it is never a loss and never silently dropped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from stock_expert.constants import MIN_DAILY_WIN_RETURN
from stock_expert.models import PickRow

# Why a variant pick has no stored outcome.
MISSING_NO_REVIEW = "no_persisted_review"
MISSING_OUTSIDE_STORED = "outside_stored_candidates"
MISSING_NO_OUTCOME = "no_stored_outcome"


@dataclass(frozen=True)
class ReviewedSession:
    """One persisted review: its exact signal snapshot and stored candidate outcomes."""

    review_run_id: int
    signal_date: str
    review_date: str
    signal_snapshot_id: int | None
    rows: tuple[dict[str, object], ...]
    published_pick_count: int = 0

    @property
    def outcomes(self) -> dict[str, dict[str, object]]:
        return {str(row["ticker"]): row for row in self.rows}

    @property
    def deepest_rank(self) -> int:
        return max(int(row["candidate_rank"]) for row in self.rows)

    @property
    def pick_count(self) -> int:
        """Basket size: the published basket, or the stored selection flags when larger.

        The published count keeps picks that never got a review price, which have no
        outcome row. Score-ranked picks are the top ranks, so the deepest selected
        rank covers reviews whose basket is no longer stored.
        """
        score_ranks = [int(row["candidate_rank"]) for row in self.rows if row["selected_score_ranked"]]
        return max(self.published_pick_count, sum(1 for row in self.rows if row["selected_bucketed"]), *score_ranks)


def reviewed_sessions(
    rows: Iterable[object],
    published_pick_counts: Mapping[int, int] | None = None,
) -> list[ReviewedSession]:
    """Group stored outcome rows by owning review, oldest review first."""
    counts = published_pick_counts or {}
    grouped: dict[int, list[dict[str, object]]] = {}
    for row in rows:
        item = dict(row)  # sqlite3.Row or mapping
        if item.get("review_run_id") is None:
            continue
        grouped.setdefault(int(item["review_run_id"]), []).append(item)
    sessions = [
        ReviewedSession(
            review_run_id=owner,
            signal_date=str(items[0]["signal_date"]),
            review_date=str(items[0]["review_date"]),
            signal_snapshot_id=(
                int(items[0]["signal_snapshot_id"]) if items[0].get("signal_snapshot_id") is not None else None
            ),
            rows=tuple(items),
            published_pick_count=counts.get(items[0].get("signal_snapshot_id"), 0),
        )
        for owner, items in grouped.items()
    ]
    return sorted(sessions, key=lambda session: (session.review_date, session.review_run_id))


def replay_matches(session: ReviewedSession, ranked: Sequence[PickRow]) -> bool:
    """Whether today's operational scoring reproduces every stored rank and score."""
    replayed = {pick.ticker: (rank, pick.score) for rank, pick in enumerate(ranked, start=1)}
    return all(
        replayed.get(str(row["ticker"])) == (int(row["candidate_rank"]), float(row["score"]))
        for row in session.rows
    )


def basket_entries(
    picks: Sequence[PickRow],
    operational_ranks: Mapping[str, int],
    session: ReviewedSession | None,
) -> list[dict[str, object]]:
    """Variant picks with their stored outcome, or the reason there is none."""
    outcomes = session.outcomes if session is not None else {}
    entries: list[dict[str, object]] = []
    for pick in picks:
        outcome = outcomes.get(pick.ticker)
        rank = operational_ranks.get(pick.ticker)
        missing = None
        if session is None:
            missing = MISSING_NO_REVIEW
        elif outcome is None:
            outside = rank is not None and rank > session.deepest_rank
            missing = MISSING_OUTSIDE_STORED if outside else MISSING_NO_OUTCOME
        return_pct = float(outcome["return_pct"]) if outcome is not None else None
        entries.append(
            {
                "ticker": pick.ticker,
                "score": pick.score,
                "operational_rank": rank,
                "selection_bucket": pick.selection_bucket,
                "return": return_pct,
                "won": return_pct >= MIN_DAILY_WIN_RETURN if return_pct is not None else None,
                "missing_outcome": missing,
            }
        )
    return entries


def outcome_stats(session_count: int, returns: Sequence[float | None]) -> dict[str, object]:
    """Win rate and average return over stored outcomes only; None marks a missing one."""
    known = [value for value in returns if value is not None]
    wins = sum(1 for value in known if value >= MIN_DAILY_WIN_RETURN)
    return {
        "sessions": session_count,
        "picks": len(returns),
        "evaluated_picks": len(known),
        "missing_outcomes": len(returns) - len(known),
        "outcome_coverage": round(len(known) / len(returns), 4) if returns else None,
        "wins": wins,
        "win_rate": round(wins / len(known), 4) if known else None,
        "avg_return": round(sum(known) / len(known), 4) if known else None,
    }


def stored_selection_stats(sessions: Sequence[ReviewedSession], flag: str) -> dict[str, object]:
    """The same stats for a stored operational basket, as the reference row.

    Picks without a review price have no stored row, so they are counted from the
    session's basket size instead of disappearing.
    """
    returns: list[float | None] = []
    for session in sessions:
        stored: list[float | None] = [float(row["return_pct"]) for row in session.rows if row[flag]]
        returns.extend(stored)
        returns.extend([None] * (session.pick_count - len(stored)))
    return outcome_stats(len(sessions), returns)
