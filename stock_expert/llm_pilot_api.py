"""Read-only LLM shadow pilot evidence for the Evidence Console (issue #66 step 4).

Loaders for ``GET /api/llm-pilot`` and ``GET /api/llm-pilot/runs/{id}``. They
only read persisted ``strategy_pilot_state``, ``strategy_pilot_picks``,
``strategy_pilot_sessions``, ``llm_strategy_runs``, and ``snapshot_runs`` rows:
no ranking, no network, and no writes beyond the idempotent ``init_db`` every
web loader runs. The raw provider response and the request messages are never
returned.
"""

from __future__ import annotations

import json
from typing import Any

from stock_expert.config import Settings
from stock_expert.database import OPERATIONAL_SNAPSHOT_SOURCES, connect, init_db
from stock_expert.llm_strategy import PROMPT_VERSION
from stock_expert.pilot import (
    LLM_CONTROL_STRATEGY,
    LLM_PILOT_PREFIX,
    LLM_RERANK_STRATEGY,
    evaluate_llm_shadow_sessions,
    llm_pilot_name,
)

LLM_PILOT_SESSION_LIMIT = 60


class LlmPilotNotFound(Exception):
    """The requested pilot name has no ``strategy_pilot_state`` row."""


def _split_pilot_name(pilot_name: str) -> tuple[str, str]:
    """``llm-rerank:<model_id>:<prompt_version>``; model ids may contain ':'."""
    body = pilot_name.removeprefix(LLM_PILOT_PREFIX)
    model_id, _, prompt_version = body.rpartition(":")
    return model_id, prompt_version


def _pilot_payload(row: Any, settings: Settings) -> dict[str, Any]:
    pilot_name = str(row["pilot_name"])
    model_id, prompt_version = _split_pilot_name(pilot_name)
    return {
        "name": pilot_name,
        "modelId": model_id,
        "promptVersion": prompt_version,
        "status": str(row["status"]),
        "startedSignalDate": str(row["started_signal_date"]),
        "isConfigured": pilot_name == llm_pilot_name(settings.llm_model, PROMPT_VERSION),
    }


