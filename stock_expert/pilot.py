from __future__ import annotations

from dataclasses import dataclass


PILOT_NAME = "bucketed-default-v1"
PILOT_SESSION_TARGET = 10
PILOT_MIN_BUCKETED_WINS = 6
PILOT_PROMOTION_EDGE = 0.03
PILOT_ROLLBACK_EDGE = -0.03


@dataclass(frozen=True)
class PilotEvaluation:
    status: str
    completed_sessions: int
    bucketed_session_wins: int
    score_compounded_return: float
    bucketed_compounded_return: float
    compounded_edge: float
    decision_reason: str


def operational_strategy(status: str | None) -> str:
    if status in {"rolled_back", "failed"}:
        return "score_ranked"
    return "bucketed"


def evaluate_pilot_sessions(rows: list[object]) -> PilotEvaluation:
    sessions: dict[int, dict[str, dict[str, object]]] = {}
    signal_dates: dict[int, str] = {}
    for raw_row in rows:
        row = dict(raw_row)
        snapshot_id = int(row["signal_snapshot_id"])
        sessions.setdefault(snapshot_id, {})[str(row["strategy"])] = row
        if row.get("signal_date"):
            signal_dates[snapshot_id] = str(row["signal_date"])

    score_growth = 1.0
    bucketed_growth = 1.0
    completed_sessions = 0
    bucketed_session_wins = 0
    status = "active"
    reason = "pilot_active"

    ordered_snapshot_ids = sorted(
        sessions,
        key=lambda snapshot_id: (
            signal_dates.get(snapshot_id, ""),
            snapshot_id,
        ),
    )
    for snapshot_id in ordered_snapshot_ids:
        pair = sessions[snapshot_id]
        score_row = pair.get("score_ranked")
        bucketed_row = pair.get("bucketed")
        if score_row is None or bucketed_row is None:
            continue
        if not bool(score_row["is_complete"]) or not bool(bucketed_row["is_complete"]):
            continue

        score_return = float(score_row["avg_return"])
        bucketed_return = float(bucketed_row["avg_return"])
        score_growth *= 1.0 + score_return
        bucketed_growth *= 1.0 + bucketed_return
        completed_sessions += 1
        if bucketed_return > score_return:
            bucketed_session_wins += 1

        edge = (bucketed_growth - 1.0) - (score_growth - 1.0)
        if edge <= PILOT_ROLLBACK_EDGE:
            status = "rolled_back"
            reason = "bucketed_trailing_guardrail"
            break
        if completed_sessions == PILOT_SESSION_TARGET:
            if (
                bucketed_session_wins >= PILOT_MIN_BUCKETED_WINS
                and edge >= PILOT_PROMOTION_EDGE
            ):
                status = "promoted"
                reason = "promotion_thresholds_met"
            else:
                status = "failed"
                reason = "promotion_thresholds_not_met"
            break

    score_compounded_return = score_growth - 1.0
    bucketed_compounded_return = bucketed_growth - 1.0
    return PilotEvaluation(
        status=status,
        completed_sessions=completed_sessions,
        bucketed_session_wins=bucketed_session_wins,
        score_compounded_return=round(score_compounded_return, 6),
        bucketed_compounded_return=round(bucketed_compounded_return, 6),
        compounded_edge=round(bucketed_compounded_return - score_compounded_return, 6),
        decision_reason=reason,
    )


# LLM shadow pilot (issue #66 step 3). One pilot per (model, prompt version), so
# a model or prompt change starts a fresh pilot with independent evidence. It
# holds two strategies per signal snapshot: the quant control (exactly the
# operational basket) and the LLM re-rank of the quant shortlist. Shadow only:
# no automatic promotion, rollback, or operational switch.
LLM_PILOT_PREFIX = "llm-rerank:"
LLM_CONTROL_STRATEGY = "quant"
LLM_RERANK_STRATEGY = "llm_rerank"
LLM_SHORTLIST_SIZE = 30
LLM_PILOT_DECISION_REASON = "shadow_pilot"


def llm_pilot_name(model_id: str, prompt_version: str) -> str:
    return f"{LLM_PILOT_PREFIX}{model_id}:{prompt_version}"


def is_llm_pilot_name(pilot_name: object) -> bool:
    return str(pilot_name or "").startswith(LLM_PILOT_PREFIX)


@dataclass(frozen=True)
class LlmShadowEvaluation:
    sessions: int
    llm_session_wins: int
    quant_compounded_return: float
    llm_compounded_return: float
    compounded_edge: float
    incomplete_sessions: int
    unpaired_sessions: int


def evaluate_llm_shadow_sessions(rows: list[object]) -> LlmShadowEvaluation:
    """Cumulative paired evidence; a session counts only when both arms are complete."""
    sessions: dict[int, dict[str, dict[str, object]]] = {}
    signal_dates: dict[int, str] = {}
    for raw_row in rows:
        row = dict(raw_row)
        snapshot_id = int(row["signal_snapshot_id"])
        sessions.setdefault(snapshot_id, {})[str(row["strategy"])] = row
        signal_dates[snapshot_id] = str(row.get("signal_date") or "")

    quant_growth = 1.0
    llm_growth = 1.0
    completed = 0
    llm_wins = 0
    incomplete = 0
    unpaired = 0
    for snapshot_id in sorted(sessions, key=lambda item: (signal_dates[item], item)):
        pair = sessions[snapshot_id]
        quant_row = pair.get(LLM_CONTROL_STRATEGY)
        llm_row = pair.get(LLM_RERANK_STRATEGY)
        if quant_row is None or llm_row is None:
            # No llm basket (invalid or error run): quant control only.
            unpaired += 1
            continue
        if not bool(quant_row["is_complete"]) or not bool(llm_row["is_complete"]):
            incomplete += 1
            continue
        quant_return = float(quant_row["avg_return"])
        llm_return = float(llm_row["avg_return"])
        quant_growth *= 1.0 + quant_return
        llm_growth *= 1.0 + llm_return
        completed += 1
        if llm_return > quant_return:
            llm_wins += 1

    quant_compounded = quant_growth - 1.0
    llm_compounded = llm_growth - 1.0
    return LlmShadowEvaluation(
        sessions=completed,
        llm_session_wins=llm_wins,
        quant_compounded_return=round(quant_compounded, 6),
        llm_compounded_return=round(llm_compounded, 6),
        compounded_edge=round(llm_compounded - quant_compounded, 6),
        incomplete_sessions=incomplete,
        unpaired_sessions=unpaired,
    )
