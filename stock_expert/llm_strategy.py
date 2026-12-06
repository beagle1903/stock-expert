"""LLM re-rank strategy: prompt, response schema, validation, and one-call glue.

Issue #66 step 2. Pure apart from the OpenRouter call in ``run_rerank``; nothing
here touches the database. The LLM only re-ranks the quant shortlist using the
point-in-time features already on the quant candidate rows (``PickRow``), so it
cannot see reviews, outcomes, or any data later than the signal snapshot.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone

from stock_expert.config import Settings
from stock_expert.models import LlmStrategyRunRecord
from stock_expert.openrouter import (
    OpenRouterResult,
    Transport,
    call_chat_completion,
    json_schema_response_format,
    scrub_secret,
)

PROMPT_VERSION = "rerank-v1"
RESPONSE_SCHEMA_NAME = "rerank_picks"
FLOAT_DECIMALS = 4

# Numeric point-in-time features copied from each quant candidate, in prompt order.
CANDIDATE_NUMERIC_FEATURES = (
    "score",
    "momentum",
    "volume",
    "technical",
    "fundamental",
    "quality",
    "setup_penalty",
    "ma_trend",
    "liquidity",
)

SYSTEM_PROMPT = """You re-rank a shortlist of Borsa Istanbul (BIST) stocks for one intraday idea: buy at the open and sell at the close of the target trade day.

Rules:
- Choose exactly {basket_size} distinct tickers, and only tickers from the candidate list.
- Use only the data provided in the user message. Do not use web search, news, or any outside or later information.
- Rank 1 is your strongest idea; ranks run from 1 to {basket_size} with no gaps or repeats.
- Give each pick a brief rationale (one sentence) grounded in the provided fields.
- Give one short overall "reasoning" string explaining how you chose the basket.
- Reply with JSON only, matching the required schema: {{"picks": [{{"ticker": str, "rank": int, "rationale": str}}], "reasoning": str}}.

