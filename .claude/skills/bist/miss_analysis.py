"""Print one stored review's missed movers as JSON for the /bist miss analysis (#118).

Read-only: figures are stored rows, nothing is written. Only `qualified_buckets`
is derived, by running a miss's stored signals through the active bucket rule.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from stock_expert.config import Settings, get_settings  # noqa: E402
from stock_expert.constants import MIN_DAILY_WIN_RETURN, STRATEGY_FAMILY_QUANT  # noqa: E402
from stock_expert.models import PickRow  # noqa: E402
from stock_expert.services import BucketSlots, _select_bucketed_picks  # noqa: E402
from stock_expert.trading_calendar import is_trading_session  # noqa: E402

RECENT_REVIEWS = 10

# One open slot each, so a lone candidate lands in that bucket only if it passes its gate.
BUCKET_PROBES = {
    "core_momentum": BucketSlots(core_momentum=1, breakout_technical=0, coverage_recovery=0),
    "breakout_technical": BucketSlots(core_momentum=0, breakout_technical=1, coverage_recovery=0),
    "coverage_recovery": BucketSlots(core_momentum=0, breakout_technical=0, coverage_recovery=1),
}

# The settings that decide what is selected and how a miss is classified.
THRESHOLD_FIELDS = (
    "default_pick_count",
    "near_cutoff_max_rank",
    "limit_up_like_return_pct",
    "setup_penalized_limit_up_min_penalty",
    "setup_penalized_limit_up_min_rank",
    "same_day_chase_threshold_pct",
    "same_day_chase_penalty_per_pct",
    "max_same_day_chase_penalty",
    "fade_then_rechase_penalty",
    "fade_then_rechase_breadth_extra",
    "max_abs_momentum",
    "low_liquidity_threshold",
    "missed_top_mover_limit",
    "near_cutoff_missed_mover_slots",
)


def open_read_only(db_path: Path) -> sqlite3.Connection:
    # as_uri() escapes characters such as '#', and mode=ro never creates the file.
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _review_status(captured: Any, mover_count: int) -> str:
    if not captured:
        return "not_captured"
    return "captured" if mover_count else "no_missed_movers"


def _missed_movers(conn: sqlite3.Connection, review_run_id: int, largest_limit: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT mover_order, ticker, classification, reason, close_change_return AS return_pct,
               candidate_rank, selection_note, momentum, volume, technical, liquidity,
               setup_penalty, net_adjustment
        FROM review_missed_mover_results
        WHERE review_run_id = ?
        ORDER BY mover_order
        """,
        (review_run_id,),
    )
    # Rows after the largest movers are the reserved near-cutoff winners.
    return [{**dict(row), "reserved_slot": row["mover_order"] > largest_limit} for row in rows]


def _qualified_buckets(mover: dict[str, Any], signal_date: date) -> list[str] | None:
    """Buckets whose active gate the stored signals pass; None without stored signals."""
    signals = {name: mover[name] for name in ("momentum", "volume", "technical", "liquidity", "setup_penalty")}
    if None in signals.values():
        return None
    pick = PickRow(date=signal_date, ticker=mover["ticker"], score=0.0, risk="", **signals)
    return [
        bucket
        for bucket, slots in BUCKET_PROBES.items()
        if _select_bucketed_picks([pick], {}, 1, slots)[0].selection_bucket == bucket
    ]


def _pattern_key(row: dict[str, Any]) -> tuple[Any, ...]:
    return row["classification"], row["reason"], row["selection_note"], row["reserved_slot"]


