from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
import threading
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from stock_expert.benchmark import benchmark_session, benchmark_window_summary, evaluate_universe_guardrail
from stock_expert.config import Settings, get_settings
from stock_expert.constants import MIN_DAILY_WIN_RETURN
from stock_expert.daily_csv import inspect_market_date_file, market_date_consensus_problem, market_date_problem
from stock_expert.database import (
    OPERATIONAL_SNAPSHOT_SQL,
    MAX_SNAPSHOT_MAPPING_FAILURES,
    connect,
    get_latest_snapshot_id,
    get_prices_for_date,
    get_review_run,
    get_signal_window_coverage,
    init_db,
    load_session_coverage_inputs,
    review_benchmark_rows_conn,
)
from stock_expert.factor_evidence import factor_evidence
from stock_expert.open_close import open_close_summary, pick_open_close
from stock_expert.llm_pilot_api import (
    LlmPilotNotFound,
    load_llm_pilot,
    load_llm_run,
    parse_run_id,
)
from stock_expert.pilot import (
    PILOT_MIN_BUCKETED_WINS,
    PILOT_NAME,
    PILOT_PROMOTION_EDGE,
    PILOT_ROLLBACK_EDGE,
    PILOT_SESSION_TARGET,
    evaluate_pilot_sessions,
    operational_strategy,
)
from stock_expert.services import (
    ReviewEvidenceConflict,
    adaptive_pick_exposure,
    check_review_evidence,
    market_context_for_dates,
    rank_candidates,
    rolling_candidate_diagnostics,
    session_coverage,
)
from stock_expert.session_coverage import missing_sessions_in_span, trading_sessions_between
from stock_expert.trading_calendar import (
    calendar_coverage_warnings,
    is_trading_session,
    next_trading_session,
    previous_trading_session,
)


REQUIRED_CSV_FILES = ("fiyat.csv", "performans.csv", "teknik.csv", "temel.csv")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
DEFAULT_UI_PORT = 5173
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
MAX_REQUEST_BYTES = 64 * 1024
_ROUTINE_LOCK = threading.Lock()
STRATEGY_EVIDENCE_WINDOWS = {5, 10, 20}


class RoutineRequestError(Exception):
    def __init__(self, message: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST) -> None:
        super().__init__(message)
        self.status = status


def _signal_window_payload(settings: Settings, snapshot_id: int | None) -> dict[str, Any]:
    """Signal-window coverage stored with a basket publication; never recomputed on read."""
    stored = get_signal_window_coverage(settings, int(snapshot_id)) if snapshot_id is not None else None
    if stored is None:
        return {
            "status": "not_captured",
            "windowBars": None,
            "windowStart": None,
            "windowEnd": None,
            "missingSessions": [],
            "nonSessionDates": [],
            "affectedComponents": [],
        }
    return {
        "status": str(stored["status"]),
        "windowBars": int(stored["window_bars"]),
        "windowStart": str(stored["window_start"]),
        "windowEnd": str(stored["window_end"]),
        "missingSessions": [str(day) for day in stored["missing_sessions"]],
        "nonSessionDates": [str(day) for day in stored["non_session_dates"]],
        "affectedComponents": [str(component) for component in stored["affected_components"]],
    }


def _serialize_missed_mover(row: Any) -> dict[str, Any]:
    has_ranked_signals = row["momentum"] is not None
    return {
        "ticker": str(row["ticker"]),
        "returnPct": float(row["close_change_return"]),
        "classification": str(row["classification"]),
        "reason": str(row["reason"]),
        "attribution": {
            "dataStatus": str(row["data_status"]),
            "candidateRank": int(row["candidate_rank"]) if row["candidate_rank"] is not None else None,
            "selectionNote": str(row["selection_note"]),
            "selectionBucket": str(row["selection_bucket"]) if row["selection_bucket"] is not None else None,
            "signals": {
                "momentum": float(row["momentum"]),
                "volume": float(row["volume"]),
                "technical": float(row["technical"]),
                "fundamental": float(row["fundamental"]),
                "quality": float(row["quality"]),
                "setupPenalty": float(row["setup_penalty"]),
                "maTrend": float(row["ma_trend"]),
                "liquidity": float(row["liquidity"]),
            } if has_ranked_signals else None,
            "adjustments": {
                "totalBoost": float(row["total_boost"]),
                "netAdjustment": float(row["net_adjustment"]),
            } if has_ranked_signals else None,
        },
    }


# Secondary Yahoo open-to-close columns (#50), LEFT JOINed as alias ``otc`` on the
# pick's own review date; NULL means not_captured. Display only.
_OPEN_CLOSE_COLUMNS = """
    otc.return_pct AS otc_return_pct, otc.open_price AS otc_open_price,
    otc.close_price AS otc_close_price, otc.source_label AS otc_source_label,
    otc.source_snapshot_id AS otc_source_snapshot_id
"""


def _pilot_open_close_by_arm(connection: Any, snapshot_ids: list[int]) -> dict[tuple[int, str], dict[str, Any]]:
    """Secondary open-to-close summary per bucketed-default pilot arm, over the
    arm's primary-priced picks. Never read by pilot decisions."""
    if not snapshot_ids:
        return {}
    placeholders = ",".join("?" for _ in snapshot_ids)
    grouped: dict[tuple[int, str], list[tuple[float, dict[str, Any]]]] = {}
    for row in connection.execute(
        f"""
        SELECT pilot.signal_snapshot_id, pilot.strategy, pilot.return_pct, {_OPEN_CLOSE_COLUMNS}
        FROM strategy_pilot_picks AS pilot
        LEFT JOIN open_close_returns AS otc
          ON otc.review_date = pilot.review_date AND otc.ticker = pilot.ticker
        WHERE pilot.pilot_name = ?
          AND pilot.signal_snapshot_id IN ({placeholders})
          AND pilot.return_pct IS NOT NULL
        ORDER BY pilot.signal_snapshot_id, pilot.strategy, pilot.selection_rank
        """,
        [PILOT_NAME, *snapshot_ids],
    ):
        primary = float(row["return_pct"])
        key = (int(row["signal_snapshot_id"]), str(row["strategy"]))
        grouped.setdefault(key, []).append((primary, pick_open_close(primary, row)))
    return {key: open_close_summary(items) for key, items in grouped.items()}


def _serialize_review(review: Any, outcomes: list[Any], missed_movers: list[Any]) -> dict[str, Any]:
    missed_movers_captured = bool(review["missed_movers_captured"])
    serialized_outcomes = [
        {
            "ticker": str(outcome["ticker"]),
            "returnPct": float(outcome["return_pct"]),
            "won": bool(outcome["won"]),
            "openToClose": pick_open_close(float(outcome["return_pct"]), outcome),
        }
        for outcome in outcomes
    ]
    return {
        "id": int(review["id"]),
        "signalDate": str(review["as_of_date"]),
        "reviewDate": str(review["review_date"]),
        "averageReturn": float(review["avg_return"]),
        "winRate": float(review["win_rate"]),
        "wins": int(review["wins"]),
        "pickCount": int(review["pick_count"]),
        "minimumWinReturn": MIN_DAILY_WIN_RETURN,
        "outcomes": serialized_outcomes,
        "openToClose": open_close_summary(
            (item["returnPct"], item["openToClose"]) for item in serialized_outcomes
        ),
        "missedMoversStatus": "captured" if missed_movers_captured else "not_captured",
        "missedMovers": [
            _serialize_missed_mover(row)
            for row in missed_movers
        ] if missed_movers_captured else [],
    }