Candidate fields (all from the end-of-day snapshot on the signal date):
- quant_rank: position in the rule-based ranking (1 = best quant score).
- score: rule-based composite score (higher is better).
- momentum: 0-1 blend of short/medium price momentum and moving-average trend.
- volume: 0-1 volume spike versus the trailing average (1 = at least 3x).
- risk: low / medium / high, from momentum and volume extremes.
- technical: technical-rating adjustment from daily and weekly ratings (-0.06 to 0.06).
- fundamental: fundamental adjustment from valuation fields.
- quality: quality adjustment from price and traded value.
- setup_penalty: penalty for extended or chased setups (higher is worse).
- ma_trend: 0-1 moving-average trend strength.
- liquidity: 0-1 traded value relative to the liquidity threshold."""


def _field(candidate: object, name: str) -> object:
    if isinstance(candidate, Mapping):
        return candidate.get(name)
    return getattr(candidate, name, None)


def _fixed_float(value: object, name: str, ticker: str) -> float | None:
    if value is None:
        return None
    number = float(value)  # type: ignore[arg-type]
    if not math.isfinite(number):
        raise ValueError(f"candidate {ticker} has a non-finite {name}")
    # "+ 0.0" folds -0.0 into 0.0 so the canonical text (and hash) is stable.
    return round(number, FLOAT_DECIMALS) + 0.0


def normalize_ticker(ticker: object) -> str:
    return str(ticker or "").strip().upper()


def candidate_tickers(candidates: Sequence[object]) -> list[str]:
    return [normalize_ticker(_field(candidate, "ticker")) for candidate in candidates]


def _candidate_payload(candidates: Sequence[object]) -> list[dict[str, object]]:
    payload: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, candidate in enumerate(candidates, start=1):
        ticker = normalize_ticker(_field(candidate, "ticker"))
        if not ticker:
            raise ValueError(f"candidate {index} has no ticker")
        if ticker in seen:
            raise ValueError(f"duplicate candidate ticker {ticker}")
        seen.add(ticker)
        row: dict[str, object] = {"quant_rank": index, "ticker": ticker}
        for name in CANDIDATE_NUMERIC_FEATURES:
            row[name] = _fixed_float(_field(candidate, name), name, ticker)
        risk = _field(candidate, "risk")
        row["risk"] = None if risk is None else str(risk)
        payload.append(row)
    return payload


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def build_rerank_prompt(
    candidates: Sequence[object],
    basket_size: int,
    signal_date: date,
    target_trade_date: date,
) -> list[dict[str, str]]:
    """Return chat messages asking the model to re-rank the quant shortlist."""
    if basket_size < 1:
        raise ValueError("basket_size must be at least 1")
    if target_trade_date <= signal_date:
        raise ValueError("target_trade_date must be after signal_date (the LLM arm is forward-only)")
    if len(candidates) < basket_size:
        raise ValueError(f"need at least {basket_size} candidates, got {len(candidates)}")
    user_payload = {
        "basket_size": basket_size,
        "candidates": _candidate_payload(candidates),
        "signal_date": signal_date.isoformat(),
        "target_trade_date": target_trade_date.isoformat(),
        "task": (
            f"Choose exactly {basket_size} tickers from candidates for buy-at-open / "
            f"sell-at-close on {target_trade_date.isoformat()}, ranked 1..{basket_size}."
        ),
    }
    return [
        {"role": "system", "content": SYSTEM_PROMPT.format(basket_size=basket_size)},
        {"role": "user", "content": _canonical_json(user_payload)},
    ]


def response_schema(basket_size: int) -> dict:
    """Strict JSON schema for the re-rank answer."""
    return {
        "type": "object",
        "properties": {
            "picks": {
                "type": "array",
                "minItems": basket_size,
                "maxItems": basket_size,
                "items": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "rank": {"type": "integer", "minimum": 1, "maximum": basket_size},
                        "rationale": {"type": "string"},
                    },
                    "required": ["ticker", "rank", "rationale"],
                    "additionalProperties": False,
                },
            },
            "reasoning": {"type": "string"},
        },
        "required": ["picks", "reasoning"],
        "additionalProperties": False,
    }


def prompt_hash(messages: list[dict], response_schema: dict) -> str:
    """sha256 hex over the canonical JSON of the messages and the response schema."""
    canonical = _canonical_json({"messages": messages, "response_schema": response_schema})
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```") and len(stripped) >= 6:
        inner = stripped[3:-3]
        first_newline = inner.find("\n")
        if first_newline != -1 and inner[:first_newline].strip().lower() in ("", "json"):
            inner = inner[first_newline + 1 :]
        return inner.strip()
    return stripped


def validate_rerank_response(
    content_text: str | None,
    candidate_tickers: Sequence[str],
    basket_size: int,
) -> tuple[str, list[dict] | None, str | None, str | None]:
    """Return (status, picks ordered by rank, reasoning, error) with status 'ok' or 'invalid'."""

    def invalid(message: str) -> tuple[str, None, None, str]:
        return "invalid", None, None, message

    if content_text is None or not content_text.strip():
        return invalid("response content is empty")
    try:
        parsed = json.loads(_strip_code_fence(content_text))
    except json.JSONDecodeError as exc:
        return invalid(f"response content is not JSON: {exc.msg}")
    if not isinstance(parsed, dict):
        return invalid("response must be a JSON object")
    unexpected = sorted(set(parsed) - {"picks", "reasoning"})
    if unexpected:
        return invalid(f"unexpected top-level keys: {', '.join(unexpected)}")
    picks = parsed.get("picks")
    reasoning = parsed.get("reasoning")
    if not isinstance(picks, list):
        return invalid("'picks' must be a list")
    if not isinstance(reasoning, str):
        return invalid("'reasoning' must be a string")
    if len(picks) != basket_size:
        return invalid(f"expected exactly {basket_size} picks, got {len(picks)}")

    allowed = {normalize_ticker(ticker): ticker for ticker in candidate_tickers}
    normalized: list[dict] = []
    seen_tickers: set[str] = set()
    seen_ranks: set[int] = set()
    for position, pick in enumerate(picks, start=1):
        if not isinstance(pick, dict):
            return invalid(f"pick {position} must be an object")
        extra = sorted(set(pick) - {"ticker", "rank", "rationale"})
        if extra:
            return invalid(f"pick {position} has unexpected keys: {', '.join(extra)}")
        ticker = pick.get("ticker")
        rank = pick.get("rank")
        rationale = pick.get("rationale")
        if not isinstance(ticker, str) or not ticker.strip():
            return invalid(f"pick {position} has no ticker")
        if isinstance(rank, bool) or not isinstance(rank, int):
            return invalid(f"pick {position} rank must be an integer")
        if not isinstance(rationale, str):
            return invalid(f"pick {position} rationale must be a string")
        key = normalize_ticker(ticker)
        if key not in allowed:
            return invalid(f"pick {position} ticker {ticker!r} is not a candidate")
        if key in seen_tickers:
            return invalid(f"duplicate ticker {key}")
        if rank < 1 or rank > basket_size:
            return invalid(f"pick {position} rank {rank} is outside 1..{basket_size}")
        if rank in seen_ranks:
            return invalid(f"duplicate rank {rank}")
        seen_tickers.add(key)
        seen_ranks.add(rank)
        normalized.append({"ticker": allowed[key], "rank": rank, "rationale": rationale.strip()})
    normalized.sort(key=lambda item: item["rank"])
    return "ok", normalized, reasoning.strip(), None


def combine_reasoning(answer_reasoning: str | None, model_reasoning: str | None) -> str | None:
    """Stored reasoning_text: the JSON answer's reasoning first, then the model's reasoning tokens."""
    sections = []
    if answer_reasoning:
        sections.append(f"## Answer reasoning\n{answer_reasoning}")
    if model_reasoning:
        sections.append(f"## Model reasoning\n{model_reasoning.strip()}")
    return "\n\n".join(sections) or None


def run_rerank(
    settings: Settings,
    candidates: Sequence[object],
    basket_size: int,
    signal_snapshot_id: int,
    signal_date: date,
    target_trade_date: date,
    pilot_name: str | None = None,
    transport: Transport | None = None,
) -> LlmStrategyRunRecord:
    """Call the model once (with in-call retries) and return an unsaved evidence record.

    Raises ValueError only for caller bugs (bad basket size, malformed candidates,
    a target trade date not after the signal date). Every runtime failure (HTTP,
    network, deadline, unexpected exceptions, bad model output) becomes an
    ``error`` or ``invalid`` record.
    """
    messages = build_rerank_prompt(candidates, basket_size, signal_date, target_trade_date)
    schema = response_schema(basket_size)
    tickers = candidate_tickers(candidates)
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        result = call_chat_completion(
            settings.openrouter_api_key,
            settings.llm_model,
            messages,
            json_schema_response_format(RESPONSE_SCHEMA_NAME, schema),
            max_tokens=settings.llm_max_tokens,
            timeout=settings.llm_timeout_seconds,
            max_attempts=settings.llm_max_attempts,
            deadline=settings.llm_deadline_seconds,
            transport=transport,
        )
    except Exception as exc:  # noqa: BLE001 - defensive: the client should never raise
        result = OpenRouterResult(
            status="error",
            error_message=scrub_secret(
                f"unexpected client error: {type(exc).__name__}: {exc}", settings.openrouter_api_key
            ),
        )
    request_params = {
        **result.request_params,
        # Stored so prompt_hash can be re-checked from the immutable row.
        "messages": messages,
        "client": {
            "attempts": result.attempts,
            "deadline_seconds": settings.llm_deadline_seconds,
            "finish_reason": result.finish_reason,
            "max_attempts": settings.llm_max_attempts,
            "timeout_seconds": settings.llm_timeout_seconds,
        },
    }
    status = result.status
    parsed_picks = None
    answer_reasoning = None
    error_message = result.error_message
    if status == "ok":
        try:
            status, parsed_picks, answer_reasoning, error_message = validate_rerank_response(
                result.content, tickers, basket_size
            )
        except Exception as exc:  # noqa: BLE001 - defensive: keep a record for any runtime failure
            status, parsed_picks, answer_reasoning = "invalid", None, None
            error_message = f"validation failed unexpectedly: {type(exc).__name__}: {exc}"
    return LlmStrategyRunRecord(
        signal_snapshot_id=signal_snapshot_id,
        signal_date=signal_date,
        target_trade_date=target_trade_date,
        model_id=settings.llm_model,
        prompt_version=PROMPT_VERSION,
        prompt_hash=prompt_hash(messages, schema),
        request_params=request_params,
        candidate_tickers=tickers,
        status=status,
        pilot_name=pilot_name,
        raw_response=result.raw_response,
        parsed_picks=parsed_picks,
        reasoning_text=combine_reasoning(answer_reasoning, result.reasoning_text),
        error_message=error_message,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        cost_usd=result.cost_usd,
        latency_ms=result.latency_ms,
        created_at=created_at,
    )