def _recent_misses(
    conn: sqlite3.Connection, review_date: str, movers: list[dict[str, Any]], largest_limit: int
) -> dict[str, Any]:
    reviews: list[dict[str, Any]] = []
    skipped: list[str] = []
    pattern_rows: Counter[tuple[Any, ...]] = Counter()
    pattern_reviews: Counter[tuple[Any, ...]] = Counter()
    ticker_dates: dict[str, list[str]] = {}
    for row in conn.execute(
        """
        SELECT id, as_of_date, review_date, avg_return, pick_count, wins, missed_movers_captured
        FROM review_runs
        WHERE review_date < ?
        ORDER BY review_date DESC, id DESC
        """,
        (review_date,),
    ):
        if len(reviews) == RECENT_REVIEWS:
            break
        # A weekend or holiday review measures the signal day's own close.
        if not is_trading_session(date.fromisoformat(row["review_date"])):
            skipped.append(row["review_date"])
            continue
        captured = bool(row["missed_movers_captured"])
        misses = _missed_movers(conn, row["id"], largest_limit) if captured else []
        reviews.append(
            {
                "review_run_id": row["id"],
                "signal_date": row["as_of_date"],
                "review_date": row["review_date"],
                "avg_return": row["avg_return"],
                "wins": row["wins"],
                "pick_count": row["pick_count"],
                "status": _review_status(captured, len(misses)),
                "actionable": sum(m["classification"] == "actionable" for m in misses) if captured else None,
                "non_actionable": sum(m["classification"] != "actionable" for m in misses) if captured else None,
                "reserved_rows": sum(m["reserved_slot"] for m in misses) if captured else None,
            }
        )
        pattern_rows.update(_pattern_key(m) for m in misses)
        pattern_reviews.update({_pattern_key(m) for m in misses})
        for miss in misses:
            ticker_dates.setdefault(miss["ticker"], []).append(row["review_date"])

    current = Counter(_pattern_key(m) for m in movers)
    return {
        "reviews": reviews,
        "captured_reviews": sum(row["status"] != "not_captured" for row in reviews),
        "skipped_non_session_review_dates": skipped,
        "patterns": [
            {
                "classification": key[0],
                "reason": key[1],
                "selection_note": key[2],
                "reserved_slot": key[3],
                "this_review_rows": count,
                "recent_rows": pattern_rows[key],
                "recent_reviews": pattern_reviews[key],
            }
            for key, count in current.most_common()
        ],
        "repeated_tickers": [
            {"ticker": m["ticker"], "review_dates": ticker_dates[m["ticker"]]}
            for m in movers
            if m["ticker"] in ticker_dates
        ],
    }


def miss_analysis(settings: Settings, review_run_id: int) -> dict[str, Any]:
    with closing(open_read_only(settings.db_path)) as conn:
        review = conn.execute("SELECT * FROM review_runs WHERE id = ?", (review_run_id,)).fetchone()
        if review is None:
            raise LookupError(f"review_run_id {review_run_id} is not stored in {settings.db_path}")
        picks = conn.execute(
            """
            SELECT ticker, return_pct, won
            FROM review_pick_results
            WHERE review_run_id = ?
            ORDER BY return_pct DESC, ticker
            """,
            (review_run_id,),
        ).fetchall()
        basket = {
            row["ticker"]: row["selection_bucket"]
            for row in conn.execute(
                "SELECT ticker, selection_bucket FROM picks"
                " WHERE snapshot_id = ? AND strategy_family = ? ORDER BY ticker",
                (review["signal_snapshot_id"], STRATEGY_FAMILY_QUANT),
            )
        }
        captured = bool(review["missed_movers_captured"])
        limit = settings.missed_top_mover_limit
        movers = _missed_movers(conn, review_run_id, limit) if captured else []
        basket_size = len(basket) or review["pick_count"]
        bucketed = str(review["strategy_version"]).endswith(":bucketed")
        signal_date = date.fromisoformat(review["as_of_date"])
        for mover in movers:
            mover["qualified_buckets"] = _qualified_buckets(mover, signal_date) if bucketed else None
            rank = mover["candidate_rank"]
            mover["inside_basket_size"] = rank is not None and rank <= basket_size
        reviewed = {row["ticker"] for row in picks}
        return {
            "database": str(settings.db_path),
            "review": {
                "review_run_id": review["id"],
                "signal_date": review["as_of_date"],
                "review_date": review["review_date"],
                "strategy_version": review["strategy_version"],
                "avg_return": review["avg_return"],
                "wins": review["wins"],
                "pick_count": review["pick_count"],
                "basket_size": basket_size,
            },
            "status": _review_status(captured, len(movers)),
            "thresholds": {
                **{name: getattr(settings, name) for name in THRESHOLD_FIELDS},
                "min_daily_win_return": MIN_DAILY_WIN_RETURN,
            },
            "reviewed_picks": [
                {
                    "ticker": row["ticker"],
                    "return_pct": round(row["return_pct"], 4),
                    "won": bool(row["won"]),
                    "selection_bucket": basket.get(row["ticker"]),
                }
                for row in picks
            ],
            "picks_without_result": [ticker for ticker in basket if ticker not in reviewed],
            "missed": {
                "actionable": [m for m in movers if m["classification"] == "actionable"],
                "non_actionable": [m for m in movers if m["classification"] != "actionable"],
            },
            "recent": _recent_misses(conn, review["review_date"], movers, limit),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review_run_id", type=int, help="The review_run_id that routine printed")
    args = parser.parse_args(argv)
    try:
        report = miss_analysis(get_settings(), args.review_run_id)
    except (sqlite3.Error, LookupError) as error:
        print(f"failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
