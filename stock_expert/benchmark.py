"""Equal-weight universe benchmark for reviews (GitHub issue #42).

Every persisted review stores, once, the equal-weight mean and median of every
stock's stored return on the review date (the same review-date operational
snapshot and the same open-to-close formula the picks use) plus the universe
size. Excess return is the picks' average return minus the universe mean.

The guardrail is a flag only: it never changes picks, ranking, baskets, or the
operational strategy.
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Iterable

# Rolling guardrail for the promoted bucketed strategy: the mean excess return
# per session over the latest GUARDRAIL_SESSION_TARGET captured bucketed review
# sessions must stay at or above GUARDRAIL_MIN_MEAN_EXCESS. Below it the
# guardrail flags; with fewer sessions it reports insufficient data.
GUARDRAIL_SESSION_TARGET = 20
GUARDRAIL_MIN_MEAN_EXCESS = 0.0
BUCKETED_STRATEGY_VERSION_SUFFIX = ":bucketed"


@dataclass(frozen=True)
class UniverseBenchmark:
    universe_size: int
    mean_return: float
    median_return: float


def universe_benchmark(prices: Iterable[object]) -> UniverseBenchmark | None:
    """Equal-weight mean/median of (close - open) / open over priced rows."""
    returns: list[float] = []
    for bar in prices:
        open_price = _value(bar, "open_price")
        close_price = _value(bar, "close_price")
        if open_price is None or close_price is None or float(open_price) <= 0:
            continue
        returns.append((float(close_price) - float(open_price)) / float(open_price))
    if not returns:
        return None
    return UniverseBenchmark(
        universe_size=len(returns),
        mean_return=round(sum(returns) / len(returns), 6),
        median_return=round(float(median(returns)), 6),
    )


def _value(bar: object, key: str) -> object:
    if isinstance(bar, dict):
        return bar.get(key)
    try:
        return bar[key]  # sqlite3.Row
    except (TypeError, KeyError, IndexError):
        return getattr(bar, key, None)


def is_bucketed_strategy_version(strategy_version: object) -> bool:
    return str(strategy_version or "").endswith(BUCKETED_STRATEGY_VERSION_SUFFIX)


def benchmark_session(row: object) -> dict[str, object]:
    """One review's picks vs universe from stored columns (see
    ``review_benchmark_rows_conn``); ``not_captured`` when no benchmark row."""
    picks_return = float(_value(row, "avg_return") or 0.0)
    mean = _value(row, "universe_mean_return")
    captured = mean is not None
    snapshot_id = _value(row, "review_snapshot_id")
    return {
        "reviewId": int(_value(row, "review_run_id")),
        "signalDate": str(_value(row, "as_of_date")),
        "reviewDate": str(_value(row, "review_date")),
        "strategyVersion": str(_value(row, "strategy_version") or ""),
        "status": "captured" if captured else "not_captured",
        "picksReturn": round(picks_return, 6),
        "universeMeanReturn": float(mean) if captured else None,
        "universeMedianReturn": float(_value(row, "universe_median_return")) if captured else None,
        "universeSize": int(_value(row, "universe_size")) if captured else None,
        "reviewSnapshotId": int(snapshot_id) if captured and snapshot_id is not None else None,
        "excessReturn": round(picks_return - float(mean), 6) if captured else None,
    }


def benchmark_window_summary(sessions: list[dict[str, object]]) -> dict[str, object]:
    """Window totals over captured sessions only; not_captured stay visible."""
    captured = [item for item in sessions if item["status"] == "captured"]
    picks_growth = 1.0
    universe_growth = 1.0
    for item in captured:
        picks_growth *= 1.0 + float(item["picksReturn"])
        universe_growth *= 1.0 + float(item["universeMeanReturn"])
    if not captured:
        status = "not_captured"
    elif len(captured) == len(sessions):
        status = "captured"
    else:
        status = "partial"
    return {
        "status": status,
        "capturedSessionCount": len(captured),
        "notCapturedSessionCount": len(sessions) - len(captured),
        "picksCompoundedReturn": round(picks_growth - 1.0, 6) if captured else None,
        "universeCompoundedReturn": round(universe_growth - 1.0, 6) if captured else None,
        "meanExcessReturn": (
            round(sum(float(item["excessReturn"]) for item in captured) / len(captured), 6)
            if captured
            else None
        ),
        "sessionsBeatingUniverse": sum(1 for item in captured if float(item["excessReturn"]) > 0),
        "sessions": sessions,
    }


def evaluate_universe_guardrail(
    sessions: list[dict[str, object]],
    pilot_status: str | None,
) -> dict[str, object]:
    """Rolling guardrail over captured sessions in chronological order.

    Each session needs ``reviewDate``, ``strategyVersion``, and
    ``excessReturn`` (None when the benchmark was not captured). Only captured
    bucketed sessions count. Status is ``not_applicable`` unless the pilot is
    promoted, ``insufficient_data`` below the session target, else ``pass`` or
    ``flag``. Never switches strategy.
    """
    eligible = [
        session
        for session in sessions
        if session.get("excessReturn") is not None
        and is_bucketed_strategy_version(session.get("strategyVersion"))
    ]
    recent = eligible[-GUARDRAIL_SESSION_TARGET:]
    mean_excess = (
        round(sum(float(item["excessReturn"]) for item in recent) / len(recent), 6) if recent else None
    )
    if pilot_status != "promoted":
        status = "not_applicable"
    elif len(recent) < GUARDRAIL_SESSION_TARGET:
        status = "insufficient_data"
    elif mean_excess is not None and mean_excess < GUARDRAIL_MIN_MEAN_EXCESS:
        status = "flag"
    else:
        status = "pass"
    return {
        "status": status,
        "pilotStatus": pilot_status or "not_started",
        "sessionTarget": GUARDRAIL_SESSION_TARGET,
        "minimumMeanExcessReturn": GUARDRAIL_MIN_MEAN_EXCESS,
        "sessionCount": len(recent),
        "meanExcessReturn": mean_excess,
        "sessionsBeatingUniverse": sum(1 for item in recent if float(item["excessReturn"]) > 0),
        "startReviewDate": str(recent[0]["reviewDate"]) if recent else None,
        "endReviewDate": str(recent[-1]["reviewDate"]) if recent else None,
    }


def guardrail_text(guardrail: dict[str, object]) -> str:
    status = guardrail["status"]
    target = guardrail["sessionTarget"]
    count = guardrail["sessionCount"]
    mean = guardrail["meanExcessReturn"]
    mean_text = "n/a" if mean is None else f"{float(mean) * 100:+.2f}%"
    if status == "not_applicable":
        return (
            f"not_applicable: pilot is {guardrail['pilotStatus']}; the guardrail watches the promoted "
            "bucketed strategy only. Flag only; never switches strategy."
        )
    if status == "insufficient_data":
        return (
            f"insufficient_data: {count}/{target} captured bucketed sessions "
            f"(mean excess vs universe {mean_text}). Flag only; never switches strategy."
        )
    verdict = "FLAG" if status == "flag" else "pass"
    return (
        f"{verdict}: {target}-session mean excess vs equal-weight universe {mean_text} "
        f"(threshold {float(guardrail['minimumMeanExcessReturn']) * 100:+.2f}%), "
        f"{guardrail['sessionsBeatingUniverse']}/{count} sessions beat the universe, "
        f"{guardrail['startReviewDate']} to {guardrail['endReviewDate']}. Flag only; never switches strategy."
    )