def _strict_int(value: Any) -> int | None:
    """An int from stored JSON, rejecting bools (``True`` is an ``int`` in Python)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _json_list(text: Any) -> list[Any]:
    try:
        value = json.loads(text) if text else []
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _won(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _client_params(request_params_json: Any) -> dict[str, Any]:
    try:
        params = json.loads(request_params_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    client = params.get("client") if isinstance(params, dict) else None
    return dict(client) if isinstance(client, dict) else {}


def _arm_summary(session: Any | None, basket_count: int) -> dict[str, Any] | None:
    if session is not None:
        return {
            "pickCount": int(session["pick_count"]),
            "evaluatedCount": int(session["evaluated_count"]),
            "wins": int(session["wins"]),
            "avgReturn": float(session["avg_return"]),
            "isComplete": bool(session["is_complete"]),
        }
    if basket_count == 0:
        return None
    # Published basket, not reviewed yet.
    return {
        "pickCount": basket_count,
        "evaluatedCount": 0,
        "wins": 0,
        "avgReturn": None,
        "isComplete": False,
    }


def _pair_status(
    quant_session: Any | None,
    llm_session: Any | None,
    llm_basket_count: int,
    reviewed: bool,
) -> str:
    if reviewed:
        # Same pairing rule as evaluate_llm_shadow_sessions.
        if quant_session is None or llm_session is None:
            return "unpaired"
        if bool(quant_session["is_complete"]) and bool(llm_session["is_complete"]):
            return "complete"
        return "incomplete"
    if llm_basket_count == 0:
        return "unpaired"
    return "awaiting_review"


def _reviewed_signal_dates(connection: Any, pilot_name: str, signal_dates: set[str]) -> set[str]:
    """Signal dates that already have a persisted review (any review, or this pilot's sessions).

    Review identity is unique on signal/review dates and a rerun returns
    early, so an unreviewed snapshot on such a date will never be reviewed.
    """
    if not signal_dates:
        return set()
    marks = ", ".join("?" for _ in signal_dates)
    ordered = sorted(signal_dates)
    rows = connection.execute(
        f"""
        SELECT as_of_date AS signal_date FROM review_runs WHERE as_of_date IN ({marks})
        UNION
        SELECT signal_date FROM strategy_pilot_sessions
        WHERE pilot_name = ? AND signal_date IN ({marks})
        """,
        (*ordered, pilot_name, *ordered),
    ).fetchall()
    return {str(row["signal_date"]) for row in rows}


def _is_superseded(
    snapshot_id: int,
    signal_date: str,
    reviewed: bool,
    latest_ids: dict[str, int],
    reviewed_dates: set[str],
) -> bool:
    """True when an unreviewed pilot snapshot can never be reviewed."""
    if reviewed:
        return False
    return latest_ids.get(signal_date) != snapshot_id or signal_date in reviewed_dates


def _latest_operational_snapshot_ids(connection: Any, signal_dates: set[str]) -> dict[str, int]:
    if not signal_dates:
        return {}
    date_marks = ", ".join("?" for _ in signal_dates)
    source_marks = ", ".join("?" for _ in OPERATIONAL_SNAPSHOT_SOURCES)
    rows = connection.execute(
        f"""
        SELECT snapshot_date, MAX(id) AS latest_id
        FROM snapshot_runs
        WHERE snapshot_date IN ({date_marks})
          AND source_label IN ({source_marks})
        GROUP BY snapshot_date
        """,
        (*sorted(signal_dates), *OPERATIONAL_SNAPSHOT_SOURCES),
    ).fetchall()
    return {str(row["snapshot_date"]): int(row["latest_id"]) for row in rows}


def _pilot_sessions(connection: Any, pilot_name: str) -> tuple[list[dict[str, Any]], int]:
    """Published LLM runs of one pilot, newest first, plus the visible total.

    A run is listed only when its snapshot holds baskets in this pilot. A
    reviewed snapshot is always listed. An unreviewed snapshot is listed only
    when it is the latest operational snapshot for its signal date (the one
    review will price) and that signal date has no persisted review yet;
    otherwise its baskets are superseded, never reviewable, and hidden.
    """
    model_id, prompt_version = _split_pilot_name(pilot_name)
    runs = connection.execute(
        """
        SELECT id, signal_snapshot_id, signal_date, target_trade_date, status,
               request_params_json
        FROM llm_strategy_runs
        WHERE model_id = ? AND prompt_version = ?
        ORDER BY signal_date DESC, signal_snapshot_id DESC, id DESC
        """,
        (model_id, prompt_version),
    ).fetchall()
    basket_counts: dict[tuple[int, str], int] = {}
    for row in connection.execute(
        """
        SELECT signal_snapshot_id, strategy, COUNT(*) AS pick_count
        FROM strategy_pilot_picks
        WHERE pilot_name = ?
        GROUP BY signal_snapshot_id, strategy
        """,
        (pilot_name,),
    ):
        basket_counts[(int(row["signal_snapshot_id"]), str(row["strategy"]))] = int(row["pick_count"])
    sessions: dict[tuple[int, str], Any] = {}
    for row in connection.execute(
        "SELECT * FROM strategy_pilot_sessions WHERE pilot_name = ?",
        (pilot_name,),
    ):
        sessions[(int(row["signal_snapshot_id"]), str(row["strategy"]))] = row
    run_dates = {str(run["signal_date"]) for run in runs}
    latest_ids = _latest_operational_snapshot_ids(connection, run_dates)
    reviewed_dates = _reviewed_signal_dates(connection, pilot_name, run_dates)

    payload: list[dict[str, Any]] = []
    for run in runs:
        snapshot_id = int(run["signal_snapshot_id"])
        quant_count = basket_counts.get((snapshot_id, LLM_CONTROL_STRATEGY), 0)
        llm_count = basket_counts.get((snapshot_id, LLM_RERANK_STRATEGY), 0)
        if quant_count == 0 and llm_count == 0:
            continue  # never published in this pilot (for example publication_failed)
        quant_session = sessions.get((snapshot_id, LLM_CONTROL_STRATEGY))
        llm_session = sessions.get((snapshot_id, LLM_RERANK_STRATEGY))
        reviewed = quant_session is not None or llm_session is not None
        if _is_superseded(snapshot_id, str(run["signal_date"]), reviewed, latest_ids, reviewed_dates):
            continue  # superseded or already-reviewed signal date: never reviewable
        review_session = quant_session or llm_session
        client = _client_params(run["request_params_json"])
        reused_from = client.get("reused_from_run_id")
        payload.append(
            {
                "runId": int(run["id"]),
                "signalSnapshotId": snapshot_id,
                "signalDate": str(run["signal_date"]),
                "targetTradeDate": str(run["target_trade_date"]),
                "reviewDate": str(review_session["review_date"]) if review_session is not None else None,
                "runStatus": str(run["status"]),
                "reusedFromRunId": _strict_int(reused_from),
                "pairStatus": _pair_status(quant_session, llm_session, llm_count, reviewed),
                "quant": _arm_summary(quant_session, quant_count),
                "llm": _arm_summary(llm_session, llm_count),
            }
        )
    return payload[:LLM_PILOT_SESSION_LIMIT], len(payload)


def load_llm_pilot(settings: Settings, pilot_name: str | None = None) -> dict[str, Any]:
    """Pilot list, selected pilot evidence, and its published run sessions.

    Raises ``LlmPilotNotFound`` for an explicit unknown pilot name.
    """
    init_db(settings)
    with connect(settings) as connection:
        state_rows = connection.execute(
            """
            SELECT pilot_name, status, started_signal_date
            FROM strategy_pilot_state
            WHERE pilot_name LIKE ?
            ORDER BY started_signal_date DESC, pilot_name
            """,
            (f"{LLM_PILOT_PREFIX}%",),
        ).fetchall()
        # LIKE treats '_' as a wildcard; keep only exact-prefix names.
        state_rows = [row for row in state_rows if str(row["pilot_name"]).startswith(LLM_PILOT_PREFIX)]
        pilots = [_pilot_payload(row, settings) for row in state_rows]
        by_name = {pilot["name"]: pilot for pilot in pilots}

        requested = (pilot_name or "").strip()
        if requested:
            if requested not in by_name:
                raise LlmPilotNotFound(requested)
            selected = by_name[requested]
        else:
            configured = [pilot for pilot in pilots if pilot["isConfigured"]]
            selected = configured[0] if configured else (pilots[0] if pilots else None)

        if selected is None:
            return {
                "pilots": [],
                "selectedPilot": None,
                "evidence": None,
                "sessions": [],
                "sessionLimit": LLM_PILOT_SESSION_LIMIT,
                "totalSessions": 0,
            }

        started = selected["startedSignalDate"]
        session_rows = connection.execute(
            """
            SELECT *
            FROM strategy_pilot_sessions
            WHERE pilot_name = ? AND signal_date >= ?
            ORDER BY signal_date, signal_snapshot_id, strategy
            """,
            (selected["name"], started),
        ).fetchall()
        evaluation = evaluate_llm_shadow_sessions(session_rows)
        sessions, total = _pilot_sessions(connection, selected["name"])

    return {
        "pilots": pilots,
        "selectedPilot": selected["name"],
        "evidence": {
            "startedSignalDate": started,
            "sessions": evaluation.sessions,
            "llmSessionWins": evaluation.llm_session_wins,
            "quantCompoundedReturn": evaluation.quant_compounded_return,
            "llmCompoundedReturn": evaluation.llm_compounded_return,
            "compoundedEdge": evaluation.compounded_edge,
            "incompleteSessions": evaluation.incomplete_sessions,
            "unpairedSessions": evaluation.unpaired_sessions,
        },
        "sessions": sessions,
        "sessionLimit": LLM_PILOT_SESSION_LIMIT,
        "totalSessions": total,
    }


def load_llm_run(settings: Settings, run_id: int) -> dict[str, Any] | None:
    """One stored LLM run with both pilot baskets; never the raw response or messages."""
    init_db(settings)
    with connect(settings) as connection:
        run = connection.execute(
            """
            SELECT id, signal_snapshot_id, signal_date, target_trade_date, pilot_name,
                   model_id, prompt_version, prompt_hash, request_params_json,
                   candidate_tickers_json, parsed_picks_json, reasoning_text, status,
                   error_message, prompt_tokens, completion_tokens, cost_usd,
                   latency_ms, created_at
            FROM llm_strategy_runs
            WHERE id = ?
            """,
            (run_id,),
        ).fetchone()
        if run is None:
            return None
        pilot_name = str(run["pilot_name"] or llm_pilot_name(str(run["model_id"]), str(run["prompt_version"])))
        snapshot_id = int(run["signal_snapshot_id"])
        basket_rows = connection.execute(
            """
            SELECT strategy, ticker, selection_rank, candidate_rank, score,
                   review_date, return_pct, won
            FROM strategy_pilot_picks
            WHERE pilot_name = ? AND signal_snapshot_id = ?
            ORDER BY strategy, selection_rank
            """,
            (pilot_name, snapshot_id),
        ).fetchall()

    reviewed = any(row["review_date"] for row in basket_rows)
    signal_date = str(run["signal_date"])
    with connect(settings) as connection:
        latest_ids = _latest_operational_snapshot_ids(connection, {signal_date})
        reviewed_dates = _reviewed_signal_dates(connection, pilot_name, {signal_date})
    superseded = bool(basket_rows) and _is_superseded(
        snapshot_id, signal_date, reviewed, latest_ids, reviewed_dates
    )
    llm_rows = {str(row["ticker"]): row for row in basket_rows if row["strategy"] == LLM_RERANK_STRATEGY}
    quant_rows = [row for row in basket_rows if row["strategy"] == LLM_CONTROL_STRATEGY]
    candidates = _json_list(run["candidate_tickers_json"])
    candidate_positions = {str(ticker): index for index, ticker in enumerate(candidates, start=1)}
    parsed_picks = [pick for pick in _json_list(run["parsed_picks_json"]) if isinstance(pick, dict)]
    llm_picks = []
    for pick in sorted(parsed_picks, key=lambda item: _strict_int(item.get("rank")) or 0):
        ticker = str(pick.get("ticker", ""))
        basket = llm_rows.get(ticker)
        llm_picks.append(
            {
                "rank": _strict_int(pick.get("rank")) or 0,
                "ticker": ticker,
                "rationale": str(pick.get("rationale", "")),
                "candidateRank": int(basket["candidate_rank"]) if basket is not None else candidate_positions.get(ticker),
                "quantScore": float(basket["score"]) if basket is not None else None,
                "returnPct": None if basket is None or basket["return_pct"] is None else float(basket["return_pct"]),
                "won": None if basket is None else _won(basket["won"]),
            }
        )
    review_dates = {str(row["review_date"]) for row in basket_rows if row["review_date"]}
    client = _client_params(run["request_params_json"])
    reused_from = client.get("reused_from_run_id")
    attempts = client.get("attempts")
    finish_reason = client.get("finish_reason")
    return {
        "runId": int(run["id"]),
        "pilotName": pilot_name,
        "modelId": str(run["model_id"]),
        "promptVersion": str(run["prompt_version"]),
        "promptHash": str(run["prompt_hash"]),
        "status": str(run["status"]),
        "createdAt": str(run["created_at"]),
        "signalSnapshotId": snapshot_id,
        "signalDate": str(run["signal_date"]),
        "targetTradeDate": str(run["target_trade_date"]),
        "reviewDate": min(review_dates) if review_dates else None,
        "promptTokens": run["prompt_tokens"],
        "completionTokens": run["completion_tokens"],
        "costUsd": run["cost_usd"],
        "latencyMs": run["latency_ms"],
        "finishReason": str(finish_reason) if finish_reason is not None else None,
        "attempts": _strict_int(attempts),
        "reusedFromRunId": _strict_int(reused_from),
        "superseded": superseded,
        "errorMessage": run["error_message"],
        "llmPicks": llm_picks,
        "quantControl": [
            {
                "selectionRank": int(row["selection_rank"]),
                "ticker": str(row["ticker"]),
                "returnPct": None if row["return_pct"] is None else float(row["return_pct"]),
                "won": _won(row["won"]),
            }
            for row in quant_rows
        ],
        "reasoningText": run["reasoning_text"],
        "candidateTickers": [str(ticker) for ticker in candidates],
    }


def parse_run_id(text: str) -> int | None:
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 and str(value) == text else None


__all__ = [
    "LLM_PILOT_SESSION_LIMIT",
    "LlmPilotNotFound",
    "load_llm_pilot",
    "load_llm_run",
    "parse_run_id",
]