def _load_review_by_id_connection(connection: Any, review_id: int) -> dict[str, Any] | None:
    review = connection.execute(
        """
        SELECT id, as_of_date, review_date, avg_return, win_rate, pick_count, wins,
               missed_movers_captured
        FROM review_runs
        WHERE id = ?
        """,
        (review_id,),
    ).fetchone()
    if review is None:
        return None
    outcomes = connection.execute(
        f"""
        SELECT result.ticker, result.return_pct, result.won, {_OPEN_CLOSE_COLUMNS}
        FROM review_pick_results AS result
        LEFT JOIN open_close_returns AS otc
          ON otc.review_date = ? AND otc.ticker = result.ticker
        WHERE result.review_run_id = ?
        ORDER BY result.score DESC, result.ticker
        """,
        (str(review["review_date"]), review_id),
    ).fetchall()
    missed_movers = connection.execute(
        """
        SELECT ticker, classification, reason, close_change_return, data_status,
               candidate_rank, selection_note, selection_bucket, momentum, volume,
               technical, fundamental, quality, setup_penalty, ma_trend, liquidity,
               total_boost, net_adjustment
        FROM review_missed_mover_results
        WHERE review_run_id = ?
        ORDER BY mover_order
        """,
        (review_id,),
    ).fetchall()
    return _serialize_review(review, outcomes, missed_movers)


_SNAPSHOT_QUALITY_COLUMNS = """
    id, snapshot_date, imported_at, source_label, source_dir, provenance_captured,
    rows_read, distinct_tickers, skipped_unmapped_count, skipped_malformed_count,
    ticker_coverage, decimal_separator, price_basis, source_files_json,
    market_date, skipped_stale_count, market_date_override
"""


def _unmapped_truncated(skipped_unmapped_count: int | None, stored_names: int) -> bool:
    skipped = int(skipped_unmapped_count or 0)
    return skipped > stored_names or stored_names > MAX_SNAPSHOT_MAPPING_FAILURES


def _serialize_snapshot_summary(row: Any, stored_failure_count: int) -> dict[str, Any]:
    captured = int(row["provenance_captured"] or 0) == 1
    return {
        "id": int(row["id"]),
        "snapshotDate": str(row["snapshot_date"]),
        "importedAt": str(row["imported_at"]),
        "source": str(row["source_label"]),
        "sourceDir": str(row["source_dir"]),
        "provenanceStatus": "captured" if captured else "not_captured",
        "publicationResult": "published",
        "rowsRead": int(row["rows_read"]) if captured and row["rows_read"] is not None else None,
        "distinctTickers": (
            int(row["distinct_tickers"]) if captured and row["distinct_tickers"] is not None else None
        ),
        "skippedUnmappedCount": (
            int(row["skipped_unmapped_count"])
            if captured and row["skipped_unmapped_count"] is not None
            else None
        ),
        "skippedMalformedCount": (
            int(row["skipped_malformed_count"])
            if captured and row["skipped_malformed_count"] is not None
            else None
        ),
        "tickerCoverage": (
            float(row["ticker_coverage"]) if captured and row["ticker_coverage"] is not None else None
        ),
        "unmappedTruncated": (
            _unmapped_truncated(row["skipped_unmapped_count"], stored_failure_count) if captured else False
        ),
        # NULL means not recorded (snapshots older than user_version 2), never 0 or False (#100).
        "marketDate": str(row["market_date"]) if row["market_date"] is not None else None,
        "skippedStaleCount": (
            int(row["skipped_stale_count"]) if row["skipped_stale_count"] is not None else None
        ),
        "marketDateOverride": (
            bool(row["market_date_override"]) if row["market_date_override"] is not None else None
        ),
    }


