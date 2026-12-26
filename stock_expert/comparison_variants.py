"""Outcome bookkeeping for reporting-only basket comparisons (#65, #93).

Pure functions over review-owned candidate outcome rows, including the deep rows
below rank 50 that reviews store since #98. Nothing here ranks,
reads the database, or feeds selection. A pick without a stored outcome is always
reported as missing: it is never a loss and never silently dropped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from stock_expert.constants import MIN_DAILY_WIN_RETURN, STORED_CANDIDATE_RANKS
from stock_expert.factor_evidence import mean_t_stat
from stock_expert.models import PickRow

# Why a variant pick has no stored outcome. "Outside" is a rank below the last stored
# one, in a review without deep outcomes.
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
    def has_deep_outcomes(self) -> bool:
        """Whether the review stored outcomes below the top ranks (#98)."""
        return self.deepest_rank > STORED_CANDIDATE_RANKS

    @property
    def pick_count(self) -> int:
        """Basket size: the published basket, or the stored selection flags when larger.

        The published count keeps picks that never got a review price, which have no
        outcome row. Score-ranked picks are the top ranks, so the deepest selected
        rank covers reviews whose basket is no longer stored.
        """
        score_ranks = [int(row["candidate_rank"]) for row in self.rows if row["selected_score_ranked"]]
        return max(self.published_pick_count, sum(1 for row in self.rows if row["selected_bucketed"]), *score_ranks)


@dataclass(frozen=True)
class ReviewedBasket:
    """One persisted review and its published basket, whether or not it can be rebuilt."""

    review_run_id: int
    signal_date: str
    review_date: str
    signal_snapshot_id: int | None
    pick_count: int
    buckets: Mapping[str, str]
    returns: Mapping[str, float]
    changed_after_review: bool = False

    @property
    def strategy(self) -> str:
        return basket_strategy(self.buckets.values())


def basket_strategy(selection_buckets: Iterable[str]) -> str:
    return "score_ranked" if set(selection_buckets) <= {"score_ranked"} else "bucketed"


def reviewed_baskets(rows: Iterable[object]) -> list[ReviewedBasket]:
    """Group ``get_reviewed_basket_rows`` by review, keeping their order."""
    grouped: dict[int, list[dict[str, object]]] = {}
    for row in rows:
        item = dict(row)
        grouped.setdefault(int(item["review_run_id"]), []).append(item)
    baskets = []
    for owner, items in grouped.items():
        first = items[0]
        buckets = {str(item["ticker"]): str(item["selection_bucket"]) for item in items if item["ticker"] is not None}
        returns = {str(item["ticker"]): float(item["return_pct"]) for item in items if item["return_pct"] is not None}
        # Pre-pilot baskets can be republished after review. Then a reviewed pick is no longer
        # stored, or a stored pick had a price at review time but no result.
        changed = bool(buckets) and (
            len(returns) != int(first["result_count"])
            or any(item["return_pct"] is None and item["priced_at_review"] for item in items)
        )
        baskets.append(
            ReviewedBasket(
                review_run_id=owner,
                signal_date=str(first["signal_date"]),
                review_date=str(first["review_date"]),
                signal_snapshot_id=int(first["signal_snapshot_id"]) if first["signal_snapshot_id"] is not None else None,
                # The published count keeps picks that never got a review price.
                pick_count=len(buckets) if buckets and not changed else int(first["pick_count"]),
                buckets=buckets,
                returns=returns,
                changed_after_review=changed,
            )
        )
    return baskets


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
    """Whether today's operational scoring reproduces every stored rank and score, deep ones included."""
    replayed = {pick.ticker: (rank, pick.score) for rank, pick in enumerate(ranked, start=1)}
    return all(
        replayed.get(str(row["ticker"])) == (int(row["candidate_rank"]), float(row["score"]))
        for row in session.rows
    )


def basket_entries(
    picks: Sequence[PickRow],
    operational_ranks: Mapping[str, int],
    session: ReviewedSession | None,
    published_returns: Mapping[str, float] | None = None,
) -> list[dict[str, object]]:
    """Variant picks with their stored outcome, or the reason there is none.

    ``published_returns`` are the review's own pick results; they also cover published
    picks ranked below the stored candidates of a review without deep outcomes.
    """
    published = published_returns or {}
    outcomes = session.outcomes if session is not None else {}
    entries: list[dict[str, object]] = []
    for pick in picks:
        outcome = outcomes.get(pick.ticker)
        rank = operational_ranks.get(pick.ticker)
        missing = None
        if session is None:
            missing = MISSING_NO_REVIEW
        elif outcome is None and pick.ticker not in published:
            # A deep review covers every rank, so a gap there is a missing price.
            outside = rank is not None and rank > session.deepest_rank and not session.has_deep_outcomes
            missing = MISSING_OUTSIDE_STORED if outside else MISSING_NO_OUTCOME
        return_pct = float(outcome["return_pct"]) if outcome is not None else published.get(pick.ticker)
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


def paired_basket_stats(
    pairs: Sequence[tuple[Sequence[Mapping[str, object]], Sequence[Mapping[str, object]]]],
) -> dict[str, object]:
    """Session-level comparison of (base, alternative) baskets built for the same sessions.

    Every basket must be fully scored; callers report incomplete sessions separately.
    Each session counts once whatever its basket size.
    """

    def basket_mean(entries: Sequence[Mapping[str, object]]) -> float:
        return sum(float(entry["return"]) for entry in entries) / len(entries)

    def side(baskets: Sequence[Sequence[Mapping[str, object]]]) -> dict[str, object]:
        returns = [float(entry["return"]) for entries in baskets for entry in entries]
        wins = sum(1 for value in returns if value >= MIN_DAILY_WIN_RETURN)
        means = [basket_mean(entries) for entries in baskets]
        return {
            "picks": len(returns),
            "wins": wins,
            "win_rate": round(wins / len(returns), 4) if returns else None,
            "avg_session_return": round(sum(means) / len(means), 4) if means else None,
        }

    # Rounded per session so equal baskets are ties, not float noise.
    differences = [round(basket_mean(alternative) - basket_mean(base), 6) for base, alternative in pairs]
    mean, t_stat = mean_t_stat(differences)
    return {
        "sessions": len(pairs),
        "base": side([base for base, _ in pairs]),
        "alternative": side([alternative for _, alternative in pairs]),
        "alternative_better": sum(1 for value in differences if value > 0),
        "base_better": sum(1 for value in differences if value < 0),
        "ties": sum(1 for value in differences if value == 0),
        "mean_difference": round(mean, 4) if mean is not None else None,
        "t_stat": round(t_stat, 2) if t_stat is not None else None,
    }
