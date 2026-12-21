"""Descriptive factor evidence over review-owned candidate outcomes (#43).

Everything here is a pure function of persisted ``candidate_outcomes`` rows.
It never invokes ranking, reads no prices, and uses only the signal-date field
values and the already-reviewed next-session ``return_pct`` of each row, so
no future data can enter. The output is descriptive evidence, not a forecast.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from stock_expert.constants import MIN_DAILY_WIN_RETURN

FACTOR_FIELDS = (
    "score",
    "momentum",
    "volume",
    "technical",
    "quality",
    "fundamental",
    "setup_penalty",
)
FACTOR_RANK_BANDS = (("1-3", 1, 3), ("4-5", 4, 5), ("6-10", 6, 10), ("11-20", 11, 20), ("21-50", 21, 50))
FACTOR_MIN_SESSION_CANDIDATES = 10
FACTOR_HIT_RATE_TOP_N = 5

# Adaptive top 3 minimum-evidence rule (docs/context/decisions.md, #43).
TOP_THREE_MIN_COMPLETE_SESSIONS = 10
TOP_THREE_MIN_AHEAD_SHARE = 0.6
TOP_THREE_MIN_MEAN_EDGE = 0.005


def _owned_sessions(rows: Iterable[object]) -> dict[object, list[dict[str, object]]]:
    """Group rows by owning review; rows without a review owner are ignored."""
    sessions: dict[object, list[dict[str, object]]] = {}
    for row in rows:
        item = dict(row)  # sqlite3.Row or mapping
        owner = item.get("review_run_id")
        if owner is None:
            continue
        sessions.setdefault(owner, []).append(item)
    return sessions


def _average_ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    position = 0
    while position < len(order):
        end = position
        while end + 1 < len(order) and values[order[end + 1]] == values[order[position]]:
            end += 1
        average = (position + end) / 2 + 1
        for index in order[position : end + 1]:
            ranks[index] = average
        position = end + 1
    return ranks


def spearman_ic(values: list[float], returns: list[float]) -> float | None:
    """Spearman rank correlation with average ranks for ties; None when undefined."""
    if len(values) != len(returns) or len(values) < 2:
        return None
    x = _average_ranks(values)
    y = _average_ranks(returns)
    mean_x = sum(x) / len(x)
    mean_y = sum(y) / len(y)
    cov = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y))
    var_x = sum((a - mean_x) ** 2 for a in x)
    var_y = sum((b - mean_y) ** 2 for b in y)
    if var_x == 0 or var_y == 0:
        return None
    return cov / math.sqrt(var_x * var_y)


def mean_t_stat(values: list[float]) -> tuple[float | None, float | None]:
    """Mean and one-sample t-stat (mean / (sample sd / sqrt(n))); t is None if undefined."""
    if not values:
        return None, None
    mean = sum(values) / len(values)
    if len(values) < 2:
        return mean, None
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    if variance == 0:
        return mean, None
    return mean, mean / math.sqrt(variance / len(values))


def rank_band(rank: int) -> str | None:
    for label, low, high in FACTOR_RANK_BANDS:
        if low <= rank <= high:
            return label
    return None


def _field_order(session: list[dict[str, object]], field: str) -> list[dict[str, object]]:
    # Rank 1 = highest field value; ties fall back to the stored candidate rank, then ticker.
    return sorted(
        session,
        key=lambda row: (-float(row[field]), int(row["candidate_rank"]), str(row.get("ticker", ""))),
    )


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def factor_evidence(
    rows: Iterable[object],
    min_candidates: int = FACTOR_MIN_SESSION_CANDIDATES,
) -> dict[str, object]:
    sessions = _owned_sessions(rows)
    eligible = [session for session in sessions.values() if len(session) >= min_candidates]
    all_returns = [float(row["return_pct"]) for session in eligible for row in session]
    base_wins = sum(1 for value in all_returns if value >= MIN_DAILY_WIN_RETURN)
    fields = []
    for field in FACTOR_FIELDS:
        ics: list[float] = []
        hits = 0
        hit_total = 0
        band_returns: dict[str, list[float]] = {label: [] for label, _, _ in FACTOR_RANK_BANDS}
        for session in eligible:
            ic = spearman_ic(
                [float(row[field]) for row in session],
                [float(row["return_pct"]) for row in session],
            )
            if ic is not None:
                ics.append(ic)
            ordered = _field_order(session, field)
            for position, row in enumerate(ordered, start=1):
                value = float(row["return_pct"])
                if position <= FACTOR_HIT_RATE_TOP_N:
                    hit_total += 1
                    hits += 1 if value >= MIN_DAILY_WIN_RETURN else 0
                label = rank_band(position)
                if label is not None:
                    band_returns[label].append(value)
        mean_ic, t_stat = mean_t_stat(ics)
        fields.append(
            {
                "field": field,
                "icSessionCount": len(ics),
                "meanRankIc": _round(mean_ic),
                "tStat": _round(t_stat, 2),
                "positiveIcShare": _round(sum(1 for ic in ics if ic > 0) / len(ics)) if ics else None,
                "topHitRate": _round(hits / hit_total) if hit_total else None,
                "topHitCount": hit_total,
                "rankBands": [
                    {
                        "band": label,
                        "count": len(band_returns[label]),
                        "avgReturn": _round(sum(band_returns[label]) / len(band_returns[label]))
                        if band_returns[label]
                        else None,
                    }
                    for label, _, _ in FACTOR_RANK_BANDS
                ],
            }
        )
    return {
        "status": "available" if eligible else "unavailable",
        "sessionCount": len(eligible),
        "skippedSessionCount": len(sessions) - len(eligible),
        "minimumCandidatesPerSession": min_candidates,
        "candidateCount": len(all_returns),
        "hitRateTopN": FACTOR_HIT_RATE_TOP_N,
        "baseWinRate": _round(base_wins / len(all_returns)) if all_returns else None,
        "fields": fields,
        "note": (
            "Descriptive evidence over reviewed top-50 candidates, not a forecast. Rank IC is the "
            "per-session Spearman correlation between the signal-date field and the next-session "
            "return; bands and the hit rate rank each session by the field (1 = highest value). "
            "Seven fields are tested at once, so a single t-stat near 2 may be chance."
        ),
    }


def top_three_evidence_gate(rows: Iterable[object]) -> dict[str, object]:
    """Minimum-evidence rule that adaptive top 3 must pass before it can apply.

    A complete session has stored outcomes for candidate ranks 1-5. Over complete
    sessions, the per-session edge is mean(top 3) - mean(top 5). The gate passes
    only with enough sessions, a stable edge (top 3 ahead in enough sessions) and
    a large enough mean edge.
    """
    edges: list[float] = []
    for session in _owned_sessions(rows).values():
        by_rank: dict[int, float] = {}
        for row in session:
            by_rank[int(row["candidate_rank"])] = float(row["return_pct"])
        if not all(rank in by_rank for rank in range(1, 6)):
            continue
        top_three = sum(by_rank[rank] for rank in range(1, 4)) / 3
        top_five = sum(by_rank[rank] for rank in range(1, 6)) / 5
        # Rounded per session so a tie (e.g. five equal returns) is not counted ahead on float noise.
        edges.append(round(top_three - top_five, 6))
    ahead = sum(1 for edge in edges if edge > 0)
    # Rounded before comparison so a threshold hit exactly is not lost to float noise.
    ahead_share = round(ahead / len(edges), 6) if edges else 0.0
    mean_edge = round(sum(edges) / len(edges), 6) if edges else 0.0
    if len(edges) < TOP_THREE_MIN_COMPLETE_SESSIONS:
        reason = "insufficient_sessions"
    elif ahead_share < TOP_THREE_MIN_AHEAD_SHARE:
        reason = "unstable_edge"
    elif mean_edge < TOP_THREE_MIN_MEAN_EDGE:
        reason = "small_edge"
    else:
        reason = "passed"
    return {
        "passed": reason == "passed",
        "reason": reason,
        "complete_session_count": len(edges),
        "top_3_ahead_sessions": ahead,
        "top_3_ahead_share": round(ahead_share, 4),
        "mean_top_3_edge": round(mean_edge, 4),
        "min_complete_sessions": TOP_THREE_MIN_COMPLETE_SESSIONS,
        "min_ahead_share": TOP_THREE_MIN_AHEAD_SHARE,
        "min_mean_edge": TOP_THREE_MIN_MEAN_EDGE,
    }