def _parse_source_files(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    parsed = json.loads(str(raw))
    if not isinstance(parsed, list):
        return None
    return [str(item) for item in parsed]


def _comparison_payload(selected: Any, prior: Any | None) -> dict[str, Any]:
    if prior is None:
        return {
            "status": "unavailable",
            "priorSnapshotId": None,
            "coverageRegression": False,
            "mappingFailureIncrease": False,
            "deltas": None,
        }
    prior_id = int(prior["id"])
    selected_captured = int(selected["provenance_captured"] or 0) == 1
    prior_captured = int(prior["provenance_captured"] or 0) == 1
    if not selected_captured or not prior_captured:
        return {
            "status": "not_captured",
            "priorSnapshotId": prior_id,
            "coverageRegression": False,
            "mappingFailureIncrease": False,
            "deltas": None,
        }
    coverage_delta = round(float(selected["ticker_coverage"]) - float(prior["ticker_coverage"]), 4)
    unmapped_delta = int(selected["skipped_unmapped_count"]) - int(prior["skipped_unmapped_count"])
    return {
        "status": "available",
        "priorSnapshotId": prior_id,
        "coverageRegression": float(selected["ticker_coverage"]) < float(prior["ticker_coverage"]),
        "mappingFailureIncrease": int(selected["skipped_unmapped_count"])
        > int(prior["skipped_unmapped_count"]),
        "deltas": {
            "tickerCoverage": coverage_delta,
            "rowsRead": int(selected["rows_read"]) - int(prior["rows_read"]),
            "distinctTickers": int(selected["distinct_tickers"]) - int(prior["distinct_tickers"]),
            "skippedUnmappedCount": unmapped_delta,
            "skippedMalformedCount": int(selected["skipped_malformed_count"])
            - int(prior["skipped_malformed_count"]),
        },
    }


def load_session_coverage(settings: Settings, as_of: date, start: date | None = None) -> dict[str, Any]:
    """Session coverage payload for the Data & Runs view; never ranks."""
    coverage = session_coverage(settings, as_of, start)
    summary = coverage.summary
    return {
        "asOf": coverage.as_of.isoformat(),
        "start": coverage.start.isoformat() if coverage.start else None,
        "summary": {
            "missingSessions": summary["missing_sessions"],
            "unreviewedBaskets": summary["unreviewed_baskets"],
            "pendingBaskets": summary["pending_baskets"],
            "supersededBaskets": summary["superseded_baskets"],
            "nonSessionBaskets": summary["non_session_baskets"],
            "nonSessionSnapshots": summary["non_session_snapshots"],
        },
        "missingSessions": [day.isoformat() for day in coverage.missing_sessions],
        "unreviewedBaskets": [
            {
                "snapshotId": basket.snapshot_id,
                "signalDate": basket.signal_date.isoformat(),
                "targetTradeDate": basket.target_trade_date.isoformat(),
                "reason": basket.reason,
                "newestSnapshotHasNoPicks": basket.newest_snapshot_has_no_picks,
                "signalDateAlreadyReviewed": basket.signal_date_already_reviewed,
            }
            for basket in coverage.unreviewed_baskets
        ],
        "nonSessionSnapshots": [
            {"snapshotId": item.snapshot_id, "snapshotDate": item.snapshot_date.isoformat()}
            for item in coverage.non_session_snapshots
        ],
        "calendarWarnings": list(coverage.calendar_warnings),
    }


def load_snapshot_history(settings: Settings) -> list[dict[str, Any]]:
    with connect(settings) as connection:
        rows = connection.execute(
            f"""
            SELECT {_SNAPSHOT_QUALITY_COLUMNS},
                   (
                       SELECT COUNT(*)
                       FROM snapshot_mapping_failures AS smf
                       WHERE smf.snapshot_id = snapshot_runs.id
                   ) AS mapping_failure_count
            FROM snapshot_runs
            ORDER BY id DESC
            """
        ).fetchall()
    return [
        _serialize_snapshot_summary(row, int(row["mapping_failure_count"] or 0))
        for row in rows
    ]


def load_snapshot_detail(settings: Settings, snapshot_id: int) -> dict[str, Any] | None:
    with connect(settings) as connection:
        selected = connection.execute(
            f"""
            SELECT {_SNAPSHOT_QUALITY_COLUMNS}
            FROM snapshot_runs
            WHERE id = ?
            """,
            (snapshot_id,),
        ).fetchone()
        if selected is None:
            return None
        # Operational runs only: a Yahoo import between two daily snapshots
        # must not hide a coverage regression (#121).
        prior = connection.execute(
            f"""
            SELECT {_SNAPSHOT_QUALITY_COLUMNS}
            FROM snapshot_runs
            WHERE id < ? AND {OPERATIONAL_SNAPSHOT_SQL}
            ORDER BY id DESC
            LIMIT 1
            """,
            (snapshot_id,),
        ).fetchone()
        failures = connection.execute(
            """
            SELECT company_name
            FROM snapshot_mapping_failures
            WHERE snapshot_id = ?
            ORDER BY failure_order
            """,
            (snapshot_id,),
        ).fetchall()
    names = [str(row["company_name"]) for row in failures]
    captured = int(selected["provenance_captured"] or 0) == 1
    payload = _serialize_snapshot_summary(selected, len(names))
    payload["mappingFailures"] = names if captured else None
    payload["decimalSeparator"] = str(selected["decimal_separator"]) if captured else None
    payload["priceBasis"] = str(selected["price_basis"]) if captured else None
    payload["sourceFiles"] = _parse_source_files(selected["source_files_json"]) if captured else None
    payload["comparison"] = _comparison_payload(selected, prior)
    return payload


def load_review_by_id(settings: Settings, review_id: int) -> dict[str, Any] | None:
    with connect(settings) as connection:
        return _load_review_by_id_connection(connection, review_id)


def load_latest_review(settings: Settings) -> dict[str, Any] | None:
    with connect(settings) as connection:
        review = connection.execute(
            """
            SELECT id
            FROM review_runs
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        if review is None:
            return None
        return _load_review_by_id_connection(connection, int(review["id"]))


def load_review_history(settings: Settings) -> list[dict[str, Any]]:
    with connect(settings) as connection:
        reviews = connection.execute(
            """
            SELECT id, as_of_date, review_date, avg_return, win_rate, pick_count, wins
            FROM review_runs
            ORDER BY id DESC
            """
        ).fetchall()
    return [
        {
            "id": int(review["id"]),
            "signalDate": str(review["as_of_date"]),
            "reviewDate": str(review["review_date"]),
            "averageReturn": float(review["avg_return"]),
            "winRate": float(review["win_rate"]),
            "wins": int(review["wins"]),
            "pickCount": int(review["pick_count"]),
        }
        for review in reviews
    ]


def load_strategy_playback(settings: Settings, review_id: int) -> dict[str, Any] | None:
    """Load one review-owned, point-in-time strategy playback without recomputation."""
    with connect(settings) as connection:
        review_row = connection.execute(
            """
            SELECT id, as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                   signal_snapshot_id, strategy_version, missed_movers_captured
            FROM review_runs
            WHERE id = ?
            """,
            (review_id,),
        ).fetchone()
        if review_row is None:
            return None

        review = _load_review_by_id_connection(connection, review_id)
        snapshot_id = review_row["signal_snapshot_id"]
        snapshot = None
        breadth = None
        if snapshot_id is not None:
            snapshot = connection.execute(
                """
                SELECT id, snapshot_date, imported_at, source_label, source_dir
                FROM snapshot_runs
                WHERE id = ?
                """,
                (snapshot_id,),
            ).fetchone()
            breadth = connection.execute(
                """
                SELECT COUNT(*) AS universe_count,
                       SUM(CASE WHEN close_price > open_price THEN 1 ELSE 0 END) AS advancer_count
                FROM stocks
                WHERE snapshot_id = ?
                """,
                (snapshot_id,),
            ).fetchone()

        basket_rows = list(
            connection.execute(
                f"""
                SELECT result.ticker, result.score, result.open_price, result.close_price,
                       result.return_pct, result.won, {_OPEN_CLOSE_COLUMNS}, candidate.candidate_rank,
                       candidate.momentum, candidate.volume, candidate.technical,
                       candidate.fundamental, candidate.quality, candidate.setup_penalty,
                       candidate.selected_score_ranked, candidate.selected_bucketed,
                       candidate.bucketed_bucket, persisted.selection_bucket
                FROM review_pick_results AS result
                LEFT JOIN candidate_outcomes AS candidate
                  ON candidate.review_run_id = result.review_run_id
                 AND candidate.ticker = result.ticker
                LEFT JOIN picks AS persisted
                  ON persisted.snapshot_id = ?
                 AND persisted.ticker = result.ticker
                LEFT JOIN open_close_returns AS otc
                  ON otc.review_date = ?
                 AND otc.ticker = result.ticker
                WHERE result.review_run_id = ?
                ORDER BY result.score DESC, result.ticker
                """,
                (snapshot_id, str(review_row["review_date"]), review_id),
            )
        )
        pilot_rows = []
        if snapshot_id is not None:
            pilot_rows = list(
                connection.execute(
                    """
                    SELECT strategy, pick_count, evaluated_count, wins, avg_return, is_complete
                    FROM strategy_pilot_sessions
                    WHERE pilot_name = ? AND signal_snapshot_id = ?
                    ORDER BY strategy
                    """,
                    (PILOT_NAME, snapshot_id),
                )
            )
        pilot_open_close = _pilot_open_close_by_arm(
            connection, [int(snapshot_id)] if snapshot_id is not None else []
        )
        signal_weights = connection.execute(
            """
            SELECT date, momentum_weight, volume_weight
            FROM weights
            WHERE date <= ?
            ORDER BY date DESC
            LIMIT 1
            """,
            (str(review_row["as_of_date"]),),
        ).fetchone()

    attributed_count = sum(1 for row in basket_rows if row["candidate_rank"] is not None)
    if not basket_rows or not attributed_count:
        attribution_status = "unavailable"
    elif attributed_count == len(basket_rows):
        attribution_status = "available"
    else:
        attribution_status = "partial"

    strategy_version = str(review_row["strategy_version"])
    selected_strategy = "bucketed" if strategy_version.endswith(":bucketed") else "score_ranked"
    expected_pilot_strategies = {"score_ranked", "bucketed"}
    pilot_strategies = {str(row["strategy"]) for row in pilot_rows}
    if not pilot_rows:
        pilot_status = "unavailable"
    elif (
        pilot_strategies == expected_pilot_strategies
        and len(pilot_rows) == len(expected_pilot_strategies)
        and all(bool(row["is_complete"]) for row in pilot_rows)
    ):
        pilot_status = "available"
    else:
        pilot_status = "partial"
    basket = []
    for basket_order, row in enumerate(basket_rows, start=1):
        selection_bucket = row["selection_bucket"]
        if selection_bucket is None and selected_strategy == "bucketed":
            selection_bucket = row["bucketed_bucket"]
        if selection_bucket is None and selected_strategy == "score_ranked":
            selection_bucket = "score_ranked"
        has_attribution = row["candidate_rank"] is not None
        basket.append(
            {
                "basketOrder": basket_order,
                "ticker": str(row["ticker"]),
                "score": float(row["score"]),
                "candidateRank": int(row["candidate_rank"]) if has_attribution else None,
                "selectionBucket": str(selection_bucket) if selection_bucket is not None else None,
                "signals": {
                    "momentum": float(row["momentum"]),
                    "volume": float(row["volume"]),
                    "technical": float(row["technical"]),
                    "fundamental": float(row["fundamental"]),
                    "quality": float(row["quality"]),
                    "setupPenalty": float(row["setup_penalty"]),
                } if has_attribution else None,
                "outcome": {
                    "openPrice": float(row["open_price"]),
                    "closePrice": float(row["close_price"]),
                    "returnPct": float(row["return_pct"]),
                    "won": bool(row["won"]),
                },
                "openToClose": pick_open_close(float(row["return_pct"]), row),
            }
        )

    universe_count = int(breadth["universe_count"]) if breadth is not None else 0
    advancer_count = int(breadth["advancer_count"] or 0) if breadth is not None else 0
    snapshot_available = snapshot is not None and universe_count > 0
    signal_window = _signal_window_payload(settings, snapshot_id)
    return {
        "review": review,
        "signal": {
            "status": "available" if snapshot_available else "unavailable",
            "snapshotId": int(snapshot_id) if snapshot_id is not None else None,
            "signalDate": str(review_row["as_of_date"]),
            "targetTradeDate": str(review_row["review_date"]),
            "importedAt": str(snapshot["imported_at"]) if snapshot is not None else None,
            "source": str(snapshot["source_label"]) if snapshot is not None else None,
            "universeCount": universe_count,
            "advancerCount": advancer_count,
            "advancerRatio": round(advancer_count / universe_count, 4) if universe_count else None,
            "signalWindow": signal_window,
        },
        "strategy": {
            "version": strategy_version,
            "selectedStrategy": selected_strategy,
            "weightsStatus": "available" if signal_weights is not None else "unavailable",
            "momentumWeight": float(signal_weights["momentum_weight"]) if signal_weights is not None else None,
            "volumeWeight": float(signal_weights["volume_weight"]) if signal_weights is not None else None,
            "weightDate": str(signal_weights["date"]) if signal_weights is not None else None,
        },
        "basket": {
            "status": "available" if basket else "unavailable",
            "attributionStatus": attribution_status,
            "picks": basket,
        },
        "pilotComparison": {
            "status": pilot_status,
            "arms": [
                {
                    "strategy": str(row["strategy"]),
                    "pickCount": int(row["pick_count"]),
                    "evaluatedCount": int(row["evaluated_count"]),
                    "wins": int(row["wins"]),
                    "averageReturn": float(row["avg_return"]),
                    "isComplete": bool(row["is_complete"]),
                    "openToClose": pilot_open_close.get(
                        (int(snapshot_id), str(row["strategy"])), open_close_summary([])
                    ),
                }
                for row in pilot_rows
            ],
        },
    }


def _metric_summary(row: Any) -> dict[str, Any]:
    return {
        "count": int(row["count"]),
        "wins": int(row["wins"]),
        "averageReturn": float(row["avg_return"]),
        "winRate": float(row["win_rate"]),
    }


def _return_summary(values: list[float]) -> dict[str, Any]:
    wins = sum(1 for value in values if value >= MIN_DAILY_WIN_RETURN)
    return {
        "count": len(values),
        "wins": wins,
        "averageReturn": round(sum(values) / len(values), 4) if values else 0.0,
        "winRate": round(wins / len(values), 4) if values else 0.0,
    }


def _serialize_candidate_diagnostics(rows: list[Any]) -> dict[str, Any]:
    diagnostics = rolling_candidate_diagnostics(rows)
    cutoff_analysis = diagnostics["cutoff_analysis"]
    normalized = [dict(row) for row in rows]
    penalized_returns = [
        float(row["return_pct"])
        for row in normalized
        if float(row["setup_penalty"]) > 0
    ]
    unpenalized_returns = [
        float(row["return_pct"])
        for row in normalized
        if float(row["setup_penalty"]) <= 0
    ]
    return {
        "sessionCount": int(diagnostics["session_count"]),
        "candidateCount": int(diagnostics["candidate_count"]),
        "rankBands": [
            {"band": str(row["band"]), **_metric_summary(row)}
            for row in diagnostics["rank_bands"]
        ],
        "cutoffAnalysis": {
            "cutoffs": [
                {"cutoff": str(row["cutoff"]), **_metric_summary(row)}
                for row in cutoff_analysis["cutoffs"]
            ],
            "bestCutoff": cutoff_analysis["best_cutoff"],
            "minimumObservations": int(cutoff_analysis["min_observations"]),
        },
        "patterns": [
            {"pattern": str(row["pattern"]), **_metric_summary(row)}
            for row in diagnostics["patterns"]
        ],
        "setupPenalty": {
            "averagePenalty": round(
                sum(float(row["setup_penalty"]) for row in normalized) / len(normalized),
                4,
            ) if normalized else 0.0,
            "penalized": _return_summary(penalized_returns),
            "unpenalized": _return_summary(unpenalized_returns),
        },
        "strategies": [
            {"strategy": str(row["strategy"]), **_metric_summary(row)}
            for row in diagnostics["strategies"]
        ],
        "note": str(diagnostics["note"]),
    }


def _pilot_session_payload(row: Any, open_close: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "pickCount": int(row["pick_count"]),
        "evaluatedCount": int(row["evaluated_count"]),
        "wins": int(row["wins"]),
        "averageReturn": float(row["avg_return"]),
        "isComplete": bool(row["is_complete"]),
        "openToClose": open_close if open_close is not None else open_close_summary([]),
    }


def _strategy_comparison(
    rows: list[Any],
    expected_sessions: list[dict[str, Any]] | None = None,
    open_close_by_arm: dict[tuple[int, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    sessions: dict[int, dict[str, Any]] = {
        int(row["signalSnapshotId"]): {
            **row,
            "scoreRanked": None,
            "bucketed": None,
        }
        for row in (expected_sessions or [])
    }
    for raw_row in rows:
        row = dict(raw_row)
        snapshot_id = int(row["signal_snapshot_id"])
        session = sessions.setdefault(
            snapshot_id,
            {
                "signalSnapshotId": snapshot_id,
                "signalDate": str(row["signal_date"]),
                "reviewDate": str(row["review_date"]),
                "scoreRanked": None,
                "bucketed": None,
            },
        )
        key = "scoreRanked" if row["strategy"] == "score_ranked" else "bucketed"
        session[key] = _pilot_session_payload(
            row, (open_close_by_arm or {}).get((snapshot_id, str(row["strategy"])))
        )

    ordered_sessions = sorted(
        sessions.values(),
        key=lambda row: (row["reviewDate"], row["signalDate"], row["signalSnapshotId"]),
    )
    complete_pairs = []
    incomplete_pairs = 0
    unpaired_sessions = 0
    for session in ordered_sessions:
        score = session["scoreRanked"]
        bucketed = session["bucketed"]
        if score is None or bucketed is None:
            session["pairStatus"] = "unpaired"
            unpaired_sessions += 1
        elif score["isComplete"] and bucketed["isComplete"]:
            session["pairStatus"] = "complete"
            complete_pairs.append(session)
        else:
            session["pairStatus"] = "incomplete"
            incomplete_pairs += 1

    strategy_summaries = []
    for key, strategy in (("scoreRanked", "score_ranked"), ("bucketed", "bucketed")):
        values = [session[key] for session in complete_pairs]
        growth = 1.0
        for value in values:
            growth *= 1.0 + value["averageReturn"]
        evaluated_count = sum(value["evaluatedCount"] for value in values)
        wins = sum(value["wins"] for value in values)
        strategy_summaries.append(
            {
                "strategy": strategy,
                "sessionCount": len(values),
                "pickCount": sum(value["pickCount"] for value in values),
                "evaluatedCount": evaluated_count,
                "wins": wins,
                "averageSessionReturn": round(
                    sum(value["averageReturn"] for value in values) / len(values), 6
                ) if values else 0.0,
                "compoundedReturn": round(growth - 1.0, 6),
                "pickWinRate": round(wins / evaluated_count, 4) if evaluated_count else 0.0,
            }
        )

    bucketed_session_wins = sum(
        1
        for session in complete_pairs
        if session["bucketed"]["averageReturn"] > session["scoreRanked"]["averageReturn"]
    )
    if not ordered_sessions:
        status = "unavailable"
    elif complete_pairs and not incomplete_pairs and not unpaired_sessions:
        status = "available"
    else:
        status = "partial"
    return {
        "status": status,
        "completePairedSessions": len(complete_pairs),
        "incompletePairedSessions": incomplete_pairs,
        "unpairedSessions": unpaired_sessions,
        "bucketedSessionWins": bucketed_session_wins,
        "strategies": strategy_summaries,
        "sessions": ordered_sessions,
    }


def _pilot_as_of_payload(state: Any, session_rows: list[Any], end_signal_date: date | None) -> dict[str, Any]:
    thresholds = {
        "sessionTarget": PILOT_SESSION_TARGET,
        "minimumBucketedSessionWins": PILOT_MIN_BUCKETED_WINS,
        "promotionEdge": PILOT_PROMOTION_EDGE,
        "rollbackEdge": PILOT_ROLLBACK_EDGE,
    }
    if state is None:
        return {
            "name": PILOT_NAME,
            "status": "not_started",
            "selectedStrategy": operational_strategy(None),
            "completedSessions": 0,
            "bucketedSessionWins": 0,
            "scoreCompoundedReturn": 0.0,
            "bucketedCompoundedReturn": 0.0,
            "compoundedEdge": 0.0,
            "decisionReason": "pilot_not_started",
            "thresholds": thresholds,
        }

    started_signal_date = date.fromisoformat(str(state["started_signal_date"]))
    if end_signal_date is None or end_signal_date < started_signal_date:
        return {
            "name": str(state["pilot_name"]),
            "status": "not_started",
            "selectedStrategy": "score_ranked",
            "completedSessions": 0,
            "bucketedSessionWins": 0,
            "scoreCompoundedReturn": 0.0,
            "bucketedCompoundedReturn": 0.0,
            "compoundedEdge": 0.0,
            "decisionReason": "pilot_not_started_as_of_window",
            "thresholds": thresholds,
        }

    evaluation = evaluate_pilot_sessions(session_rows)
    return {
        "name": str(state["pilot_name"]),
        "status": evaluation.status,
        "selectedStrategy": operational_strategy(evaluation.status),
        "startedSignalDate": started_signal_date.isoformat(),
        "completedSessions": evaluation.completed_sessions,
        "bucketedSessionWins": evaluation.bucketed_session_wins,
        "scoreCompoundedReturn": evaluation.score_compounded_return,
        "bucketedCompoundedReturn": evaluation.bucketed_compounded_return,
        "compoundedEdge": evaluation.compounded_edge,
        "momentumWeight": float(state["momentum_weight"]),
        "volumeWeight": float(state["volume_weight"]),
        "decisionReason": evaluation.decision_reason,
        "thresholds": thresholds,
    }


def _strategy_window_session_span(settings: Settings, reviews: list[Any]) -> dict[str, Any]:
    """BIST sessions from the earliest signal date to the latest review date of
    the included reviews (both inclusive), and which have no operational
    (``daily_csv``/``legacy``) snapshot. Read-only."""
    start = min(date.fromisoformat(str(row["as_of_date"])) for row in reviews)
    end = max(date.fromisoformat(str(row["review_date"])) for row in reviews)
    inputs = load_session_coverage_inputs(settings, start, end)
    missing = missing_sessions_in_span(start, end, (snapshot.snapshot_date for snapshot in inputs["snapshots"]))
    return {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "sessionCount": len(trading_sessions_between(start, end)),
        "missingSessionCount": len(missing),
        "missingSessions": [day.isoformat() for day in missing],
    }


def load_strategy_evidence(
    settings: Settings,
    *,
    window: int | None = 10,
    end_review_date: date | None = None,
) -> dict[str, Any]:
    if window is not None and window not in STRATEGY_EVIDENCE_WINDOWS:
        raise RoutineRequestError("window must be 5, 10, 20, or all.")
    with connect(settings) as connection:
        params: list[Any] = []
        where = ""
        if end_review_date is not None:
            where = "WHERE review_date <= ?"
            params.append(end_review_date.isoformat())
        all_reviews = list(
            connection.execute(
                f"""
                SELECT id, as_of_date, review_date, signal_snapshot_id
                FROM review_runs
                {where}
                ORDER BY review_date DESC, id DESC
                """,
                params,
            )
        )
        selected_desc = all_reviews if window is None else all_reviews[:window]
        reviews = list(reversed(selected_desc))
        state = connection.execute(
            "SELECT * FROM strategy_pilot_state WHERE pilot_name = ?",
            (PILOT_NAME,),
        ).fetchone()
        benchmark_sessions = [
            benchmark_session(row) for row in review_benchmark_rows_conn(connection, end_review_date)
        ]
        if not reviews:
            return {
                "status": "empty",
                "window": {
                    "requested": "all" if window is None else str(window),
                    "availableReviewCount": len(all_reviews),
                    "includedReviewCount": 0,
                    "startReviewDate": None,
                    "endReviewDate": end_review_date.isoformat() if end_review_date else None,
                    "sessionSpan": None,
                },
                "pilot": _pilot_as_of_payload(state, [], None),
                "comparison": _strategy_comparison([]),
                "universeBenchmark": benchmark_window_summary([]),
                "universeGuardrail": evaluate_universe_guardrail([], None),
                "candidateEvidence": {
                    "status": "unavailable",
                    "capturedReviewCount": 0,
                    "missingReviewCount": 0,
                    **_serialize_candidate_diagnostics([]),
                },
                "factorEvidence": factor_evidence([]),
                "breadth": {
                    "status": "unavailable",
                    "availableSessionCount": 0,
                    "unavailableSessionCount": 0,
                    "averageAdvancerRatio": None,
                    "minimumAdvancerRatio": None,
                    "maximumAdvancerRatio": None,
                    "sessions": [],
                },
            }

        review_ids = [int(row["id"]) for row in reviews]
        review_placeholders = ",".join("?" for _ in review_ids)
        candidate_rows = list(
            connection.execute(
                f"""
                SELECT *
                FROM candidate_outcomes
                WHERE review_run_id IN ({review_placeholders})
                ORDER BY review_date, candidate_rank
                """,
                review_ids,
            )
        )
        snapshot_ids = [
            int(row["signal_snapshot_id"])
            for row in reviews
            if row["signal_snapshot_id"] is not None
        ]
        selected_session_rows: list[Any] = []
        pilot_open_close: dict[tuple[int, str], dict[str, Any]] = {}
        breadth_counts: dict[int, Any] = {}
        if snapshot_ids:
            snapshot_placeholders = ",".join("?" for _ in snapshot_ids)
            selected_session_rows = list(
                connection.execute(
                    f"""
                    SELECT *
                    FROM strategy_pilot_sessions
                    WHERE pilot_name = ?
                      AND signal_snapshot_id IN ({snapshot_placeholders})
                    ORDER BY review_date, signal_snapshot_id, strategy
                    """,
                    [PILOT_NAME, *snapshot_ids],
                )
            )
            pilot_open_close = _pilot_open_close_by_arm(connection, snapshot_ids)
            breadth_counts = {
                int(row["snapshot_id"]): row
                for row in connection.execute(
                    f"""
                    SELECT snapshot_id, COUNT(*) AS universe_count,
                           SUM(CASE WHEN close_price > open_price THEN 1 ELSE 0 END) AS advancer_count
                    FROM stocks
                    WHERE snapshot_id IN ({snapshot_placeholders})
                    GROUP BY snapshot_id
                    """,
                    snapshot_ids,
                )
            }

        selected_end = date.fromisoformat(str(reviews[-1]["review_date"]))
        cumulative_session_rows: list[Any] = []
        if state is not None:
            cumulative_session_rows = list(
                connection.execute(
                    """
                    SELECT signal_snapshot_id, signal_date, strategy, avg_return, is_complete
                    FROM strategy_pilot_sessions
                    WHERE pilot_name = ? AND signal_date >= ? AND review_date <= ?
                    ORDER BY signal_date, signal_snapshot_id, strategy
                    """,
                    (PILOT_NAME, state["started_signal_date"], selected_end.isoformat()),
                )
            )

    session_span = _strategy_window_session_span(settings, reviews)

    captured_review_ids = {int(row["review_run_id"]) for row in candidate_rows}
    if not candidate_rows:
        candidate_status = "unavailable"
    elif len(captured_review_ids) == len(review_ids):
        candidate_status = "available"
    else:
        candidate_status = "partial"
    candidate_evidence = {
        "status": candidate_status,
        "capturedReviewCount": len(captured_review_ids),
        "missingReviewCount": len(review_ids) - len(captured_review_ids),
        **_serialize_candidate_diagnostics(candidate_rows),
    }

    breadth_sessions = []
    ratios = []
    for review in reviews:
        snapshot_id = review["signal_snapshot_id"]
        counts = breadth_counts.get(int(snapshot_id)) if snapshot_id is not None else None
        if counts is None or not int(counts["universe_count"]):
            breadth_sessions.append(
                {
                    "reviewId": int(review["id"]),
                    "signalDate": str(review["as_of_date"]),
                    "reviewDate": str(review["review_date"]),
                    "signalSnapshotId": int(snapshot_id) if snapshot_id is not None else None,
                    "status": "unavailable",
                    "universeCount": 0,
                    "advancerCount": 0,
                    "advancerRatio": None,
                }
            )
            continue
        ratio = round(int(counts["advancer_count"]) / int(counts["universe_count"]), 4)
        ratios.append(ratio)
        breadth_sessions.append(
            {
                "reviewId": int(review["id"]),
                "signalDate": str(review["as_of_date"]),
                "reviewDate": str(review["review_date"]),
                "signalSnapshotId": int(snapshot_id),
                "status": "available",
                "universeCount": int(counts["universe_count"]),
                "advancerCount": int(counts["advancer_count"]),
                "advancerRatio": ratio,
            }
        )
    unavailable_breadth = len(breadth_sessions) - len(ratios)
    breadth_status = (
        "unavailable" if not ratios else "available" if unavailable_breadth == 0 else "partial"
    )

    expected_pilot_sessions = []
    if state is not None:
        pilot_start = date.fromisoformat(str(state["started_signal_date"]))
        expected_pilot_sessions = [
            {
                "signalSnapshotId": int(review["signal_snapshot_id"]),
                "signalDate": str(review["as_of_date"]),
                "reviewDate": str(review["review_date"]),
            }
            for review in reviews
            if review["signal_snapshot_id"] is not None
            and date.fromisoformat(str(review["as_of_date"])) >= pilot_start
        ]

    pilot_payload = _pilot_as_of_payload(
        state,
        cumulative_session_rows,
        date.fromisoformat(str(reviews[-1]["as_of_date"])),
    )
    included_review_ids = set(review_ids)
    selected_end_id = int(reviews[-1]["id"])
    guardrail_sessions: list[dict[str, Any]] = []
    for session in benchmark_sessions:
        guardrail_sessions.append(session)
        if session["reviewId"] == selected_end_id:
            break

    return {
        "status": "available",
        "window": {
            "requested": "all" if window is None else str(window),
            "availableReviewCount": len(all_reviews),
            "includedReviewCount": len(reviews),
            "startReviewDate": str(reviews[0]["review_date"]),
            "endReviewDate": str(reviews[-1]["review_date"]),
            "sessionSpan": session_span,
        },
        "pilot": pilot_payload,
        "comparison": _strategy_comparison(
            selected_session_rows,
            expected_pilot_sessions,
            pilot_open_close,
        ),
        "universeBenchmark": benchmark_window_summary(
            [session for session in benchmark_sessions if session["reviewId"] in included_review_ids]
        ),
        "universeGuardrail": evaluate_universe_guardrail(
            guardrail_sessions,
            str(pilot_payload["status"]),
        ),
        "candidateEvidence": candidate_evidence,
        "factorEvidence": factor_evidence(candidate_rows),
        "breadth": {
            "status": breadth_status,
            "availableSessionCount": len(ratios),
            "unavailableSessionCount": unavailable_breadth,
            "averageAdvancerRatio": round(sum(ratios) / len(ratios), 4) if ratios else None,
            "minimumAdvancerRatio": min(ratios) if ratios else None,
            "maximumAdvancerRatio": max(ratios) if ratios else None,
            "sessions": breadth_sessions,
        },
    }


def load_latest_picks(settings: Settings) -> dict[str, Any] | None:
    with connect(settings) as connection:
        snapshot = connection.execute(
            """
            SELECT sr.id, sr.snapshot_date, sr.imported_at, sr.source_label
            FROM snapshot_runs AS sr
            WHERE EXISTS (
                SELECT 1
                FROM picks AS p
                WHERE p.snapshot_id = sr.id
            )
            ORDER BY sr.snapshot_date DESC, sr.id DESC
            LIMIT 1
            """
        ).fetchone()
        if snapshot is None:
            return None
        persisted_picks = connection.execute(
            """
            SELECT ticker, score, momentum, volume, risk, horizon, selection_bucket
            FROM picks
            WHERE snapshot_id = ?
            ORDER BY score DESC, ticker
            """,
            (snapshot["id"],),
        ).fetchall()

    signal_date = date.fromisoformat(str(snapshot["snapshot_date"]))
    ranked = {pick.ticker: pick for pick in rank_candidates(settings, signal_date)}
    exposure = adaptive_pick_exposure(
        settings,
        get_prices_for_date(settings, signal_date),
        before_review_date=signal_date,
    )
    picks = []
    for rank, persisted in enumerate(persisted_picks, start=1):
        detail = ranked.get(str(persisted["ticker"]))
        technical = detail.technical if detail else 0.0
        fundamental = detail.fundamental if detail else 0.0
        quality = detail.quality if detail else 0.0
        setup_penalty = detail.setup_penalty if detail else 0.0
        picks.append(
            {
                "rank": rank,
                "ticker": str(persisted["ticker"]),
                "score": float(persisted["score"]),
                "risk": str(persisted["risk"]),
                "horizon": str(persisted["horizon"]),
                "selectionBucket": str(persisted["selection_bucket"]),
                "signals": {
                    "momentum": float(persisted["momentum"]),
                    "volume": float(persisted["volume"]),
                    "technical": technical,
                    "fundamental": fundamental,
                    "quality": quality,
                    "setupPenalty": setup_penalty,
                    "maTrend": detail.ma_trend if detail else 0.0,
                    "liquidity": detail.liquidity if detail else 0.0,
                    "totalBoost": round(technical + fundamental + quality, 4),
                    "netAdjustment": round(technical + fundamental + quality - setup_penalty, 4),
                },
            }
        )

    return {
        "signalDate": signal_date.isoformat(),
        "tradeDate": next_trading_session(signal_date).isoformat(),
        "snapshot": {
            "id": int(snapshot["id"]),
            "importedAt": str(snapshot["imported_at"]),
            "source": str(snapshot["source_label"]),
            "status": "persisted",
            "priceBasis": "previous_close_to_latest",
        },
        "exposure": {
            "universeCount": int(exposure["universe_count"]),
            "advancerRatio": exposure["advancer_ratio"],
            "pickCountCap": int(exposure["pick_count_cap"]),
            "policy": str(exposure["policy"]),
        },
        "signalWindow": _signal_window_payload(settings, int(snapshot["id"])),
        "picks": picks,
        "runSteps": [
            {"id": 1, "label": "CSV imported", "detail": str(snapshot["imported_at"])},
            {"id": 2, "label": f"Snapshot #{snapshot['id']} persisted", "detail": signal_date.isoformat()},
            {"id": 3, "label": "Picks persisted", "detail": f"{len(picks)} ideas"},
        ],
    }


def _resolve_data_dir(settings: Settings, data_dir: str | Path) -> Path:
    path = Path(data_dir).expanduser()
    return path if path.is_absolute() else settings.base_dir / path


def _iso_local_timestamp(path: Path) -> tuple[str | None, date | None]:
    if not path.exists():
        return None, None
    modified = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    return modified.isoformat(timespec="minutes"), modified.date()


def _preview_market_date(fiyat_path: Path, resolved: date) -> dict[str, Any]:
    """The fiyat.csv Zaman market date as the import will judge it (read-only)."""
    payload: dict[str, Any] = {
        "status": "unavailable",
        "date": None,
        "modalRowCount": 0,
        "datedRowCount": 0,
        "staleRowCount": 0,
        "zamanMissingCount": 0,
        "blockingIssue": None,
    }
    if not fiyat_path.is_file() or fiyat_path.stat().st_size == 0:
        return payload
    try:
        check = inspect_market_date_file(fiyat_path, resolved)
    except (OSError, UnicodeDecodeError, csv.Error):
        # The import would fail on the same file, so the run must not look ready.
        payload["status"] = "unreadable"
        payload["blockingIssue"] = "fiyat.csv could not be read to check its Zaman market date."
        return payload
    payload.update(
        {
            "status": check.status,
            "date": check.market_date.isoformat() if check.market_date else None,
            "modalRowCount": check.modal_row_count,
            "datedRowCount": check.dated_row_count,
            "staleRowCount": check.stale_count,
            "zamanMissingCount": check.zaman_missing_count,
        }
    )
    problem = market_date_consensus_problem(check) or market_date_problem(check)
    if problem:
        # The Data & Runs launcher has no override; only the CLI flag gets past this.
        payload["blockingIssue"] = f"{problem} Refresh the CSVs for the resolved signal date before running."
    return payload


def build_routine_preview(
    settings: Settings,
    requested_signal_date: str,
    *,
    data_dir: str | Path = "data",
    today: date | None = None,
) -> dict[str, Any]:
    requested = date.fromisoformat(requested_signal_date)
    current_day = today or date.today()
    requested_is_session = is_trading_session(requested)
    resolved = requested if requested_is_session else previous_trading_session(requested)
    target = next_trading_session(resolved)
    resolved_data_dir = _resolve_data_dir(settings, data_dir)

    blocking_issues: list[str] = []
    warnings: list[str] = []
    if requested > current_day:
        blocking_issues.append("Future signal dates cannot be run.")
    if not requested_is_session:
        warnings.append(
            f"{requested.isoformat()} is not an open trading session; the signal date resolves to {resolved.isoformat()}."
        )
    if requested < current_day:
        warnings.append("This is a historical or missed-day run. Confirm that the live CSV files match the resolved signal date.")
    warnings.extend(calendar_coverage_warnings(resolved, target))
    # The routine persists the review of (previous session -> resolved). The
    # CLI re-checks before importing; surfacing it here keeps the run disabled.
    # The Data & Runs operator has no terminal, so the CLI --dry-run hint is
    # replaced with a pointer to the Reviews view.
    try:
        check_review_evidence(settings, resolved)
    except ReviewEvidenceConflict as exc:
        blocking_issues.append(
            exc.message(cli_hint=False)
            + " This routine would persist the prior-session review whose review date is the resolved signal date "
            + f"{resolved.isoformat()}; inspect the existing review under Reviews."
        )

    files: list[dict[str, Any]] = []
    newer_files: list[str] = []
    for name in REQUIRED_CSV_FILES:
        path = resolved_data_dir / name
        exists = path.is_file()
        size = path.stat().st_size if exists else 0
        modified_at, modified_date = _iso_local_timestamp(path)
        if not exists:
            status = "missing"
            blocking_issues.append(f"Missing required input: {name}.")
        elif size == 0:
            status = "empty"
            blocking_issues.append(f"Required input is empty: {name}.")
        elif modified_date is not None and modified_date < resolved:
            status = "stale"
            blocking_issues.append(
                f"{name} was last modified on {modified_date.isoformat()}, before the resolved signal date."
            )
        else:
            status = "ready"
            if modified_date is not None and modified_date > resolved:
                newer_files.append(name)
        files.append(
            {
                "name": name,
                "exists": exists,
                "sizeBytes": size,
                "modifiedAt": modified_at,
                "status": status,
            }
        )

    market_date = _preview_market_date(resolved_data_dir / "fiyat.csv", resolved)
    if market_date["blockingIssue"]:
        blocking_issues.append(market_date["blockingIssue"])
    fiyat_present = any(item["name"] == "fiyat.csv" and item["status"] != "missing" and item["status"] != "empty" for item in files)
    if fiyat_present and market_date["status"] in {"unavailable", "unreadable"}:
        if newer_files:
            warnings.append(
                "Some filesystem timestamps are newer than the signal date. Timestamps do not prove the market date inside the files."
            )
        warnings.append("fiyat.csv has no readable Zaman market date, so the market date contained in the CSV rows is unverified.")
    if market_date["status"] == "match" and market_date["staleRowCount"]:
        warnings.append(
            f"{market_date['staleRowCount']} fiyat.csv rows last traded before {market_date['date']}; "
            "the import excludes them from the snapshot."
        )
    del market_date["blockingIssue"]

    token_payload = {
        "requested": requested.isoformat(),
        "resolved": resolved.isoformat(),
        "files": [(item["name"], item["status"], item["sizeBytes"], item["modifiedAt"]) for item in files],
        "marketDate": market_date,
    }
    confirmation_token = hashlib.sha256(
        json.dumps(token_payload, sort_keys=True).encode("utf-8")
    ).hexdigest()[:20]

    return {
        "requestedSignalDate": requested.isoformat(),
        "resolvedSignalDate": resolved.isoformat(),
        "targetTradeDate": target.isoformat(),
        "requestedWasTradingSession": requested_is_session,
        "marketContext": market_context_for_dates(resolved, target),
        "calendarSource": "repository_confirmed",
        "files": files,
        "marketDate": market_date,
        "ready": not blocking_issues,
        "blockingIssues": blocking_issues,
        "warnings": warnings,
        "confirmationToken": confirmation_token,
    }


def _tail(value: str, limit: int = 6000) -> str:
    return value[-limit:]


def execute_routine(
    settings: Settings,
    requested_signal_date: str,
    confirmation_token: str,
    confirmed: bool,
    *,
    data_dir: str | Path = "data",
    today: date | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    preview = build_routine_preview(
        settings,
        requested_signal_date,
        data_dir=data_dir,
        today=today,
    )
    if not confirmed:
        raise RoutineRequestError("The resolved dates and CSV inputs must be confirmed before running.")
    if not preview["ready"]:
        raise RoutineRequestError("Routine inputs are not ready.", HTTPStatus.CONFLICT)
    if confirmation_token != preview["confirmationToken"]:
        raise RoutineRequestError("The preview is stale. Review the dates and files again.", HTTPStatus.CONFLICT)
    if not _ROUTINE_LOCK.acquire(blocking=False):
        raise RoutineRequestError("Another routine is already running.", HTTPStatus.CONFLICT)

    resolved_signal_date = preview["resolvedSignalDate"]
    command = [
        sys.executable,
        "-m",
        "stock_expert",
        "routine",
        "--date",
        resolved_signal_date,
        "--data-dir",
        str(data_dir),
    ]
    environment = os.environ.copy()
    environment.setdefault("PYTHONUTF8", "1")
    try:
        try:
            completed = runner(
                command,
                cwd=settings.base_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=600,
                env=environment,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RoutineRequestError("The routine exceeded the 10-minute safety timeout.", HTTPStatus.GATEWAY_TIMEOUT) from exc
        except OSError as exc:
            raise RoutineRequestError("The routine process could not be started.", HTTPStatus.INTERNAL_SERVER_ERROR) from exc
        if completed.returncode != 0:
            detail = _tail(completed.stderr or completed.stdout or "Routine failed without output.")
            raise RoutineRequestError(detail, HTTPStatus.INTERNAL_SERVER_ERROR)

        resolved_date = date.fromisoformat(resolved_signal_date)
        snapshot_id = get_latest_snapshot_id(settings, resolved_date)
        pick_count = 0
        if snapshot_id is not None:
            with connect(settings) as connection:
                pick_count = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM picks WHERE snapshot_id = ?",
                        (snapshot_id,),
                    ).fetchone()[0]
                )
        review_signal_date = previous_trading_session(resolved_date)
        review = get_review_run(settings, review_signal_date, resolved_date)
        return {
            "ok": True,
            "requestedSignalDate": preview["requestedSignalDate"],
            "signalDate": resolved_signal_date,
            "targetTradeDate": preview["targetTradeDate"],
            "snapshotId": snapshot_id,
            "pickCount": pick_count,
            "reviewRunId": int(review["id"]) if review else None,
            "reviewSignalDate": review_signal_date.isoformat(),
            "reviewDate": resolved_signal_date,
            "completedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "outputTail": _tail(completed.stdout),
        }
    finally:
        _ROUTINE_LOCK.release()


class RoutineApiHandler(BaseHTTPRequestHandler):
    server: "RoutineApiServer"

    def parse_request(self) -> bool:
        """Refuse untrusted requests before any method handler is dispatched (#47)."""
        if not super().parse_request():
            return False
        try:
            self._check_request_source()
        except RoutineRequestError as exc:
            self.close_connection = True
            self._discard_body()
            self._send_json(exc.status, {"error": str(exc)})
            return False
        return True

    def _check_request_source(self) -> None:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].strip().lower() not in self.server.allowed_hosts:
            raise RoutineRequestError(
                "Host must be a loopback name with the API or UI port. "
                "Set STOCK_EXPERT_UI_PORT for both servers when the UI uses another port.",
                HTTPStatus.FORBIDDEN,
            )
        if self.command != "POST":
            return
        # Browsers send Origin on every POST, so a missing one means a local
        # non-browser client, which could forge the header anyway.
        origins = self.headers.get_all("Origin", [])
        if any(origin.strip().lower() not in self.server.allowed_origins for origin in origins):
            raise RoutineRequestError("Origin is not the local Evidence Console.", HTTPStatus.FORBIDDEN)
        if self.headers.get_content_type() != "application/json":
            raise RoutineRequestError(
                "Content-Type must be application/json.", HTTPStatus.UNSUPPORTED_MEDIA_TYPE
            )

    def _discard_body(self) -> None:
        # Closing a socket with unread data resets it, and the client loses the error.
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        if 0 < length <= MAX_REQUEST_BYTES:
            self.rfile.read(length)

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise RoutineRequestError("Invalid Content-Length header.") from exc
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise RoutineRequestError("Request body is missing or too large.")
        try:
            payload = json.loads(self.rfile.read(length))
        except json.JSONDecodeError as exc:
            raise RoutineRequestError("Request body must be valid JSON.") from exc
        if not isinstance(payload, dict):
            raise RoutineRequestError("Request body must be a JSON object.")
        return payload

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "apiPort": int(self.server.server_port)},
                )
                return
            if parsed.path == "/api/reviews/latest":
                self._send_json(HTTPStatus.OK, {"review": load_latest_review(self.server.settings)})
                return
            if parsed.path == "/api/reviews/history":
                self._send_json(HTTPStatus.OK, {"reviews": load_review_history(self.server.settings)})
                return
            if parsed.path == "/api/strategy-evidence":
                params = parse_qs(parsed.query)
                requested_window = params.get("window", ["10"])[0]
                if requested_window == "all":
                    window = None
                else:
                    try:
                        window = int(requested_window)
                    except ValueError as exc:
                        raise RoutineRequestError(
                            "window must be 5, 10, 20, or all."
                        ) from exc
                end_value = params.get("end_review_date", [None])[0]
                try:
                    end_review_date = date.fromisoformat(end_value) if end_value else None
                except ValueError as exc:
                    raise RoutineRequestError(
                        "end_review_date must use YYYY-MM-DD format."
                    ) from exc
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "evidence": load_strategy_evidence(
                            self.server.settings,
                            window=window,
                            end_review_date=end_review_date,
                        )
                    },
                )
                return
            if parsed.path.startswith("/api/strategy-playback/"):
                review_id_text = parsed.path.removeprefix("/api/strategy-playback/")
                try:
                    review_id = int(review_id_text)
                except ValueError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Playback not found."})
                    return
                playback = load_strategy_playback(self.server.settings, review_id)
                if playback is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Playback not found."})
                    return
                self._send_json(HTTPStatus.OK, {"playback": playback})
                return
            if parsed.path.startswith("/api/reviews/"):
                review_id_text = parsed.path.removeprefix("/api/reviews/")
                try:
                    review_id = int(review_id_text)
                except ValueError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Review not found."})
                    return
                review = load_review_by_id(self.server.settings, review_id)
                if review is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Review not found."})
                    return
                self._send_json(HTTPStatus.OK, {"review": review})
                return
            if parsed.path == "/api/snapshots/history":
                self._send_json(
                    HTTPStatus.OK,
                    {"snapshots": load_snapshot_history(self.server.settings)},
                )
                return
            if parsed.path.startswith("/api/snapshots/"):
                snapshot_id_text = parsed.path.removeprefix("/api/snapshots/")
                try:
                    snapshot_id = int(snapshot_id_text)
                except ValueError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Snapshot not found."})
                    return
                snapshot = load_snapshot_detail(self.server.settings, snapshot_id)
                if snapshot is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Snapshot not found."})
                    return
                self._send_json(HTTPStatus.OK, {"snapshot": snapshot})
                return
            if parsed.path == "/api/llm-pilot":
                params = parse_qs(parsed.query)
                requested_pilot = params.get("pilot", [None])[0]
                try:
                    llm_pilot = load_llm_pilot(self.server.settings, requested_pilot)
                except LlmPilotNotFound:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "LLM pilot not found."})
                    return
                self._send_json(HTTPStatus.OK, {"llmPilot": llm_pilot})
                return
            if parsed.path.startswith("/api/llm-pilot/runs/"):
                run_id = parse_run_id(parsed.path.removeprefix("/api/llm-pilot/runs/"))
                llm_run = load_llm_run(self.server.settings, run_id) if run_id is not None else None
                if llm_run is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "LLM run not found."})
                    return
                self._send_json(HTTPStatus.OK, {"llmRun": llm_run})
                return
            if parsed.path == "/api/coverage":
                params = parse_qs(parsed.query)
                as_of_value = params.get("date", [None])[0]
                start_value = params.get("from", [None])[0]
                try:
                    as_of = date.fromisoformat(as_of_value) if as_of_value else date.today()
                    start = date.fromisoformat(start_value) if start_value else None
                except ValueError as exc:
                    raise RoutineRequestError("date and from must use YYYY-MM-DD format.") from exc
                if start is not None and start > as_of:
                    raise RoutineRequestError("from must not be after date.")
                self._send_json(
                    HTTPStatus.OK,
                    {"coverage": load_session_coverage(self.server.settings, as_of, start)},
                )
                return
            if parsed.path == "/api/picks/latest":
                self._send_json(HTTPStatus.OK, {"dashboard": load_latest_picks(self.server.settings)})
                return
            if parsed.path == "/api/routine/preview":
                params = parse_qs(parsed.query)
                requested = params.get("signal_date", [date.today().isoformat()])[0]
                preview = build_routine_preview(
                    self.server.settings,
                    requested,
                    data_dir=self.server.data_dir,
                )
                self._send_json(HTTPStatus.OK, preview)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "signal_date must use YYYY-MM-DD format."})
        except RoutineRequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except Exception as exc:  # pragma: no cover - last-resort HTTP boundary
            print(f"[web-api] unexpected preview error: {exc}", file=sys.stderr)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Routine preview failed unexpectedly."})

    def do_POST(self) -> None:  # noqa: N802
        if urlparse(self.path).path != "/api/routine":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        try:
            payload = self._read_json()
            result = execute_routine(
                self.server.settings,
                str(payload.get("requestedSignalDate", "")),
                str(payload.get("confirmationToken", "")),
                payload.get("confirmed") is True,
                data_dir=self.server.data_dir,
            )
            self._send_json(HTTPStatus.OK, result)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "requestedSignalDate must use YYYY-MM-DD format."})
        except RoutineRequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except Exception as exc:  # pragma: no cover - last-resort HTTP boundary
            print(f"[web-api] unexpected routine error: {exc}", file=sys.stderr)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Routine failed unexpectedly. Check the local API log."})

    def log_message(self, format: str, *args: object) -> None:
        print(f"[web-api] {self.address_string()} {format % args}")


class RoutineApiServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        settings: Settings,
        data_dir: str | Path,
        ui_port: int = DEFAULT_UI_PORT,
    ) -> None:
        # Schema creation and migrations run once here, never per request (#53).
        init_db(settings)
        super().__init__(server_address, RoutineApiHandler)
        self.settings = settings
        self.data_dir = data_dir
        # The Vite proxy keeps the browser's Host, so the UI port is valid here too.
        self.allowed_hosts = frozenset(
            f"{name}:{port}" for name in LOOPBACK_NAMES for port in (self.server_port, ui_port)
        )
        self.allowed_origins = frozenset(f"http://{host}" for host in self.allowed_hosts)


def _valid_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "port must be an integer between 1 and 65535"
        ) from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer between 1 and 65535")
    return port


def main() -> int:
    parser = argparse.ArgumentParser(description="Local Stock Expert routine API")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument(
        "--port",
        default=os.environ.get("STOCK_EXPERT_API_PORT", str(DEFAULT_PORT)),
        type=_valid_port,
    )
    parser.add_argument(
        "--ui-port",
        default=os.environ.get("STOCK_EXPERT_UI_PORT", "").strip() or str(DEFAULT_UI_PORT),
        type=_valid_port,
        help="Evidence Console port accepted in Host and Origin",
    )
    parser.add_argument("--data-dir", default=os.environ.get("STOCK_EXPERT_WEB_DATA_DIR", "data"))
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("The routine API only binds to a loopback host.")
    server = RoutineApiServer((args.host, args.port), get_settings(), args.data_dir, ui_port=args.ui_port)
    print(f"Stock Expert routine API listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
