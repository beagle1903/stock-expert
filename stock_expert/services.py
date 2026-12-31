from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from stock_expert.benchmark import (
    benchmark_session,
    evaluate_universe_guardrail,
    guardrail_text,
    universe_benchmark,
)
from stock_expert.comparison_variants import (
    ReviewedBasket,
    ReviewedSession,
    basket_entries,
    basket_strategy,
    outcome_stats,
    paired_basket_stats,
    replay_matches,
    reviewed_baskets,
    reviewed_sessions,
    stored_selection_stats,
)
from stock_expert.config import Settings
from stock_expert.constants import (
    MIN_DAILY_WIN_RETURN,
    STORED_CANDIDATE_RANKS,
    STRATEGY_FAMILY_LLM,
    STRATEGY_FAMILY_QUANT,
)
from stock_expert.database import (
    ensure_strategy_pilot,
    get_candidate_outcomes,
    get_conflicting_review_runs,
    get_latest_weights,
    find_llm_strategy_run_for_prompt,
    get_latest_snapshot_id,
    get_llm_strategy_run,
    get_market_snapshots_for_date,
    get_operational_snapshot_dates,
    get_pick_results,
    get_persisted_pick_count,
    get_point_in_time_market_data,
    get_published_pick_counts,
    get_prices_for_date,
    get_recent_price_history,
    get_recent_review_runs,
    get_review_run,
    get_reviewed_basket_rows,
    get_signal_window_coverage,
    get_strategy_pilot_sessions,
    get_strategy_pilot_state,
    get_strategy_pilot_state_named,
    get_top_movers,
    get_weights_as_of,
    connect,
    review_benchmark_rows_conn,
    insert_llm_strategy_run,
    insert_weights,
    load_session_coverage_inputs,
    persist_review_bundle,
    persist_strategy_pilot_review,
    replace_picks_and_strategy_pilot_baskets,
    replace_picks_for_date,
)
from stock_expert.factor_evidence import top_three_evidence_gate
from stock_expert.instrument_history import own_price_history, tickers_with_another_company
from stock_expert.investing_csv import _now_istanbul
from stock_expert.llm_strategy import PROMPT_VERSION, build_rerank_prompt, prompt_hash, response_schema, run_rerank
from stock_expert.models import LlmShadowPublication, LlmStrategyRunRecord, PickRow, SignalRow, Weights
from stock_expert.openrouter import scrub_secret
from stock_expert.pilot import (
    LLM_CONTROL_STRATEGY,
    LLM_RERANK_STRATEGY,
    LLM_SHORTLIST_SIZE,
    PILOT_MIN_BUCKETED_WINS,
    PILOT_NAME,
    PILOT_PROMOTION_EDGE,
    PILOT_ROLLBACK_EDGE,
    PILOT_SESSION_TARGET,
    evaluate_llm_shadow_sessions,
    llm_pilot_name,
    operational_strategy,
)
from stock_expert.session_coverage import (
    SessionCoverage,
    assess_session_coverage,
    routine_coverage_warnings,
)
from stock_expert.signal_window import (
    SIGNAL_WINDOW_BARS,
    SignalWindowCoverage,
    assess_signal_window,
)
from stock_expert.signals import (
    classify_risk,
    compute_fundamental_adjustment,
    compute_liquidity,
    compute_ma_trend,
    compute_medium_momentum,
    compute_momentum,
    compute_quality_adjustment,
    compute_setup_penalty,
    compute_short_momentum,
    compute_technical_adjustment,
    compute_volume_spike,
    score_signal,
    technical_label_score,
)
from stock_expert.trading_calendar import (
    is_half_day_session,
    is_trading_session,
    next_trading_session,
    previous_trading_session,
)


@dataclass
class RankingContext:
    rankings: dict[date, tuple[list[PickRow], list[SignalRow], int | None]] = field(default_factory=dict)


@dataclass(frozen=True)
class RankingInputs:
    """Everything candidate scoring reads for one signal date, already loaded."""

    as_of: date
    signals: list[SignalRow]
    latest_prices: dict[str, object]
    snapshots: dict[str, object]
    fade_history: dict[str, list]
    weights: Weights


@dataclass(frozen=True)
class ScoreChange:
    """Score components a reporting-only variant switches off; the default changes nothing."""

    stretched_penalty: bool = True
    technical_ceiling: float | None = None


@dataclass(frozen=True)
class ComparisonVariant:
    """A reporting-only basket built from one session's ranking inputs.

    ``build_basket`` receives the inputs, the operational ranking of the same
    inputs, and the basket size. It must be pure: variants are never persisted.
    ``paired_with`` names an earlier variant to compare with session by session.
    """

    name: str
    description: str
    build_basket: Callable[[Settings, RankingInputs, list[PickRow], int], list[PickRow]]
    paired_with: str | None = None


@dataclass(frozen=True)
class BucketSlots:
    """How many picks each bucket may take, in fill order; score order fills the rest."""

    core_momentum: int
    breakout_technical: int
    coverage_recovery: int


OPERATIONAL_BUCKET_SLOTS = BucketSlots(core_momentum=2, breakout_technical=2, coverage_recovery=1)


# Why the LLM shadow arm did not call the model for a publication (issue #66).
LLM_SKIP_DRY_RUN = "dry_run"
LLM_SKIP_EMPTY_BASKET = "empty_basket"
LLM_SKIP_REVIEWED_SESSION = "reviewed_session"
LLM_SKIP_PROMPT_MISMATCH = "prompt_mismatch"
LLM_SKIP_MISSING_API_KEY = "missing_api_key"
LLM_SKIP_HISTORICAL_SIGNAL_DATE = "historical_signal_date"
LLM_SKIP_RUNNER_EXCEPTION = "runner_exception"
LLM_SKIP_PUBLICATION_FAILED = "publication_failed"
# Why a publication reused a stored model answer instead of calling.
LLM_REUSED_STORED_RUN = "reused_stored_run"
LLM_REUSED_IDENTICAL_PROMPT = "reused_identical_prompt"


@dataclass
class LlmShadowRun:
    """Opt-in request for the LLM shadow arm, plus its in-memory outcome.

    Only ``routine`` passes one to ``generate_picks``; ``picks``, ``daily``,
    and every dry-run path leave it out, so they never call the model.
    ``today`` and ``runner``/``transport`` are test seams; ``today`` defaults to
    the current date in Istanbul (fixed UTC+3), whatever the host's timezone.

    ``outcome`` is ``not_attempted``, ``called`` (a fresh record was built),
    ``reused`` (a stored run for this snapshot, model, prompt version, and
    prompt hash was republished without a call), or ``skipped`` (see
    ``skip_reason``; nothing was stored and nothing was sent).
    """

    today: date | None = None
    runner: Callable[..., LlmStrategyRunRecord] | None = None
    transport: object | None = None
    outcome: str = "not_attempted"
    reuse_reason: str | None = None
    reused_from_run_id: int | None = None
    skip_reason: str | None = None
    skip_detail: str | None = None
    pilot_name: str | None = None
    signal_date: date | None = None
    record: LlmStrategyRunRecord | None = None

    def skip(self, reason: str, detail: str | None = None) -> None:
        self.outcome = "skipped"
        self.skip_reason = reason
        self.skip_detail = detail
        self.record = None

# Snapshot dates read for the signal components and for fade-then-rechase.
SIGNAL_HISTORY_BARS = 10
FADE_HISTORY_BARS = 4

MARKET_CONTEXT_NOTES = {
    date(2026, 5, 21): "political_shock_session",
    date(2026, 5, 22): "political_shock_follow_through",
    date(2026, 5, 25): "political_shock_follow_through",
}

HALF_DAY_SESSION_NOTE = "half_holiday_low_liquidity"

POLITICAL_SHOCK_DATES = {
    date(2026, 5, 21),
    date(2026, 5, 22),
    date(2026, 5, 25),
}


def market_context_for_dates(*days: date) -> dict[str, object]:
    notes = []
    for day in sorted(set(days)):
        if day in MARKET_CONTEXT_NOTES:
            notes.append({"date": day.isoformat(), "tag": MARKET_CONTEXT_NOTES[day]})
        if is_half_day_session(day):
            notes.append({"date": day.isoformat(), "tag": HALF_DAY_SESSION_NOTE})
    has_shock = any(day in POLITICAL_SHOCK_DATES for day in days)
    has_low_liquidity = any(is_half_day_session(day) for day in days)
    if has_shock:
        selection_policy = "shock_mode_penalty"
        interpretation = (
            "Treat these sessions as exogenous political-shock context; use ranking and review output "
            "defensively. Shock-tagged signal dates apply extra downside penalties."
        )
    elif has_low_liquidity:
        selection_policy = "reduced_liquidity"
        interpretation = (
            "Treat this half-day session as low-liquidity context; ranking, scoring, and exposure are "
            "unchanged and no political-shock score penalties apply."
        )
    else:
        selection_policy = "normal"
        interpretation = None
    return {
        "tags": notes,
        "selection_policy": selection_policy,
        "interpretation": interpretation,
    }


def market_context_output(*days: date) -> str:
    return json.dumps(market_context_for_dates(*days), indent=2)


def market_context_score_penalty(as_of: date, snapshot: object | None) -> float:
    if as_of not in POLITICAL_SHOCK_DATES or snapshot is None:
        return 0.0

    penalty = 0.0
    if snapshot.daily_change_pct <= -5.0:
        penalty += 0.06
    elif snapshot.daily_change_pct <= -3.0:
        penalty += 0.03

    if technical_label_score(snapshot.technical_hourly) < 0:
        penalty += 0.08
    if technical_label_score(snapshot.technical_daily) < 0:
        penalty += 0.05
    if technical_label_score(snapshot.technical_weekly) < 0:
        penalty += 0.03

    return round(min(penalty, 0.16), 4)


def group_bars_by_ticker(bars):
    grouped = {}
    for bar in sorted(bars, key=lambda item: (item.ticker, item.date)):
        grouped.setdefault(bar.ticker, []).append(bar)
    return grouped


def default_weights(day: date) -> Weights:
    return Weights(date=day, momentum_weight=0.6, volume_weight=0.4)


def ensure_bucketed_default_pilot(
    settings: Settings,
    signal_date: date,
) -> dict[str, object]:
    weights = get_weights_as_of(settings, signal_date) or default_weights(signal_date)
    return dict(ensure_strategy_pilot(settings, signal_date, weights))


def strategy_pilot_payload(
    settings: Settings,
    signal_date: date | None = None,
) -> dict[str, object]:
    state = get_strategy_pilot_state(settings)
    if state is None:
        return {
            "name": PILOT_NAME,
            "status": "not_started",
            "selected_strategy": operational_strategy(None),
            "signal_date_eligible": True,
            "completed_sessions": 0,
            "bucketed_session_wins": 0,
            "compounded_edge": 0.0,
            "decision_reason": "pilot_not_started",
            "thresholds": {
                "session_target": PILOT_SESSION_TARGET,
                "minimum_bucketed_session_wins": PILOT_MIN_BUCKETED_WINS,
                "promotion_edge": PILOT_PROMOTION_EDGE,
                "rollback_edge": PILOT_ROLLBACK_EDGE,
            },
        }
    state_dict = dict(state)
    signal_date_eligible = (
        True
        if signal_date is None
        else _pilot_applies_to_signal_date(state_dict, signal_date)
    )
    return {
        "name": state["pilot_name"],
        "status": state["status"],
        "selected_strategy": (
            operational_strategy(str(state["status"]))
            if signal_date_eligible
            else "score_ranked"
        ),
        "signal_date_eligible": signal_date_eligible,
        "started_signal_date": state["started_signal_date"],
        "completed_sessions": state["completed_sessions"],
        "bucketed_session_wins": state["bucketed_session_wins"],
        "score_compounded_return": state["score_compounded_return"],
        "bucketed_compounded_return": state["bucketed_compounded_return"],
        "compounded_edge": state["compounded_edge"],
        "momentum_weight": state["momentum_weight"],
        "volume_weight": state["volume_weight"],
        "decision_reason": state["decision_reason"],
        "thresholds": {
            "session_target": PILOT_SESSION_TARGET,
            "minimum_bucketed_session_wins": PILOT_MIN_BUCKETED_WINS,
            "promotion_edge": PILOT_PROMOTION_EDGE,
            "rollback_edge": PILOT_ROLLBACK_EDGE,
        },
    }


def _pilot_applies_to_signal_date(
    pilot_state: dict[str, object] | None,
    signal_date: date,
) -> bool:
    if pilot_state is None:
        return True
    return signal_date >= date.fromisoformat(
        str(pilot_state["started_signal_date"])
    )


def ensure_base_state(settings: Settings, as_of: date, dry_run: bool = False) -> None:
    latest = get_latest_weights(settings)
    if latest is None and not dry_run:
        insert_weights(settings, default_weights(as_of))


def signal_window_coverage(settings: Settings, as_of: date) -> SignalWindowCoverage | None:
    """Whether the signal components for ``as_of`` read consecutive trading sessions.

    Read-only and evidence-only: it never changes a score, exposure, or selection.
    """
    return assess_signal_window(
        as_of,
        get_operational_snapshot_dates(settings, as_of, SIGNAL_WINDOW_BARS),
    )


def published_signal_window(settings: Settings, as_of: date) -> SignalWindowCoverage | None:
    """The coverage stored with the basket published for ``as_of``, or None.

    Reads the row written in the publication transaction for the latest
    operational snapshot of ``as_of``; it never recomputes coverage.
    """
    snapshot_id = get_latest_snapshot_id(settings, as_of)
    if snapshot_id is None:
        return None
    stored = get_signal_window_coverage(settings, snapshot_id)
    return SignalWindowCoverage.from_payload(stored) if stored is not None else None


def build_signals(settings: Settings, as_of: date) -> list[SignalRow]:
    history = own_price_history(settings, get_recent_price_history(settings, as_of, bars=SIGNAL_HISTORY_BARS))
    return _signals_from_history(settings, as_of, history)


def _signals_from_history(settings: Settings, as_of: date, price_rows: list) -> list[SignalRow]:
    grouped_prices = group_bars_by_ticker(price_rows)
    signals: list[SignalRow] = []
    for ticker, history in grouped_prices.items():
        short_momentum = compute_short_momentum(history)
        medium_momentum = compute_medium_momentum(history)
        ma_trend = compute_ma_trend(history)
        liquidity = compute_liquidity(history, settings.low_liquidity_threshold)
        volume_spike = compute_volume_spike(history)
        signals.append(
            SignalRow(
                ticker=ticker,
                date=as_of,
                momentum=compute_momentum(history),
                volume_spike=round((0.7 * volume_spike) + (0.3 * liquidity), 4),
                short_momentum=short_momentum,
                medium_momentum=medium_momentum,
                ma_trend=ma_trend,
                liquidity=liquidity,
            )
        )
    return signals


def passes_risk_filter(settings: Settings, signal: SignalRow, as_of: date, latest_price=None) -> bool:
    if latest_price is None:
        prices = group_bars_by_ticker(get_recent_price_history(settings, as_of, bars=1)).get(signal.ticker, [])
        latest_price = prices[-1] if prices else None
    if latest_price is None:
        return False
    traded_value = latest_price.close_price * latest_price.volume
    return traded_value >= settings.low_liquidity_threshold


def apply_same_day_chase_penalty(settings: Settings, raw_score: float, daily_change_pct: float | None) -> float:
    if daily_change_pct is None or daily_change_pct <= settings.same_day_chase_threshold_pct:
        return raw_score
    excess_pct = daily_change_pct - settings.same_day_chase_threshold_pct
    penalty = min(
        excess_pct * settings.same_day_chase_penalty_per_pct,
        settings.max_same_day_chase_penalty,
    )
    return max(raw_score - penalty, 0.0)


def prior_close_returns_pct(bars: list, as_of: date, lookback: int = 2) -> list[float]:
    prior = [bar for bar in bars if bar.date < as_of]
    if len(prior) < 2:
        return []
    returns: list[float] = []
    for previous, current in zip(prior[:-1], prior[1:]):
        if previous.close_price <= 0:
            continue
        returns.append((current.close_price - previous.close_price) / previous.close_price * 100.0)
    return returns[-lookback:]


def apply_fade_then_rechase_penalty(
    settings: Settings,
    raw_score: float,
    prior_returns_pct: list[float],
    reduced_breadth: bool,
) -> float:
    if len(prior_returns_pct) < 2:
        return raw_score
    if prior_returns_pct[-1] >= settings.limit_up_like_return_pct:
        return raw_score
    if not any(value >= settings.limit_up_like_return_pct for value in prior_returns_pct[:-1]):
        return raw_score
    penalty = settings.fade_then_rechase_penalty
    if reduced_breadth:
        penalty += settings.fade_then_rechase_breadth_extra
    return max(raw_score - penalty, 0.0)


def weak_market_breadth(settings: Settings, prices: object) -> bool:
    return int(market_breadth_exposure(settings, prices)["pick_count_cap"]) < settings.default_pick_count


def cap_setup_penalty_for_strong_momentum(signal: SignalRow, setup_penalty: float) -> float:
    if signal.momentum >= 0.9 and signal.technical >= 0.06 and signal.liquidity >= 1.0:
        return min(setup_penalty, 0.03)
    return setup_penalty


def _with_selection_bucket(pick: PickRow, bucket: str) -> PickRow:
    return replace(pick, selection_bucket=bucket)


def _select_bucketed_picks(
    ranked: list[PickRow],
    snapshots: dict[str, object],
    pick_count: int,
    slots: BucketSlots = OPERATIONAL_BUCKET_SLOTS,
) -> list[PickRow]:
    """Bucketed basket; only reporting-only variants (#91) pass other ``slots``."""
    selected: list[PickRow] = []
    selected_tickers: set[str] = set()

    def add(candidates: list[PickRow], bucket: str, limit: int) -> None:
        for pick in candidates:
            if len([item for item in selected if item.selection_bucket == bucket]) >= limit:
                return
            if pick.ticker in selected_tickers:
                continue
            selected.append(_with_selection_bucket(pick, bucket))
            selected_tickers.add(pick.ticker)
            if len(selected) >= pick_count:
                return

    core_candidates = [
        pick
        for pick in ranked
        if pick.momentum >= 0.85 and pick.volume >= 0.85 and pick.setup_penalty <= 0.03
    ]
    add(core_candidates, "core_momentum", slots.core_momentum)

    breakout_candidates = sorted(
        [
            pick
            for pick in ranked
            if pick.technical >= 0.06 and pick.momentum >= 0.85 and pick.liquidity >= 1.0
        ],
        key=lambda pick: (
            snapshots.get(pick.ticker).daily_change_pct if pick.ticker in snapshots else float("-inf"),
            pick.score,
        ),
        reverse=True,
    )
    add(breakout_candidates, "breakout_technical", slots.breakout_technical)

    recovery_candidates = sorted(
        [
            pick
            for pick in ranked
            if pick.momentum >= 0.7 and pick.volume >= 0.5 and pick.technical >= 0.03
        ],
        key=lambda pick: (
            snapshots.get(pick.ticker).daily_change_pct if pick.ticker in snapshots else float("-inf"),
            pick.score,
        ),
        reverse=True,
    )
    add(recovery_candidates, "coverage_recovery", slots.coverage_recovery)

    add(ranked, "score_fill", pick_count)
    return selected[:pick_count]


def _strategy_baskets(
    ranked: list[PickRow],
    snapshots: dict[str, object],
    pick_count: int,
) -> dict[str, list[PickRow]]:
    return {
        "score_ranked": [
            _with_selection_bucket(pick, "score_ranked")
            for pick in ranked[:pick_count]
        ],
        "bucketed": _select_bucketed_picks(ranked, snapshots, pick_count),
    }


def _ranked_candidate_rows(
    settings: Settings,
    as_of: date,
    ranking_context: RankingContext | None = None,
) -> tuple[list[PickRow], list[SignalRow], int | None]:
    if ranking_context is not None and as_of in ranking_context.rankings:
        return ranking_context.rankings[as_of]
    result = _compute_ranked_candidate_rows(settings, as_of)
    if ranking_context is not None:
        ranking_context.rankings[as_of] = result
    return result


def _ranking_weights(settings: Settings, as_of: date) -> Weights:
    """The momentum/volume weights ranking uses for ``as_of``."""
    pilot_state = get_strategy_pilot_state(settings)
    if (
        pilot_state is not None
        and pilot_state["status"] == "active"
        and as_of >= date.fromisoformat(str(pilot_state["started_signal_date"]))
    ):
        return Weights(
            date=as_of,
            momentum_weight=float(pilot_state["momentum_weight"]),
            volume_weight=float(pilot_state["volume_weight"]),
        )
    return get_weights_as_of(settings, as_of) or default_weights(as_of)


def _compute_ranked_candidate_rows(
    settings: Settings,
    as_of: date,
) -> tuple[list[PickRow], list[SignalRow], int | None]:
    signals = build_signals(settings, as_of)
    if not signals:
        return [], signals, get_latest_snapshot_id(settings, as_of)
    snapshot_id = get_latest_snapshot_id(settings, as_of)
    if snapshot_id is None:
        return [], signals, None
    weights = _ranking_weights(settings, as_of)
    latest_prices = {bar.ticker: bar for bar in get_prices_for_date(settings, as_of)}
    snapshots = {item.ticker: item for item in get_market_snapshots_for_date(settings, as_of)}
    fade_history = group_bars_by_ticker(
        own_price_history(settings, get_recent_price_history(settings, as_of, bars=FADE_HISTORY_BARS))
    )
    inputs = RankingInputs(as_of, signals, latest_prices, snapshots, fade_history, weights)
    return _rank_inputs(settings, inputs), signals, snapshot_id


def _rank_inputs(
    settings: Settings,
    inputs: RankingInputs,
    change: ScoreChange = ScoreChange(),
) -> list[PickRow]:
    """Score and order candidates; the operational ranking always uses the default ``change``."""
    as_of = inputs.as_of
    weights = inputs.weights
    latest_prices = inputs.latest_prices
    snapshots = inputs.snapshots
    reduced_breadth = weak_market_breadth(settings, list(latest_prices.values()))
    ranked: list[PickRow] = []
    for base_signal in inputs.signals:
        snapshot = snapshots.get(base_signal.ticker)
        latest_price = latest_prices.get(base_signal.ticker)
        # No row in this exact snapshot: never let the filter look the price up by date,
        # which could read a later re-import during a replay (#65).
        if latest_price is None or not passes_risk_filter(settings, base_signal, as_of, latest_price=latest_price):
            continue
        technical_adjustment = compute_technical_adjustment(snapshot)
        quality_adjustment = compute_quality_adjustment(snapshot, latest_price)
        fundamental_adjustment = compute_fundamental_adjustment(snapshot)
        setup_penalty = cap_setup_penalty_for_strong_momentum(
            SignalRow(
                ticker=base_signal.ticker,
                date=base_signal.date,
                momentum=base_signal.momentum,
                volume_spike=base_signal.volume_spike,
                technical=technical_adjustment,
                liquidity=base_signal.liquidity,
            ),
            compute_setup_penalty(snapshot, latest_price, include_stretched=change.stretched_penalty),
        )
        # After the penalty cap above, which must keep reading the uncapped label boost.
        if change.technical_ceiling is not None:
            technical_adjustment = min(technical_adjustment, change.technical_ceiling)
        signal = SignalRow(
            ticker=base_signal.ticker,
            date=base_signal.date,
            momentum=base_signal.momentum,
            volume_spike=base_signal.volume_spike,
            technical=technical_adjustment,
            fundamental=fundamental_adjustment,
            quality=quality_adjustment,
            setup_penalty=setup_penalty,
            short_momentum=base_signal.short_momentum,
            medium_momentum=base_signal.medium_momentum,
            ma_trend=base_signal.ma_trend,
            liquidity=base_signal.liquidity,
        )
        daily_change_pct = snapshot.daily_change_pct if snapshot else None
        score = score_signal(signal, weights) + signal.technical + signal.fundamental + signal.quality - signal.setup_penalty
        score = apply_same_day_chase_penalty(settings, score, daily_change_pct)
        score = apply_fade_then_rechase_penalty(
            settings,
            score,
            prior_close_returns_pct(inputs.fade_history.get(base_signal.ticker, []), as_of),
            reduced_breadth,
        )
        score = max(score - market_context_score_penalty(as_of, snapshot), 0.0)
        ranked.append(
            PickRow(
                date=as_of,
                ticker=signal.ticker,
                score=round(score, 4),
                momentum=round(signal.momentum, 4),
                volume=round(signal.volume_spike, 4),
                technical=round(signal.technical, 4),
                fundamental=round(signal.fundamental, 4),
                quality=round(signal.quality, 4),
                setup_penalty=round(signal.setup_penalty, 4),
                ma_trend=round(signal.ma_trend, 4),
                liquidity=round(signal.liquidity, 4),
                risk=classify_risk(signal.momentum, signal.volume_spike),
            )
        )
    ranked.sort(
        key=lambda row: (
            row.score,
            snapshots.get(row.ticker).daily_change_pct if row.ticker in snapshots else float("-inf"),
            (
                latest_prices[row.ticker].close_price * latest_prices[row.ticker].volume
                if row.ticker in latest_prices
                else float("-inf")
            ),
            row.momentum,
            row.volume,
        ),
        reverse=True,
    )
    return ranked


def rank_candidates(
    settings: Settings,
    as_of: date,
    ranking_context: RankingContext | None = None,
) -> list[PickRow]:
    ranked, _, _ = _ranked_candidate_rows(settings, as_of, ranking_context)
    return ranked


def generate_picks(
    settings: Settings,
    as_of: date,
    pick_count: int | None = None,
    dry_run: bool = False,
    ranking_context: RankingContext | None = None,
    selection_strategy: str | None = None,
    llm_shadow: LlmShadowRun | None = None,
) -> list[PickRow]:
    if llm_shadow is not None:
        llm_shadow.signal_date = as_of
        llm_shadow.pilot_name = llm_pilot_name(settings.llm_model, PROMPT_VERSION)
        if dry_run:
            llm_shadow.skip(LLM_SKIP_DRY_RUN)
            llm_shadow = None
    ensure_base_state(settings, as_of, dry_run=dry_run)
    if not dry_run:
        pilot_state = ensure_bucketed_default_pilot(settings, as_of)
    else:
        state_row = get_strategy_pilot_state(settings)
        pilot_state = dict(state_row) if state_row is not None else None
    ranked, signals, snapshot_id = _ranked_candidate_rows(settings, as_of, ranking_context)
    pilot_applies = _pilot_applies_to_signal_date(pilot_state, as_of)
    if llm_shadow is not None and (not signals or snapshot_id is None):
        llm_shadow.skip(LLM_SKIP_EMPTY_BASKET)
    if not signals:
        if not dry_run and snapshot_id is not None:
            coverage = signal_window_coverage(settings, as_of)
            if pilot_applies:
                replace_picks_and_strategy_pilot_baskets(
                    settings,
                    rows=[],
                    target_date=as_of,
                    snapshot_id=snapshot_id,
                    signal_date=as_of,
                    target_trade_date=next_trading_session(as_of),
                    basket_rows=[],
                    signal_window=coverage,
                )
            else:
                replace_picks_for_date(
                    settings,
                    [],
                    as_of,
                    snapshot_id=snapshot_id,
                    signal_window=coverage,
                )
        return []
    if snapshot_id is None:
        return []
    prices = get_prices_for_date(settings, as_of)
    final_pick_count = pick_count or adaptive_default_pick_count(
        settings,
        prices,
        before_review_date=as_of,
    )
    snapshots = {
        item.ticker: item
        for item in get_market_snapshots_for_date(settings, as_of)
    }
    baskets = _strategy_baskets(ranked, snapshots, final_pick_count)
    strategy = selection_strategy or (
        operational_strategy(
            str(pilot_state["status"]) if pilot_state is not None else None
        )
        if pilot_applies
        else "score_ranked"
    )
    limited = baskets[strategy]
    if not dry_run:
        candidate_ranks = {
            pick.ticker: rank
            for rank, pick in enumerate(ranked, start=1)
        }
        coverage = signal_window_coverage(settings, as_of)
        target_trade_date = next_trading_session(as_of)
        # The model is called here, after ranking and before (outside) the
        # publication transaction; its record is inserted inside it. Signals
        # are written there too: a stop during the call stores no signals or picks (#107).
        llm_publication = (
            _prepare_llm_shadow(
                settings,
                llm_shadow,
                ranked=ranked,
                operational_basket=limited,
                snapshot_id=snapshot_id,
                signal_date=as_of,
                target_trade_date=target_trade_date,
            )
            if llm_shadow is not None
            else None
        )

        def publish(shadow: LlmShadowPublication | None) -> None:
            if pilot_applies:
                replace_picks_and_strategy_pilot_baskets(
                    settings,
                    rows=limited,
                    target_date=as_of,
                    snapshot_id=snapshot_id,
                    signal_date=as_of,
                    target_trade_date=target_trade_date,
                    basket_rows=[
                        {
                            "strategy": basket_strategy,
                            "ticker": pick.ticker,
                            "selection_rank": selection_rank,
                            "candidate_rank": candidate_ranks[pick.ticker],
                            "score": pick.score,
                            "selection_bucket": pick.selection_bucket,
                        }
                        for basket_strategy, picks in baskets.items()
                        for selection_rank, pick in enumerate(picks, start=1)
                    ],
                    signal_window=coverage,
                    llm_shadow=shadow,
                    signals=signals,
                )
            else:
                replace_picks_for_date(
                    settings,
                    limited,
                    as_of,
                    snapshot_id=snapshot_id,
                    signal_window=coverage,
                    llm_shadow=shadow,
                    target_trade_date=target_trade_date,
                    signals=signals,
                )

        if llm_publication is None:
            publish(None)
        else:
            try:
                publish(llm_publication)
            except Exception as exc:  # noqa: BLE001 - the shadow arm never blocks quant picks
                # The failed transaction rolled back as a whole; publish the
                # operational basket alone. A quant failure raises again here.
                assert llm_shadow is not None
                detail = f"{type(exc).__name__}: {exc}"
                llm_shadow.skip(
                    LLM_SKIP_PUBLICATION_FAILED,
                    scrub_secret(detail, settings.openrouter_api_key),
                )
                publish(None)
                # Keep a paid model answer: store the run row alone (insert-once)
                # so a later same-day snapshot can copy it. Never raise here.
                if llm_publication.record is not None:
                    try:
                        insert_llm_strategy_run(settings, llm_publication.record)
                        detail += "; run record saved without pilot baskets"
                    except Exception as save_exc:  # noqa: BLE001
                        detail += f"; run record not saved: {type(save_exc).__name__}: {save_exc}"
                    llm_shadow.skip_detail = scrub_secret(detail, settings.openrouter_api_key)
    return limited


def _prepare_llm_shadow(
    settings: Settings,
    llm_shadow: LlmShadowRun,
    ranked: list[PickRow],
    operational_basket: list[PickRow],
    snapshot_id: int,
    signal_date: date,
    target_trade_date: date,
) -> LlmShadowPublication | None:
    """Decide whether the LLM shadow arm runs, call it if so, and build its rows.

    Returns None (with ``llm_shadow.skip_reason`` set) when nothing should be
    stored. Never raises for runner failures: the quant basket must publish.
    """
    pilot_name = llm_pilot_name(settings.llm_model, PROMPT_VERSION)
    llm_shadow.pilot_name = pilot_name
    if not operational_basket:
        llm_shadow.skip(LLM_SKIP_EMPTY_BASKET)
        return None
    if get_strategy_pilot_sessions(settings, pilot_name, signal_snapshot_id=snapshot_id):
        llm_shadow.skip(LLM_SKIP_REVIEWED_SESSION)
        return None
    shortlist = ranked[:LLM_SHORTLIST_SIZE]
    basket_size = len(operational_basket)
    try:
        messages = build_rerank_prompt(shortlist, basket_size, signal_date, target_trade_date)
        current_hash = prompt_hash(messages, response_schema(basket_size))
    except Exception as exc:  # noqa: BLE001 - the shadow arm never blocks quant picks
        llm_shadow.skip(LLM_SKIP_RUNNER_EXCEPTION, f"{type(exc).__name__}: {exc}")
        return None
    stored = get_llm_strategy_run(settings, snapshot_id, settings.llm_model, PROMPT_VERSION)
    record: LlmStrategyRunRecord | None = None
    if stored is not None:
        stored_hash = str(stored["prompt_hash"])
        if stored_hash != current_hash:
            # The stored answer is not evidence for this prompt, and its
            # insert-once row blocks a new one under the same PROMPT_VERSION.
            llm_shadow.skip(
                LLM_SKIP_PROMPT_MISMATCH,
                f"stored run {stored['id']} has prompt_hash {stored_hash[:12]}, current prompt is "
                f"{current_hash[:12]}; bump PROMPT_VERSION if the prompt text changed",
            )
            return None
        # Insert-once evidence: republish the stored answer, never call again.
        llm_shadow.outcome = "reused"
        llm_shadow.reuse_reason = LLM_REUSED_STORED_RUN
        llm_shadow.reused_from_run_id = int(stored["id"])
        status = str(stored["status"])
        parsed_picks = stored["parsed_picks"]
        candidate_tickers = list(stored["candidate_tickers"])
    else:
        # A same-day re-import is a new snapshot. If it produces the exact same
        # prompt, copy the earlier model answer instead of re-rolling it.
        earlier = find_llm_strategy_run_for_prompt(
            settings, signal_date, settings.llm_model, PROMPT_VERSION, current_hash
        )
        if earlier is not None:
            record = _copied_llm_run_record(earlier, snapshot_id, pilot_name)
            llm_shadow.outcome = "reused"
            llm_shadow.reuse_reason = LLM_REUSED_IDENTICAL_PROMPT
            llm_shadow.reused_from_run_id = int(earlier["id"])
            llm_shadow.record = record
            status = record.status
            parsed_picks = record.parsed_picks
            candidate_tickers = list(record.candidate_tickers)
            return _llm_shadow_publication(
                settings, pilot_name, ranked, operational_basket, signal_date,
                status, parsed_picks, candidate_tickers, record,
            )
        if not settings.openrouter_api_key:
            llm_shadow.skip(LLM_SKIP_MISSING_API_KEY)
            return None
        today = llm_shadow.today or _now_istanbul().date()
        if target_trade_date <= today:
            # Forward-only: the call must happen before the target session
            # (no backfill, and no evening rerun that could see its outcome).
            llm_shadow.skip(LLM_SKIP_HISTORICAL_SIGNAL_DATE)
            return None
        runner = llm_shadow.runner or run_rerank
        try:
            record = runner(
                settings,
                ranked[:LLM_SHORTLIST_SIZE],
                len(operational_basket),
                snapshot_id,
                signal_date,
                target_trade_date,
                pilot_name=pilot_name,
                transport=llm_shadow.transport,
            )
            if not isinstance(record, LlmStrategyRunRecord):
                raise TypeError(f"runner returned {type(record).__name__}, not LlmStrategyRunRecord")
            if (
                record.signal_snapshot_id != snapshot_id
                or record.model_id != settings.llm_model
                or record.prompt_version != PROMPT_VERSION
            ):
                raise ValueError("runner returned a record for a different snapshot, model, or prompt version")
        except Exception as exc:  # noqa: BLE001 - the shadow arm never blocks quant picks
            llm_shadow.skip(
                LLM_SKIP_RUNNER_EXCEPTION,
                scrub_secret(f"{type(exc).__name__}: {exc}", settings.openrouter_api_key),
            )
            return None
        llm_shadow.outcome = "called"
        llm_shadow.record = record
        status = record.status
        parsed_picks = record.parsed_picks
        candidate_tickers = list(record.candidate_tickers)

    return _llm_shadow_publication(
        settings, pilot_name, ranked, operational_basket, signal_date,
        status, parsed_picks, candidate_tickers, record,
    )


def _copied_llm_run_record(
    earlier: Mapping[str, object],
    snapshot_id: int,
    pilot_name: str,
) -> LlmStrategyRunRecord:
    """A new insert-once row for this snapshot holding an earlier identical-prompt answer.

    ``created_at`` stays the original call time; ``request_params.client``
    records ``reused_from_run_id`` so the copy is never mistaken for a call.
    """
    request_params = dict(earlier["request_params"])
    request_params["client"] = {
        **dict(request_params.get("client") or {}),
        "reused_from_run_id": int(earlier["id"]),
    }
    return LlmStrategyRunRecord(
        signal_snapshot_id=snapshot_id,
        signal_date=date.fromisoformat(str(earlier["signal_date"])),
        target_trade_date=date.fromisoformat(str(earlier["target_trade_date"])),
        model_id=str(earlier["model_id"]),
        prompt_version=str(earlier["prompt_version"]),
        prompt_hash=str(earlier["prompt_hash"]),
        request_params=request_params,
        candidate_tickers=list(earlier["candidate_tickers"]),
        status=str(earlier["status"]),
        pilot_name=pilot_name,
        raw_response=earlier["raw_response"],
        parsed_picks=earlier["parsed_picks"],
        reasoning_text=earlier["reasoning_text"],
        error_message=earlier["error_message"],
        prompt_tokens=earlier["prompt_tokens"],
        completion_tokens=earlier["completion_tokens"],
        cost_usd=earlier["cost_usd"],
        latency_ms=earlier["latency_ms"],
        created_at=str(earlier["created_at"]),
    )


def _llm_shadow_publication(
    settings: Settings,
    pilot_name: str,
    ranked: list[PickRow],
    operational_basket: list[PickRow],
    signal_date: date,
    status: str,
    parsed_picks: list | None,
    candidate_tickers: list,
    record: LlmStrategyRunRecord | None,
) -> LlmShadowPublication:
    candidate_ranks = {pick.ticker: rank for rank, pick in enumerate(ranked, start=1)}
    scores = {pick.ticker: pick.score for pick in ranked}
    basket_rows: list[dict[str, object]] = [
        {
            "strategy": LLM_CONTROL_STRATEGY,
            "ticker": pick.ticker,
            "selection_rank": selection_rank,
            "candidate_rank": candidate_ranks[pick.ticker],
            "score": pick.score,
            "selection_bucket": pick.selection_bucket,
            "strategy_family": STRATEGY_FAMILY_QUANT,
        }
        for selection_rank, pick in enumerate(operational_basket, start=1)
    ]
    if status == "ok" and parsed_picks:
        for llm_pick in sorted(parsed_picks, key=lambda item: int(item["rank"])):
            ticker = str(llm_pick["ticker"])
            candidate_rank = candidate_ranks.get(ticker)
            if candidate_rank is None:
                candidate_rank = (
                    candidate_tickers.index(ticker) + 1 if ticker in candidate_tickers else 0
                )
            basket_rows.append(
                {
                    "strategy": LLM_RERANK_STRATEGY,
                    "ticker": ticker,
                    "selection_rank": int(llm_pick["rank"]),
                    "candidate_rank": candidate_rank,
                    "score": scores.get(ticker, 0.0),
                    "selection_bucket": LLM_RERANK_STRATEGY,
                    "strategy_family": STRATEGY_FAMILY_LLM,
                }
            )
    return LlmShadowPublication(
        pilot_name=pilot_name,
        weights=_ranking_weights(settings, signal_date),
        basket_rows=basket_rows,
        record=record,
    )


def adaptive_default_pick_count(
    settings: Settings,
    prices: object,
    before_review_date: date | None = None,
) -> int:
    return int(adaptive_pick_exposure(settings, prices, before_review_date=before_review_date)["pick_count_cap"])


def _rolling_top_three_averages(outcomes: list[object]) -> tuple[float, float] | None:
    """(top 3, top 5) average returns when rolling evidence favours top 3, before the #43 gate."""
    cutoff_analysis = rolling_candidate_diagnostics(outcomes)["cutoff_analysis"]
    if cutoff_analysis["best_cutoff"] != "top_3":
        return None
    averages = {row["cutoff"]: row["avg_return"] for row in cutoff_analysis["cutoffs"]}
    if averages["top_5"] < 0 and averages["top_3"] > averages["top_5"]:
        return averages["top_3"], averages["top_5"]
    return None


def adaptive_pick_exposure(
    settings: Settings,
    prices: object,
    before_review_date: date | None = None,
) -> dict[str, object]:
    exposure = market_breadth_exposure(settings, prices)
    cap = int(exposure["pick_count_cap"])
    outcomes = get_candidate_outcomes(
        settings,
        limit_sessions=20,
        before_review_date=before_review_date,
    )
    averages = _rolling_top_three_averages(outcomes)
    if averages is None:
        return exposure
    # #43: the best-cutoff signal alone is noise-driven; it may only shrink exposure
    # once the minimum-evidence gate passes (docs/context/decisions.md).
    gate = top_three_evidence_gate(outcomes)
    if not gate["passed"]:
        held = dict(exposure)
        held["top_3_evidence_gate"] = gate
        return held
    adjusted = dict(exposure)
    adjusted["top_3_evidence_gate"] = gate
    adjusted["breadth_pick_count_cap"] = cap
    adjusted["pick_count_cap"] = min(cap, 3)
    adjusted["policy"] = "reduced_for_rolling_top_3" if cap > 3 else exposure["policy"]
    adjusted["evidence_cutoff"] = "top_3"
    adjusted["evidence_top_3_avg_return"], adjusted["evidence_top_5_avg_return"] = averages
    return adjusted


def breadth_adjusted_pick_count(settings: Settings, prices: object) -> int:
    return int(market_breadth_exposure(settings, prices)["pick_count_cap"])


def market_breadth_exposure(settings: Settings, prices: object) -> dict[str, object]:
    rows = list(prices)
    if not rows:
        return {
            "universe_count": 0,
            "advancer_ratio": None,
            "pick_count_cap": settings.default_pick_count,
            "policy": "normal",
        }
    advancer_ratio = sum(1 for row in rows if row.close_price > row.open_price) / len(rows)
    if advancer_ratio < 0.2:
        cap = min(settings.default_pick_count, 2)
    elif advancer_ratio < 0.3:
        cap = min(settings.default_pick_count, 3)
    else:
        cap = settings.default_pick_count
    return {
        "universe_count": len(rows),
        "advancer_ratio": round(advancer_ratio, 4),
        "pick_count_cap": cap,
        "policy": "reduced_for_weak_breadth" if cap < settings.default_pick_count else "normal",
    }


def _summary(values: list[float]) -> dict[str, object]:
    wins = sum(1 for value in values if value >= MIN_DAILY_WIN_RETURN)
    return {
        "count": len(values),
        "wins": wins,
        "avg_return": round(sum(values) / len(values), 4) if values else 0.0,
        "win_rate": round(wins / len(values), 4) if values else 0.0,
    }


def rolling_candidate_diagnostics(rows: list[object]) -> dict[str, object]:
    normalized = [dict(row) for row in rows]

    def returns_for(predicate: object) -> list[float]:
        return [float(row["return_pct"]) for row in normalized if predicate(row)]

    rank_bands = []
    for label, low, high in [("1-5", 1, 5), ("6-20", 6, 20), ("21-50", 21, 50)]:
        rank_bands.append({"band": label, **_summary(returns_for(lambda row, low=low, high=high: low <= int(row["candidate_rank"]) <= high))})

    patterns = [
        {"pattern": "setup_penalized", **_summary(returns_for(lambda row: float(row["setup_penalty"]) > 0))},
        {"pattern": "breakout_technical", **_summary(returns_for(lambda row: float(row["technical"]) >= 0.06))},
    ]
    strategies = [
        {"strategy": "score_ranked", **_summary(returns_for(lambda row: int(row["selected_score_ranked"]) == 1))},
        {"strategy": "bucketed", **_summary(returns_for(lambda row: int(row["selected_bucketed"]) == 1))},
    ]
    cutoff_rows = []
    for cutoff in [3, 5, 10, 20, 50]:
        cutoff_rows.append(
            {
                "cutoff": f"top_{cutoff}",
                **_summary(returns_for(lambda row, cutoff=cutoff: int(row["candidate_rank"]) <= cutoff)),
            }
        )
    min_observations = max(1, len({row.get("review_date") for row in normalized if row.get("review_date")}))
    eligible_cutoffs = [row for row in cutoff_rows if int(row["count"]) >= min_observations]
    best_cutoff = None
    if eligible_cutoffs:
        best = sorted(
            eligible_cutoffs,
            key=lambda row: (
                float(row["avg_return"]),
                float(row["win_rate"]),
                -int(str(row["cutoff"]).split("_")[1]),
            ),
            reverse=True,
        )[0]
        best_cutoff = best["cutoff"]
    return {
        "session_count": len({row.get("review_date") for row in normalized if row.get("review_date")}),
        "candidate_count": len(normalized),
        "rank_bands": rank_bands,
        "cutoff_analysis": {
            "cutoffs": cutoff_rows,
            "best_cutoff": best_cutoff,
            "min_observations": min_observations,
        },
        "patterns": patterns,
        "strategies": strategies,
        "feature_bands": _feature_bands(normalized),
        "note": (
            "Rolling evidence; the strategy pilot state controls operational selection. "
            "Feature bands are reporting-only and do not change scoring or selection. "
            "CSV returns run previous close to last price, so signal_day_move continuation "
            "includes the overnight gap."
        ),
    }


def _setup_penalty_band(row: dict[str, object]) -> str:
    penalty = float(row["setup_penalty"])
    if penalty <= 0:
        return "0"
    if penalty < 0.05:
        return "0-0.05"
    if penalty < 0.10:
        return "0.05-0.10"
    return ">=0.10"


def _technical_band(row: dict[str, object]) -> str:
    technical = float(row["technical"])
    if technical < 0:
        return "<0"
    if technical == 0:
        return "0"
    return ">0"


def _signal_day_move_band(row: dict[str, object]) -> str:
    move = row.get("signal_daily_change_pct")
    if move is None:
        return "not_captured"
    move = float(move)
    if move < 0:
        return "<0"
    if move < 5:
        return "0-5"
    if move < 9:
        return "5-9"
    return ">=9"


def _feature_bands(rows: list[dict[str, object]]) -> dict[str, list[dict[str, object]]]:
    """Reporting-only feature bands over candidate outcomes; never feeds selection."""
    scored = [row for row in rows if row.get("return_pct") is not None]
    specs = [
        ("setup_penalty", ["0", "0-0.05", "0.05-0.10", ">=0.10"], _setup_penalty_band),
        ("technical", ["<0", "0", ">0"], _technical_band),
        ("signal_day_move", ["<0", "0-5", "5-9", ">=9", "not_captured"], _signal_day_move_band),
    ]
    result: dict[str, list[dict[str, object]]] = {}
    for name, labels, classify in specs:
        grouped: dict[str, list[float]] = {label: [] for label in labels}
        for row in scored:
            grouped[classify(row)].append(float(row["return_pct"]))
        result[name] = [{"band": label, **_summary(grouped[label])} for label in labels]
    return result


def _candidate_outcome_rows(
    candidates: list[PickRow],
    score_tickers: set[str],
    bucketed_picks: list[PickRow],
    prices_by_ticker: dict[str, object],
    limit: int | None = STORED_CANDIDATE_RANKS,
) -> list[dict[str, object]]:
    bucketed_by_ticker = {pick.ticker: pick.selection_bucket for pick in bucketed_picks}
    rows = []
    for rank, pick in enumerate(candidates[:limit], start=1):
        price = prices_by_ticker.get(pick.ticker)
        if price is None or not price.open_price:
            continue
        return_pct = (price.close_price - price.open_price) / price.open_price
        rows.append(
            {
                "ticker": pick.ticker,
                "candidate_rank": rank,
                "score": pick.score,
                "momentum": pick.momentum,
                "volume": pick.volume,
                "technical": pick.technical,
                "fundamental": pick.fundamental,
                "quality": pick.quality,
                "setup_penalty": pick.setup_penalty,
                "selected_score_ranked": 1 if pick.ticker in score_tickers else 0,
                "selected_bucketed": 1 if pick.ticker in bucketed_by_ticker else 0,
                "bucketed_bucket": bucketed_by_ticker.get(pick.ticker),
                "return_pct": round(return_pct, 4),
                "won": 1 if return_pct >= MIN_DAILY_WIN_RETURN else 0,
            }
        )
    return rows


def generate_bucketed_picks(
    settings: Settings,
    as_of: date,
    pick_count: int | None = None,
    ranking_context: RankingContext | None = None,
) -> list[PickRow]:
    ensure_base_state(settings, as_of, dry_run=True)
    ranked, signals, snapshot_id = _ranked_candidate_rows(settings, as_of, ranking_context)
    if not signals or snapshot_id is None:
        return []
    snapshots = {item.ticker: item for item in get_market_snapshots_for_date(settings, as_of)}
    final_pick_count = settings.default_pick_count if pick_count is None else pick_count
    return _strategy_baskets(ranked, snapshots, final_pick_count)["bucketed"]


def daily_summary(
    settings: Settings,
    as_of: date,
    ranking_context: RankingContext | None = None,
) -> str:
    bars = get_prices_for_date(settings, as_of)
    snapshots = get_market_snapshots_for_date(settings, as_of)
    if not bars:
        return "\n".join(
            [
                f"Daily Market Summary - {as_of.isoformat()}",
                "Source: sqlite",
                "No market data found for this date.",
                "Import daily CSV files first with `import-daily-csv --date ...`.",
            ]
        )
    movers = sorted(bars, key=lambda row: (row.close_price - row.open_price) / row.open_price, reverse=True)
    advancers = sum(1 for row in bars if row.close_price > row.open_price)
    decliners = sum(1 for row in bars if row.close_price <= row.open_price)

    lines = [
        f"Daily Market Summary - {as_of.isoformat()}",
        "Source: sqlite",
        "Mode: imported daily CSV",
        "Price Basis: previous close to latest price for CSV imports",
        f"Universe: {len(bars)} stocks | Advancers: {advancers} | Decliners: {decliners}",
        "",
        "Top Close Changes:",
    ]

    for row in movers[:5]:
        close_change = ((row.close_price - row.open_price) / row.open_price) * 100
        lines.append(f"- {row.ticker}: {close_change:+.2f}%")

    if snapshots:
        lines.append("")
        lines.append("Technical Leaders:")
        leaders = [item for item in snapshots if item.technical_daily in {"Güçlü Al", "Al"}][:5]
        if leaders:
            for item in leaders:
                lines.append(f"- {item.company_name}: {item.technical_daily}")
        else:
            lines.append("- No daily technical leaders found")

        ranked_leaders = generate_picks(
            settings,
            as_of,
            pick_count=3,
            dry_run=True,
            ranking_context=ranking_context,
        )
        highlighted = [pick for pick in ranked_leaders if pick.technical > 0 or (pick.fundamental + pick.quality) > 0]
        if highlighted:
            lines.append("")
            lines.append("Signal-Ready Leaders:")
            for pick in highlighted:
                snapshot = next((item for item in snapshots if item.ticker == pick.ticker), None)
                if snapshot is None:
                    continue
                lines.append(
                    f"- {pick.ticker}: Tech {snapshot.technical_daily}/{snapshot.technical_weekly} | "
                    f"Adj {pick.technical + pick.fundamental + pick.quality:+.2f}"
                )

    return "\n".join(lines)


def picks_output(
    settings: Settings,
    as_of: date,
    dry_run: bool = False,
    ranking_context: RankingContext | None = None,
    llm_shadow: LlmShadowRun | None = None,
) -> str:
    picks = generate_picks(
        settings,
        as_of,
        dry_run=dry_run,
        ranking_context=ranking_context,
        llm_shadow=llm_shadow,
    )
    exposure = adaptive_pick_exposure(
        settings,
        get_prices_for_date(settings, as_of),
        before_review_date=as_of,
    )
    snapshots = {item.ticker: item for item in get_market_snapshots_for_date(settings, as_of)}
    coverage = signal_window_coverage(settings, as_of)
    payload = {
        "dry_run": dry_run,
        "chase_penalty": True,
        "signal_date": as_of.isoformat(),
        "target_trade_date": next_trading_session(as_of).isoformat(),
        "market_context": market_context_for_dates(as_of, next_trading_session(as_of)),
        "strategy_pilot": strategy_pilot_payload(
            settings,
            signal_date=as_of,
        ),
        "exposure": exposure,
        "signal_window": coverage.to_payload() if coverage is not None else {"status": "not_available"},
        "picks": [
            {
                "ticker": pick.ticker,
                "score": pick.score,
                "signals": {
                    "momentum": pick.momentum,
                    "volume": pick.volume,
                    "technical": pick.technical,
                    "fundamental": pick.fundamental,
                    "quality": pick.quality,
                    "setup_penalty": pick.setup_penalty,
                    "ma_trend": pick.ma_trend,
                    "liquidity": pick.liquidity,
                },
                "adjustments": {
                    "technical": pick.technical,
                    "fundamental": pick.fundamental,
                    "quality": pick.quality,
                    "setup_penalty": pick.setup_penalty,
                    "market_context_score_penalty": market_context_score_penalty(
                        as_of,
                        snapshots.get(pick.ticker),
                    ),
                    "total_boost": round(pick.technical + pick.fundamental + pick.quality, 4),
                    "net_adjustment": round(pick.technical + pick.fundamental + pick.quality - pick.setup_penalty, 4),
                },
                "selection_bucket": pick.selection_bucket,
                "risk": pick.risk,
                "horizon": pick.horizon,
            }
            for pick in picks
        ],
    }
    return json.dumps(payload, indent=2)


def _pick_summary(pick: PickRow, rank: int) -> dict[str, object]:
    return {
        "ticker": pick.ticker,
        "rank": rank,
        "score": pick.score,
        "setup_penalty": pick.setup_penalty,
        "net_adjustment": round(pick.technical + pick.fundamental + pick.quality - pick.setup_penalty, 4),
        "momentum": pick.momentum,
        "volume": pick.volume,
        "selection_bucket": pick.selection_bucket,
    }


def downside_risk_output(
    settings: Settings,
    as_of: date,
    ranking_context: RankingContext | None = None,
) -> str:
    picks = generate_picks(
        settings,
        as_of,
        dry_run=True,
        ranking_context=ranking_context,
    )
    snapshots = {item.ticker: item for item in get_market_snapshots_for_date(settings, as_of)}
    entries = []
    for rank, pick in enumerate(picks, start=1):
        snapshot = snapshots.get(pick.ticker)
        reasons = []
        daily_change_pct = None
        technical_hourly = None
        if snapshot is None:
            reasons.append("missing_market_snapshot")
        else:
            daily_change_pct = snapshot.daily_change_pct
            technical_hourly = snapshot.technical_hourly
            if daily_change_pct <= -5.0:
                reasons.append("same_day_drop_below_5pct")
            if technical_label_score(technical_hourly) < 0:
                reasons.append("hourly_sell_signal")
        entries.append(
            {
                **_pick_summary(pick, rank),
                "daily_change_pct": daily_change_pct,
                "technical_hourly": technical_hourly,
                "downside_flags": reasons,
                "risk_level": "high" if len(reasons) >= 2 else "medium" if reasons else "low",
            }
        )
    flagged = [entry for entry in entries if entry["downside_flags"]]
    payload = {
        "signal_date": as_of.isoformat(),
        "target_trade_date": next_trading_session(as_of).isoformat(),
        "market_context": market_context_for_dates(as_of, next_trading_session(as_of)),
        "thresholds": {
            "same_day_drop_pct": -5.0,
            "bearish_hourly_labels": ["Sat", "Güçlü Sat"],
        },
        "summary": {
            "pick_count": len(entries),
            "flagged_count": len(flagged),
            "high_risk_count": sum(1 for entry in entries if entry["risk_level"] == "high"),
        },
        "picks": entries,
        "selection_note": "Reporting only; shock-mode score penalties are already reflected in persisted pick selection on tagged signal dates.",
    }
    return json.dumps(payload, indent=2)


def _strategy_review_summary(
    name: str,
    picks: list[PickRow],
    prices_by_ticker: dict[str, object],
) -> dict[str, object]:
    rows = []
    returns = []
    for pick in picks:
        price = prices_by_ticker.get(pick.ticker)
        return_pct = None
        won = None
        if price is not None and price.open_price:
            return_pct = (price.close_price - price.open_price) / price.open_price
            won = return_pct >= MIN_DAILY_WIN_RETURN
            returns.append(return_pct)
        rows.append(
            {
                "ticker": pick.ticker,
                "score": pick.score,
                "selection_bucket": pick.selection_bucket,
                "return": round(return_pct, 4) if return_pct is not None else None,
                "won": won,
            }
        )
    wins = sum(1 for value in returns if value >= MIN_DAILY_WIN_RETURN)
    return {
        "strategy": name,
        "pick_count": len(rows),
        "evaluated_count": len(returns),
        "wins": wins,
        "avg_return": round(sum(returns) / len(returns), 4) if returns else 0.0,
        "win_rate": round(wins / len(returns), 4) if returns else 0.0,
        "picks": rows,
    }


def bucketed_strategy_comparison_output(
    settings: Settings,
    review_date: date,
    ranking_context: RankingContext | None = None,
) -> str:
    signal_date = previous_trading_session(review_date)
    score_picks = generate_picks(
        settings,
        signal_date,
        dry_run=True,
        ranking_context=ranking_context,
        selection_strategy="score_ranked",
    )
    bucketed_picks = generate_bucketed_picks(
        settings,
        signal_date,
        pick_count=len(score_picks),
        ranking_context=ranking_context,
    )
    prices_by_ticker = {bar.ticker: bar for bar in get_prices_for_date(settings, review_date)}
    replays = SnapshotReplays(settings)
    score_tickers = {pick.ticker for pick in score_picks}
    bucketed_tickers = {pick.ticker for pick in bucketed_picks}
    payload = {
        "dry_run": True,
        "chase_penalty": True,
        "signal_date": signal_date.isoformat(),
        "review_date": review_date.isoformat(),
        "market_context": market_context_for_dates(signal_date, review_date),
        "min_win_return": MIN_DAILY_WIN_RETURN,
        "strategies": [
            _strategy_review_summary("score_ranked", score_picks, prices_by_ticker),
            _strategy_review_summary("bucketed", bucketed_picks, prices_by_ticker),
        ],
        "overlap": {
            "shared_count": len(score_tickers & bucketed_tickers),
            "score_ranked_only": sorted(score_tickers - bucketed_tickers),
            "bucketed_only": sorted(bucketed_tickers - score_tickers),
        },
        "variant_comparison": _guarded_report(
            lambda: variant_comparison(settings, review_date, len(score_picks), replays)
        ),
        "cap_comparison": _guarded_report(lambda: cap_comparison(settings, review_date, ranking_context, replays)),
        "selection_note": "Pilot comparison; persisted picks follow the current strategy_pilot selected_strategy.",
    }
    return json.dumps(payload, indent=2)


def _unstretched_basket(
    settings: Settings,
    inputs: RankingInputs,
    ranked: list[PickRow],
    pick_count: int,
) -> list[PickRow]:
    change = ScoreChange(stretched_penalty=False, technical_ceiling=0.0)
    return _rank_inputs(settings, inputs, change)[:pick_count]


def _bucket_slots_basket(slots: BucketSlots) -> Callable[[Settings, RankingInputs, list[PickRow], int], list[PickRow]]:
    def build(settings: Settings, inputs: RankingInputs, ranked: list[PickRow], pick_count: int) -> list[PickRow]:
        return _select_bucketed_picks(ranked, inputs.snapshots, pick_count, slots)

    return build


CURRENT_ALLOCATION = "bucket_slots_current"


def _bucket_slots_variant(name: str, slots: BucketSlots, paired_with: str | None = None) -> ComparisonVariant:
    return ComparisonVariant(
        name=name,
        description=(
            f"Bucketed selection with up to {slots.core_momentum} core_momentum, {slots.breakout_technical} "
            f"breakout_technical, and {slots.coverage_recovery} coverage_recovery slots"
            + (". " if paired_with else " (the operational allocation, rebuilt as the paired control). ")
            + "Bucket conditions, fill order, and score fill are the operational ones; a capped basket stops "
            "filling at the same size."
        ),
        build_basket=_bucket_slots_basket(slots),
        paired_with=paired_with,
    )


# Reporting-only baskets compared with the stored ones. Add a variant here; replay,
# outcome scoring, and coverage reporting are shared.
COMPARISON_VARIANTS = (
    ComparisonVariant(
        name="no_stretched_penalty_no_technical_boost",
        description=(
            "Score-ranked without the setup_penalty parts for weekly >= 20%, monthly >= 30%, and "
            "daily >= 8% with weekly >= 15%, and with the technical boost capped at 0 (negative "
            "technical adjustments stay). Every other score component is unchanged."
        ),
        build_basket=_unstretched_basket,
    ),
    # Slot allocations (#91); each compares with the operational one at the same basket size.
    _bucket_slots_variant(CURRENT_ALLOCATION, OPERATIONAL_BUCKET_SLOTS),
    _bucket_slots_variant("bucket_slots_1_2_2", BucketSlots(1, 2, 2), CURRENT_ALLOCATION),
    _bucket_slots_variant("bucket_slots_0_3_2", BucketSlots(0, 3, 2), CURRENT_ALLOCATION),
)
VARIANT_WINDOW_SESSIONS = 20


def _replay_inputs(
    settings: Settings, signal_date: date, snapshot_id: int | None, *, cut_other_companies: bool = True
) -> RankingInputs | None:
    """Ranking inputs rebuilt from one exact signal snapshot, or None when unavailable.

    ``cut_other_companies=False`` rebuilds them as rankings stored before #112 read them.
    """
    if snapshot_id is None:
        return None
    history, snapshots, history_dates = get_point_in_time_market_data(settings, snapshot_id, SIGNAL_HISTORY_BARS)
    fade_dates = set(history_dates[:FADE_HISTORY_BARS])
    if not history:
        return None
    if cut_other_companies:
        history = own_price_history(settings, history, max_snapshot_id=snapshot_id)
    return RankingInputs(
        as_of=signal_date,
        signals=_signals_from_history(settings, signal_date, history),
        latest_prices={bar.ticker: bar for bar in history if bar.date == signal_date},
        snapshots={item.ticker: item for item in snapshots},
        fade_history=group_bars_by_ticker([bar for bar in history if bar.date in fade_dates]),
        weights=_ranking_weights(settings, signal_date),
    )


class SnapshotReplays:
    """Replayed inputs and current-rule rankings, shared by the comparisons of one report.

    Create one per report, with that report's settings, and drop it afterwards, so it never serves state from before a write.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._inputs: dict[tuple[date, int | None], RankingInputs | None] = {}
        self._rankings: dict[tuple[date, int | None], list[PickRow]] = {}

    def inputs(self, signal_date: date, snapshot_id: int | None) -> RankingInputs | None:
        key = (signal_date, snapshot_id)
        if key not in self._inputs:
            self._inputs[key] = _replay_inputs(self._settings, signal_date, snapshot_id)
        return self._inputs[key]

    def ranked(self, signal_date: date, snapshot_id: int | None) -> list[PickRow]:
        """Ranking under the current rules; only for a snapshot whose ``inputs`` exist."""
        key = (signal_date, snapshot_id)
        if key not in self._rankings:
            self._rankings[key] = _rank_inputs(self._settings, self.inputs(signal_date, snapshot_id))
        return self._rankings[key]


def _paired_with_base(
    settings: Settings,
    base_name: str,
    history: list[tuple[ReviewedSession, list[dict[str, object]]]],
    base_history: list[tuple[ReviewedSession, list[dict[str, object]]]],
) -> dict[str, object]:
    """Paired stats against another variant over sessions where both baskets are fully scored."""
    scored: list[tuple[list[dict[str, object]], list[dict[str, object]]]] = []
    left_out = []
    different = 0
    for (session, entries), (_, base_entries) in zip(history, base_history, strict=True):
        different += {entry["ticker"] for entry in entries} != {entry["ticker"] for entry in base_entries}
        missing = sorted({str(e["ticker"]) for e in [*base_entries, *entries] if e["missing_outcome"] is not None})
        if missing or not entries or len(entries) != len(base_entries):
            left_out.append({"signal_date": session.signal_date, "missing_outcomes": missing})
        else:
            scored.append((base_entries, entries))
    full = settings.default_pick_count
    return {
        "base": base_name,
        "sessions_with_different_picks": different,
        "all_sizes": paired_basket_stats(scored),
        "full_size": paired_basket_stats([pair for pair in scored if len(pair[0]) >= full]),
        "capped": paired_basket_stats([pair for pair in scored if len(pair[0]) < full]),
        "left_out_sessions": left_out,
    }


def variant_comparison(
    settings: Settings,
    review_date: date,
    pick_count: int,
    snapshot_replays: SnapshotReplays | None = None,
) -> dict[str, object]:
    """Reporting-only variant baskets and their outcome stats (#65, #91). Writes nothing.

    Each reviewed session is re-ranked from its exact signal snapshot and scored only
    from that review's stored outcomes, deep ones included (#98); reviews after ``review_date`` are
    excluded. ``pick_count`` sizes the basket only when the session has no stored review.
    """
    source = snapshot_replays or SnapshotReplays(settings)
    signal_date = previous_trading_session(review_date)
    stored = reviewed_sessions(
        get_candidate_outcomes(
            settings,
            limit_sessions=VARIANT_WINDOW_SESSIONS,
            # Next calendar day, not next session: a stored weekend review (136) is later data.
            before_review_date=review_date + timedelta(days=1),
            include_deep=True,
        ),
        get_published_pick_counts(settings),
    )
    replays: list[tuple[ReviewedSession, RankingInputs, list[PickRow]]] = []
    skipped: list[str] = []
    for session in stored:
        key = (date.fromisoformat(session.signal_date), session.signal_snapshot_id)
        inputs = source.inputs(*key)
        if inputs is None or session.pick_count == 0:
            skipped.append(session.signal_date)
            continue
        replays.append((session, inputs, source.ranked(*key)))
    current_key = (signal_date.isoformat(), review_date.isoformat())
    current: tuple[ReviewedSession | None, RankingInputs, list[PickRow]] | None = next(
        (replay for replay in replays if (replay[0].signal_date, replay[0].review_date) == current_key),
        None,
    )
    review_stored = get_review_run(settings, signal_date, review_date) is not None
    if current is None and not review_stored:
        key = (signal_date, get_latest_snapshot_id(settings, signal_date))
        inputs = source.inputs(*key)
        if inputs is not None:
            current = (None, inputs, source.ranked(*key))

    def entries_for(
        variant: ComparisonVariant,
        replay: tuple[ReviewedSession | None, RankingInputs, list[PickRow]],
    ) -> list[dict[str, object]]:
        session, inputs, ranked = replay
        size = session.pick_count if session is not None else pick_count
        ranks = {pick.ticker: rank for rank, pick in enumerate(ranked, start=1)}
        return basket_entries(variant.build_basket(settings, inputs, ranked, size), ranks, session)

    variants = []
    histories: dict[str, list[tuple[ReviewedSession, list[dict[str, object]]]]] = {}
    for variant in COMPARISON_VARIANTS:
        history = [(replay[0], entries_for(variant, replay)) for replay in replays]
        histories[variant.name] = history
        variants.append(
            {
                "name": variant.name,
                "description": variant.description,
                "basket": entries_for(variant, current) if current is not None else [],
                "history": outcome_stats(len(history), [entry["return"] for _, entries in history for entry in entries]),
                "missing_outcome_picks": [
                    {
                        "signal_date": session.signal_date,
                        "ticker": entry["ticker"],
                        "operational_rank": entry["operational_rank"],
                        "reason": entry["missing_outcome"],
                    }
                    for session, entries in history
                    for entry in entries
                    if entry["missing_outcome"] is not None
                ],
                **(
                    {"paired": _paired_with_base(settings, variant.paired_with, history, histories[variant.paired_with])}
                    if variant.paired_with is not None
                    else {}
                ),
            }
        )
    sessions = [replay[0] for replay in replays]
    return {
        "reporting_only": True,
        "signal_date": signal_date.isoformat(),
        "review_date": review_date.isoformat(),
        "outcome_status": (
            "reviewed_evidence_unavailable"
            if current is None and review_stored
            else "signal_snapshot_unavailable"
            if current is None
            else "no_persisted_review"
            if current[0] is None
            else "reviewed"
        ),
        "window": {
            "session_limit": VARIANT_WINDOW_SESSIONS,
            "sessions": len(sessions),
            "first_signal_date": sessions[0].signal_date if sessions else None,
            "last_signal_date": sessions[-1].signal_date if sessions else None,
            "skipped_signal_dates": skipped,
            # Sessions whose review also stored outcomes below rank 50 (#98).
            "deep_outcome_sessions": sum(1 for session in sessions if session.has_deep_outcomes),
            # Sessions whose stored ranks and scores today's operational scoring reproduces.
            "replay_matched_sessions": sum(1 for session, _, ranked in replays if replay_matches(session, ranked)),
        },
        "stored_baskets": {
            "score_ranked": stored_selection_stats(sessions, "selected_score_ranked"),
            "bucketed": stored_selection_stats(sessions, "selected_bucketed"),
        },
        "variants": variants,
        "note": (
            "Reporting only; never feeds scoring, selection, weights, or the pilot. Outcomes come from "
            "review-owned stored outcomes: reviews stored before issue #98 hold only the top 50 operational ranks, "
            "newer ones cover every ranked candidate with a review price (deep_outcome_sessions). Figures pooling both kinds are not like for "
            "like: deep picks are scored almost only in the newer sessions. A pick without "
            "a stored outcome is listed as missing and left out of win rate and average return. Returns run "
            "previous close to close and include the overnight gap; no open-to-close return is captured for "
            "variant picks. Paired stats use the same basket size on both sides, weight each session equally, and "
            "leave out sessions where either basket has a missing outcome, which is not random. The bucket_slots "
            "allocations were chosen after seeing signal dates up to 2026-12-18, so results on those sessions are "
            "partly in-sample."
        ),
    }


# From this signal date rolling top 3 could cap a basket only after passing the #43 gate.
TOP_THREE_GATE_START = date(2026, 12, 21)
CAP_REASONS = ("weak_breadth_cap_2", "weak_breadth_cap_3", "rolling_top_3")


@dataclass(frozen=True)
class CappedSession:
    """One capped session with the capped and full-size baskets, or why there are none."""

    basket: ReviewedBasket
    cap_reason: str | None = None
    advancer_ratio: float | None = None
    scoring: str | None = None
    not_rebuilt: str | None = None
    capped: tuple[dict[str, object], ...] = ()
    full: tuple[dict[str, object], ...] = ()

    @property
    def missing(self) -> list[dict[str, object]]:
        return [
            {"ticker": entry["ticker"], "reason": entry["missing_outcome"]}
            for entry in self.full
            if entry["missing_outcome"] is not None
        ]


def _known_scoring_rules(settings: Settings) -> tuple[tuple[str, Settings], ...]:
    """Operational scoring rules that stored rankings may come from, newest first."""
    return (
        ("current", settings),
        # Reviews up to 2026-09-16 predate the fade-then-rechase penalty (#21).
        (
            "before_fade_then_rechase",
            replace(settings, fade_then_rechase_penalty=0.0, fade_then_rechase_breadth_extra=0.0),
        ),
    )


def _reproduced_ranking(
    settings: Settings,
    inputs: RankingInputs,
    session: ReviewedSession,
    replays: SnapshotReplays,
) -> tuple[str, list[PickRow]] | None:
    """The full ranking under the rule that reproduces every stored rank and score, or None.

    Stored candidates hold no liquidity, and stop at rank 50 in reviews from before #98, so
    baskets come from this replay of the exact snapshot rather than from the stored rows.
    """
    for name, rules in _known_scoring_rules(settings):
        ranked = (
            replays.ranked(inputs.as_of, session.signal_snapshot_id)
            if rules is settings
            else _rank_inputs(rules, inputs)
        )
        if replay_matches(session, ranked):
            return name, ranked
    # Rankings stored before #112 also read bars of another company on the same ticker.
    uncut = _replay_inputs(settings, inputs.as_of, session.signal_snapshot_id, cut_other_companies=False)
    if uncut is None or (uncut.signals == inputs.signals and uncut.fade_history == inputs.fade_history):
        return None
    for name, rules in _known_scoring_rules(settings):
        ranked = _rank_inputs(rules, uncut)
        if replay_matches(session, ranked):
            return "before_company_history_cut" if name == "current" else name, ranked
    return None


def _cap_reason(
    settings: Settings,
    signal_date: date,
    breadth: dict[str, object],
    pick_count: int,
) -> str | None:
    """Why a basket was capped at ``pick_count``, from evidence before its session."""
    breadth_cap = int(breadth["pick_count_cap"])
    if breadth_cap < settings.default_pick_count:
        return f"weak_breadth_cap_{breadth_cap}" if pick_count == breadth_cap else None
    if pick_count != 3:
        return None
    outcomes = get_candidate_outcomes(settings, limit_sessions=20, before_review_date=signal_date)
    if _rolling_top_three_averages(outcomes) is None:
        return None
    if signal_date >= TOP_THREE_GATE_START and not top_three_evidence_gate(outcomes)["passed"]:
        return None
    return "rolling_top_3"


def _rebuild_capped_session(
    settings: Settings,
    basket: ReviewedBasket,
    session: ReviewedSession | None,
    replays: SnapshotReplays,
) -> CappedSession:
    signal_date = date.fromisoformat(basket.signal_date)
    inputs = replays.inputs(signal_date, basket.signal_snapshot_id)
    if inputs is None:
        return CappedSession(basket, not_rebuilt="signal_snapshot_unavailable")
    breadth = market_breadth_exposure(settings, inputs.latest_prices.values())
    known = CappedSession(
        basket,
        cap_reason=_cap_reason(settings, signal_date, breadth, basket.pick_count),
        advancer_ratio=breadth["advancer_ratio"],
    )
    if basket.changed_after_review:
        return replace(known, not_rebuilt="published_basket_changed_after_review")
    if session is None:
        return replace(known, not_rebuilt="no_candidate_outcomes")
    if known.cap_reason is None:
        return replace(known, not_rebuilt="cap_reason_unknown")
    reproduced = _reproduced_ranking(settings, inputs, session, replays)
    if reproduced is None:
        return replace(known, not_rebuilt="stored_ranking_not_reproduced")
    scoring, ranked = reproduced
    capped = _strategy_baskets(ranked, inputs.snapshots, basket.pick_count)[basket.strategy]
    if {pick.ticker: pick.selection_bucket for pick in capped} != basket.buckets:
        return replace(known, not_rebuilt="published_basket_not_reproduced")
    full = _strategy_baskets(ranked, inputs.snapshots, settings.default_pick_count)[basket.strategy]
    ranks = {pick.ticker: rank for rank, pick in enumerate(ranked, start=1)}
    return replace(
        known,
        scoring=scoring,
        capped=tuple(basket_entries(capped, ranks, session, basket.returns)),
        full=tuple(basket_entries(full, ranks, session, basket.returns)),
    )


def _unreviewed_cap_session(
    settings: Settings,
    signal_date: date,
    ranking_context: RankingContext | None,
) -> dict[str, object]:
    """Regenerated baskets for a session without a persisted review: shown, never scored."""
    picks = generate_picks(settings, signal_date, dry_run=True, ranking_context=ranking_context)
    if not picks:
        return {"status": "no_picks"}
    strategy = basket_strategy(pick.selection_bucket for pick in picks)
    current: dict[str, object] = {"status": "not_capped", "strategy": strategy, "pick_count": len(picks)}
    if len(picks) >= settings.default_pick_count:
        return current
    ranked, _, _ = _ranked_candidate_rows(settings, signal_date, ranking_context)
    snapshots = {item.ticker: item for item in get_market_snapshots_for_date(settings, signal_date)}
    breadth = market_breadth_exposure(settings, get_prices_for_date(settings, signal_date))
    ranks = {pick.ticker: rank for rank, pick in enumerate(ranked, start=1)}
    full = _strategy_baskets(ranked, snapshots, settings.default_pick_count)[strategy]
    return {
        **current,
        "status": "no_persisted_review",
        "cap_reason": _cap_reason(settings, signal_date, breadth, len(picks)),
        "advancer_ratio": breadth["advancer_ratio"],
        "scoring": "current",
        "capped": basket_entries(picks, ranks, None),
        "full": basket_entries(full, ranks, None),
    }


def _reviewed_cap_session(basket: ReviewedBasket, rebuilt: CappedSession | None) -> dict[str, object]:
    current: dict[str, object] = {"strategy": basket.strategy, "pick_count": basket.pick_count}
    if rebuilt is None:
        return {"status": "not_capped" if basket.pick_count else "no_picks", **current}
    current.update(cap_reason=rebuilt.cap_reason, advancer_ratio=rebuilt.advancer_ratio)
    if rebuilt.not_rebuilt is not None:
        return {"status": "not_rebuilt", "reason": rebuilt.not_rebuilt, **current}
    return {
        "status": "incomplete_outcomes" if rebuilt.missing else "scored",
        **current,
        "scoring": rebuilt.scoring,
        "result": None if rebuilt.missing else _capped_vs_full([rebuilt]),
        "capped": list(rebuilt.capped),
        "full": list(rebuilt.full),
    }


def _capped_vs_full(sessions: list[CappedSession]) -> dict[str, object]:
    stats = paired_basket_stats([(session.capped, session.full) for session in sessions])
    return {
        "capped": stats["base"],
        "full": stats["alternative"],
        "full_minus_capped": stats["mean_difference"],
        "full_better": stats["alternative_better"],
        "capped_better": stats["base_better"],
        "ties": stats["ties"],
        "t_stat": stats["t_stat"],
    }


def cap_comparison(
    settings: Settings,
    review_date: date,
    ranking_context: RankingContext | None = None,
    snapshot_replays: SnapshotReplays | None = None,
) -> dict[str, object]:
    """Reporting-only capped basket vs the same strategy's full-size basket (#93). Writes nothing.

    Covers every review up to ``review_date``. A capped session is compared only when a
    replay of its exact signal snapshot reproduces both the stored ranking and the
    published basket; every other capped session is listed with its reason.
    """
    replays = snapshot_replays or SnapshotReplays(settings)
    signal_date = previous_trading_session(review_date)
    through = review_date + timedelta(days=1)
    baskets = reviewed_baskets(get_reviewed_basket_rows(settings, review_date))
    # Every stored session: SQLite reads a negative LIMIT as no limit.
    outcomes = reviewed_sessions(
        get_candidate_outcomes(settings, limit_sessions=-1, before_review_date=through, include_deep=True)
    )
    session_by_review = {session.review_run_id: session for session in outcomes}
    capped = {
        basket.review_run_id: _rebuild_capped_session(
            settings, basket, session_by_review.get(basket.review_run_id), replays
        )
        for basket in baskets
        if 0 < basket.pick_count < settings.default_pick_count
    }
    current_basket = next(
        (
            basket
            for basket in baskets
            if (basket.signal_date, basket.review_date) == (signal_date.isoformat(), review_date.isoformat())
        ),
        None,
    )
    rebuilt = [session for session in capped.values() if session.not_rebuilt is None]
    scored = [session for session in rebuilt if not session.missing]

    def history_row(reason: str) -> dict[str, object]:
        group = [session for session in scored if session.cap_reason == reason]
        strategies: dict[str, int] = {}
        for session in group:
            strategies[session.basket.strategy] = strategies.get(session.basket.strategy, 0) + 1
        return {
            "cap_reason": reason,
            "capped_sessions": sum(1 for session in capped.values() if session.cap_reason == reason),
            "scored_sessions": len(group),
            "strategies": strategies,
            **_capped_vs_full(group),
        }

    return {
        "reporting_only": True,
        "signal_date": signal_date.isoformat(),
        "review_date": review_date.isoformat(),
        "full_pick_count": settings.default_pick_count,
        "current": (
            _reviewed_cap_session(current_basket, capped.get(current_basket.review_run_id))
            if current_basket is not None
            else _unreviewed_cap_session(settings, signal_date, ranking_context)
        ),
        "history": {
            "reviewed_sessions": len(baskets),
            "undersized_sessions": len(capped),
            # Undersized sessions whose review also stored outcomes below rank 50 (#98).
            "deep_outcome_sessions": sum(
                1 for owner in capped if owner in session_by_review and session_by_review[owner].has_deep_outcomes
            ),
            "rebuilt_sessions": len(rebuilt),
            "scored_sessions": len(scored),
            "by_cap_reason": [history_row(reason) for reason in CAP_REASONS],
            "all_scored": _capped_vs_full(scored),
            "not_rebuilt": [
                {
                    "signal_date": session.basket.signal_date,
                    "review_date": session.basket.review_date,
                    "pick_count": session.basket.pick_count,
                    "cap_reason": session.cap_reason,
                    "reason": session.not_rebuilt,
                }
                for session in capped.values()
                if session.not_rebuilt is not None
            ],
            "incomplete_outcomes": [
                {
                    "signal_date": session.basket.signal_date,
                    "review_date": session.basket.review_date,
                    "cap_reason": session.cap_reason,
                    "missing": session.missing,
                }
                for session in rebuilt
                if session.missing
            ],
        },
        "note": (
            "Reporting only; never changes the cap, scoring, selection, weights, or the pilot. Average returns "
            "weight each scored session equally; win rates pool picks. Sessions that were not rebuilt or lack a "
            "stored outcome are left out, and that is not random: reviews stored before issue #98 hold "
            "only the top 50 ranks, newer ones cover every ranked candidate with a review price "
            "(deep_outcome_sessions). Figures pooling both kinds are not like for like: deep picks are scored almost "
            "only in the newer sessions. The "
            "stored basket confirms only the capped picks; the added picks come from replaying the signal snapshot. "
            "Average return ignores the lower total exposure a "
            "smaller basket is meant to give. CSV returns run previous close to close and include the overnight "
            "gap. Small, non-contiguous samples; a t-stat near 2 on one of several groups can be chance."
        ),
    }


def _guarded_report(build: Callable[[], dict[str, object]]) -> dict[str, object]:
    # Evidence only, printed after `routine` has persisted everything; never stop the routine.
    try:
        return build()
    except Exception as exc:  # noqa: BLE001
        return {"reporting_only": True, "outcome_status": "error", "error": f"{type(exc).__name__}: {exc}"}


def universe_guardrail_output(settings: Settings) -> str:
    """Read-only rolling excess-vs-universe guardrail for ``routine`` (#42).

    Reads stored benchmarks only and never switches strategy."""
    with connect(settings) as conn:
        rows = review_benchmark_rows_conn(conn)
        state = conn.execute(
            "SELECT status FROM strategy_pilot_state WHERE pilot_name = ?",
            (PILOT_NAME,),
        ).fetchone()
    guardrail = evaluate_universe_guardrail(
        [benchmark_session(row) for row in rows],
        str(state["status"]) if state is not None else None,
    )
    return guardrail_text(guardrail)


def llm_shadow_pilot_output(
    settings: Settings,
    signal_date: date,
    llm_shadow: LlmShadowRun | None = None,
) -> str:
    """Read-only report of the LLM shadow pilot for one signal date.

    Shows this snapshot's stored run (reasoning text is stored but not
    printed) and cumulative paired evidence since the pilot started. A skip
    reason from ``llm_shadow`` is shown even though nothing was stored.
    """
    model_id = settings.llm_model
    pilot_name = llm_pilot_name(model_id, PROMPT_VERSION)
    snapshot_id = get_latest_snapshot_id(settings, signal_date)
    stored = (
        get_llm_strategy_run(settings, snapshot_id, model_id, PROMPT_VERSION)
        if snapshot_id is not None
        else None
    )
    skip_reason = None
    skip_detail = None
    outcome = None
    if llm_shadow is not None and llm_shadow.signal_date in (None, signal_date):
        outcome = llm_shadow.outcome
        skip_reason = llm_shadow.skip_reason
        skip_detail = llm_shadow.skip_detail
    if stored is None:
        run: dict[str, object] = {
            "status": "skipped",
            "skip_reason": skip_reason or ("no_snapshot" if snapshot_id is None else "not_run"),
        }
        if skip_detail:
            run["skip_detail"] = skip_detail
    else:
        client = dict(stored["request_params"].get("client") or {})
        run = {
            "status": stored["status"],
            "reused": outcome == "reused",
            "reuse_reason": llm_shadow.reuse_reason if outcome == "reused" and llm_shadow is not None else None,
            "reused_from_run_id": client.get("reused_from_run_id"),
            "picks": [
                {"ticker": pick["ticker"], "rank": pick["rank"]}
                for pick in (stored["parsed_picks"] or [])
            ],
            "prompt_tokens": stored["prompt_tokens"],
            "completion_tokens": stored["completion_tokens"],
            "cost_usd": stored["cost_usd"],
            "latency_ms": stored["latency_ms"],
            "finish_reason": client.get("finish_reason"),
            "error_message": stored["error_message"],
        }
        if skip_reason:
            run["skip_reason"] = skip_reason
            if skip_detail:
                run["skip_detail"] = skip_detail

    state = get_strategy_pilot_state_named(settings, pilot_name)
    if state is None:
        evidence: dict[str, object] = {"status": "not_started"}
    else:
        started = date.fromisoformat(str(state["started_signal_date"]))
        evaluation = evaluate_llm_shadow_sessions(
            get_strategy_pilot_sessions(settings, pilot_name, since_signal_date=started)
        )
        evidence = {
            "status": state["status"],
            "started_signal_date": started.isoformat(),
            "sessions": evaluation.sessions,
            "llm_session_wins": evaluation.llm_session_wins,
            "quant_compounded_return": evaluation.quant_compounded_return,
            "llm_compounded_return": evaluation.llm_compounded_return,
            "compounded_edge": evaluation.compounded_edge,
            "incomplete_sessions": evaluation.incomplete_sessions,
            "unpaired_sessions": evaluation.unpaired_sessions,
        }
    payload = {
        "shadow": True,
        "signal_date": signal_date.isoformat(),
        "target_trade_date": next_trading_session(signal_date).isoformat(),
        "model_id": model_id,
        "prompt_version": PROMPT_VERSION,
        "pilot_name": pilot_name,
        "signal_snapshot_id": snapshot_id,
        "run": run,
        "evidence": evidence,
        "note": "Shadow evidence only; operational picks are the quant basket.",
    }
    return json.dumps(payload, indent=2)


def classify_missed_mover(
    settings: Settings,
    mover: dict[str, object],
    candidate: tuple[int, PickRow] | None = None,
) -> tuple[str, str]:
    signed_return = float(mover["close_change_return"])
    close_change_return = abs(signed_return)
    traded_value = float(mover["close_price"]) * float(mover["volume"])
    if traded_value < settings.low_liquidity_threshold:
        return "non_actionable", "low_liquidity"
    if close_change_return > settings.max_abs_momentum:
        return "non_actionable", "extreme_volatility"
    if candidate is not None:
        rank, pick = candidate
        if (
            signed_return >= settings.limit_up_like_return_pct / 100.0
            and pick.setup_penalty >= settings.setup_penalized_limit_up_min_penalty
            and rank > settings.setup_penalized_limit_up_min_rank
        ):
            return "non_actionable", "setup_penalized_limit_up"
    return "actionable", "not_selected_by_score"


def _pick_result_rows(picks: list[PickRow], prices_by_ticker: dict[str, object], target_date: date) -> list[dict[str, object]]:
    rows = []
    for pick in picks:
        price = prices_by_ticker.get(pick.ticker)
        if price is None:
            continue
        rows.append(
            {
                "signal_date": pick.date.isoformat(),
                "target_date": target_date.isoformat(),
                "ticker": pick.ticker,
                "score": pick.score,
                "selection_bucket": pick.selection_bucket,
                "open_price": price.open_price,
                "close_price": price.close_price,
            }
        )
    return rows


def _review_strategy_version(rows: list[dict[str, object]]) -> str:
    for row in rows:
        selection_bucket = row.get("selection_bucket")
        if selection_bucket and selection_bucket != "score_ranked":
            return f"{PILOT_NAME}:bucketed"
    return "score-v1"


def _candidate_rankings(
    settings: Settings,
    signal_date: date,
    ranking_context: RankingContext | None = None,
) -> dict[str, tuple[int, PickRow]]:
    candidates = rank_candidates(settings, signal_date, ranking_context=ranking_context)
    return {pick.ticker: (rank, pick) for rank, pick in enumerate(candidates, start=1)}


def _attribution_for_pick(
    settings: Settings,
    candidate: tuple[int, PickRow] | None,
    effective_pick_count: int | None = None,
    mover_return: float | None = None,
) -> dict[str, object]:
    if candidate is None:
        return {
            "data_status": "not_in_current_ranked_candidates",
            "candidate_rank": None,
            "selection_note": "No recomputed candidate in the signal-date top ranks; check price history, liquidity filters, mapping, or ranking cutoff.",
        }

    rank, pick = candidate
    active_cutoff = effective_pick_count or settings.default_pick_count
    is_miss = mover_return is not None
    limit_up_like = is_miss and mover_return >= settings.limit_up_like_return_pct / 100.0
    if (
        is_miss
        and limit_up_like
        and pick.setup_penalty >= settings.setup_penalized_limit_up_min_penalty
        and rank > settings.setup_penalized_limit_up_min_rank
    ):
        note = "setup_penalized_limit_up"
    elif is_miss and settings.default_pick_count < rank <= settings.near_cutoff_max_rank:
        note = "near_cutoff"
    elif active_cutoff < rank <= settings.default_pick_count:
        note = "excluded_by_breadth_cap"
    elif rank <= active_cutoff:
        note = "penalized_by_setup_context" if pick.setup_penalty > 0 else "inside_top_pick_cutoff"
    elif pick.setup_penalty > 0:
        note = "penalized_by_setup_context"
    else:
        note = "below_top_pick_cutoff"
    return {
        "data_status": "ranked_candidate",
        "candidate_rank": rank,
        "selection_note": note,
        "signals": {
            "momentum": pick.momentum,
            "volume": pick.volume,
            "technical": pick.technical,
            "fundamental": pick.fundamental,
            "quality": pick.quality,
            "setup_penalty": pick.setup_penalty,
            "ma_trend": pick.ma_trend,
            "liquidity": pick.liquidity,
        },
        "adjustments": {
            "total_boost": round(pick.technical + pick.fundamental + pick.quality, 4),
            "net_adjustment": round(pick.technical + pick.fundamental + pick.quality - pick.setup_penalty, 4),
        },
        "selection_bucket": pick.selection_bucket,
    }


def _reviewed_pick_entries(
    settings: Settings,
    rows: list[dict[str, object]],
    candidate_rankings: dict[str, tuple[int, PickRow]],
    effective_pick_count: int | None = None,
) -> list[dict[str, object]]:
    entries = []
    for row in rows:
        open_price = float(row["open_price"])
        close_price = float(row["close_price"])
        return_pct = (close_price - open_price) / open_price if open_price else 0.0
        entries.append(
            {
                "ticker": row["ticker"],
                "score": round(float(row["score"]), 4),
                "selection_bucket": row.get("selection_bucket", "unknown") if isinstance(row, dict) else "unknown",
                "return": round(return_pct, 4),
                "won": return_pct >= MIN_DAILY_WIN_RETURN,
                "attribution": _attribution_for_pick(
                    settings,
                    candidate_rankings.get(row["ticker"]),
                    effective_pick_count,
                ),
            }
        )
    return entries


def next_review_weights(current: Weights, avg_return: float, win_rate: float, missed_actionable_count: int) -> Weights:
    momentum = current.momentum_weight
    if avg_return > 0 and win_rate >= 0.6:
        momentum += 0.02
    elif avg_return < 0 or win_rate < 0.4:
        momentum -= 0.03

    if missed_actionable_count >= 5:
        momentum -= 0.02
    elif missed_actionable_count <= 1 and avg_return > 0:
        momentum += 0.01

    momentum = round(min(max(momentum, 0.4), 0.8), 2)
    return Weights(
        date=current.date,
        momentum_weight=momentum,
        volume_weight=round(1.0 - momentum, 2),
    )


def rolling_review_weights(current: Weights, sessions: list[object], min_sessions: int = 5) -> Weights:
    rows = [dict(row) for row in sessions]
    if len(rows) < min_sessions:
        return current
    avg_return = sum(float(row["avg_return"]) for row in rows) / len(rows)
    avg_win_rate = sum(float(row["win_rate"]) for row in rows) / len(rows)
    momentum = current.momentum_weight
    if avg_return > 0.01 and avg_win_rate >= 0.5:
        momentum += 0.02
    elif avg_return < 0 or avg_win_rate < 0.35:
        momentum -= 0.02
    momentum = round(min(max(momentum, 0.4), 0.8), 2)
    return Weights(
        date=current.date,
        momentum_weight=momentum,
        volume_weight=round(1.0 - momentum, 2),
    )


def review_evidence_conflict_message(
    signal_date: date,
    review_date: date,
    conflicts: Iterable[Mapping[str, object]],
    *,
    cli_hint: bool = True,
) -> str:
    """Explain why a persisted review is refused.

    ``cli_hint`` appends the ``review --dry-run`` command; callers without a
    terminal (the Data & Runs preview) leave it off and add their own pointer.
    """
    signal_text = signal_date.isoformat()
    review_text = review_date.isoformat()
    clauses: list[str] = []
    review_date_taken = False
    signal_basket_taken = False
    for row in conflicts:
        existing = f"existing review {row['id']} ({row['as_of_date']} -> {row['review_date']})"
        if row["review_date"] == review_text:
            review_date_taken = True
            clauses.append(f"{existing} already covers review date {review_text} from another signal date")
        else:
            signal_basket_taken = True
            clauses.append(f"{existing} already reviewed signal date {signal_text} against another review date")
    consequences: list[str] = []
    if review_date_taken:
        consequences.append("add conflicting evidence and overwrite stored weights")
    if signal_basket_taken:
        consequences.append("review the same signal basket a second time")
    message = (
        f"Refusing to persist review {signal_text} -> {review_text}: "
        + "; ".join(clauses)
        + ". Persisting would "
        + " and ".join(consequences)
        + "."
    )
    if cli_hint:
        message += f" Use review --date {review_text} --dry-run to inspect."
    return message


def non_session_review_message(review_date: date) -> str:
    return (
        f"Refusing to persist a review for review date {review_date.isoformat()}: "
        "it is not an open trading session. Reviews are recorded only on trading sessions."
    )


class ReviewEvidenceConflict(Exception):
    """A persisted review would contradict a stored review on one side of its key."""

    def __init__(
        self,
        signal_date: date,
        review_date: date,
        conflicts: Iterable[Mapping[str, object]],
    ) -> None:
        self.signal_date = signal_date
        self.review_date = review_date
        self.conflicts = list(conflicts)
        super().__init__(self.message())

    def message(self, *, cli_hint: bool = True) -> str:
        return review_evidence_conflict_message(
            self.signal_date,
            self.review_date,
            self.conflicts,
            cli_hint=cli_hint,
        )


class ReviewDateNotTradingSession(ReviewEvidenceConflict):
    """A persisted review was requested for a weekend or market-holiday review date."""

    def __init__(self, signal_date: date, review_date: date) -> None:
        super().__init__(signal_date, review_date, [])

    def message(self, *, cli_hint: bool = True) -> str:
        return non_session_review_message(self.review_date)


def check_review_evidence(settings: Settings, review_date: date) -> None:
    """Raise ReviewEvidenceConflict before a persisted review could add bad evidence.

    The signal date is derived exactly as review_output derives it.

    - A review date that is not an open trading session is refused outright:
      it would close the signal snapshot's pilot basket with no outcomes (so
      the real next-session review skips it) or, when a snapshot is stored
      under that date, write a weekend or holiday review row.
    - A review already stored on the exact (signal date, review date) key is
      the idempotent rerun: persist_review_bundle returns early and pilot
      outcomes are written once per signal snapshot, so it passes even when a
      conflicting row also exists.
    - Otherwise review identity is unique on (signal date, review date), but
      the review bundle also upserts weights on the review date and pilot
      outcomes on the signal snapshot, so a different key that shares either
      date must not persist.
    """
    signal_date = previous_trading_session(review_date)
    if not is_trading_session(review_date):
        raise ReviewDateNotTradingSession(signal_date, review_date)
    if get_review_run(settings, signal_date, review_date) is not None:
        return
    conflicts = get_conflicting_review_runs(settings, signal_date, review_date)
    if conflicts:
        raise ReviewEvidenceConflict(signal_date, review_date, conflicts)


def review_output(
    settings: Settings,
    as_of: date,
    dry_run: bool = False,
    ranking_context: RankingContext | None = None,
) -> str:
    review_date = as_of
    signal_date = previous_trading_session(review_date)
    if not dry_run:
        # Refuse before any other read or write so a blocked run leaves the
        # database exactly as it was.
        check_review_evidence(settings, review_date)
    ensure_base_state(settings, as_of, dry_run=dry_run)
    generated_picks = generate_picks(
        settings,
        signal_date,
        dry_run=True,
        ranking_context=ranking_context,
    )

    # A ticker_map correction between the two snapshots: the signal-date pick or
    # candidate is another company, so this session's return is not its outcome (#112).
    other_company = tickers_with_another_company(settings, signal_date, review_date)
    if dry_run:
        target_prices = {bar.ticker: bar for bar in get_prices_for_date(settings, review_date)}
        recent = _pick_result_rows(generated_picks, target_prices, review_date)
    else:
        recent = get_pick_results(settings, signal_date, review_date)
    recent_rows = [dict(row) for row in recent if row["ticker"] not in other_company]
    signal_prices = get_prices_for_date(settings, signal_date)
    effective_pick_count = adaptive_default_pick_count(
        settings,
        signal_prices,
        before_review_date=signal_date,
    )
    candidate_rankings = _candidate_rankings(settings, signal_date, ranking_context)
    ranked_candidates = [item[1] for item in sorted(candidate_rankings.values(), key=lambda item: item[0])]
    returns = [
        (row["close_price"] - row["open_price"]) / row["open_price"]
        for row in recent_rows
        if row["open_price"]
    ]
    avg_return = round(sum(returns) / len(returns), 4) if returns else 0.0
    win_rate = round(sum(1 for value in returns if value >= MIN_DAILY_WIN_RETURN) / len(returns), 4) if returns else 0.0
    wins = sum(1 for value in returns if value >= MIN_DAILY_WIN_RETURN)

    picked_tickers = {row["ticker"] for row in recent_rows}
    missed_top_movers = []
    missed_actionable = []
    missed_non_actionable = []
    # The first rows are the day's largest movers. Limit-up names fill them on
    # most sessions, so a few extra slots are reserved for unpicked winners that
    # ranked inside the near-cutoff band on the signal date.
    near_cutoff_slots = settings.near_cutoff_missed_mover_slots
    for mover in get_top_movers(settings, review_date, 1, limit=5000):
        if mover["ticker"] in picked_tickers:
            continue
        candidate = None if mover["ticker"] in other_company else candidate_rankings.get(mover["ticker"])
        if len(missed_top_movers) >= settings.missed_top_mover_limit:
            if near_cutoff_slots <= 0 or (mover["day_return"] or 0.0) < MIN_DAILY_WIN_RETURN:
                break
            if candidate is None or candidate[0] > settings.near_cutoff_max_rank:
                continue
            near_cutoff_slots -= 1
        entry = {
            "ticker": mover["ticker"],
            "date": mover["date"],
            "close_change_return": round(mover["day_return"], 4),
            "close_price": round(mover["close_price"], 4),
            "volume": mover["volume"],
        }
        bucket, reason = classify_missed_mover(settings, entry, candidate=candidate)
        review_entry = {
            "ticker": entry["ticker"],
            "date": entry["date"],
            "close_change_return": entry["close_change_return"],
            "classification": bucket,
            "reason": reason,
            "attribution": _attribution_for_pick(
                settings,
                candidate,
                effective_pick_count,
                mover_return=entry["close_change_return"],
            ),
        }
        missed_top_movers.append(review_entry)
        if bucket == "actionable":
            missed_actionable.append(review_entry)
        else:
            missed_non_actionable.append(review_entry)

    current = get_weights_as_of(settings, signal_date) or default_weights(signal_date)
    pilot_state = get_strategy_pilot_state(settings)
    pilot_state_dict = dict(pilot_state) if pilot_state is not None else None
    pilot_review_eligible = _pilot_applies_to_signal_date(
        pilot_state_dict,
        review_date,
    )
    if (
        pilot_state is not None
        and pilot_state["status"] == "active"
        and pilot_review_eligible
    ):
        next_weights = Weights(
            date=as_of,
            momentum_weight=float(pilot_state["momentum_weight"]),
            volume_weight=float(pilot_state["volume_weight"]),
        )
    elif recent_rows:
        rolling_sessions = [
            {"avg_return": avg_return, "win_rate": win_rate},
            *[
                dict(row)
                for row in get_recent_review_runs(
                    settings,
                    limit=19,
                    before_review_date=review_date,
                )
            ],
        ]
        next_weights = rolling_review_weights(
            Weights(date=as_of, momentum_weight=current.momentum_weight, volume_weight=current.volume_weight),
            rolling_sessions,
        )
    else:
        next_weights = Weights(
            date=as_of,
            momentum_weight=current.momentum_weight,
            volume_weight=current.volume_weight,
        )
    review_run_id = None
    if not dry_run:
        signal_snapshot_id = get_latest_snapshot_id(settings, signal_date)
        review_bars = get_prices_for_date(settings, review_date)
        target_prices = {bar.ticker: bar for bar in review_bars if bar.ticker not in other_company}
        if recent_rows:
            score_picks = [
                _with_selection_bucket(pick, "score_ranked")
                for pick in ranked_candidates[:effective_pick_count]
            ]
            bucketed_picks = generate_bucketed_picks(
                settings,
                signal_date,
                pick_count=effective_pick_count,
                ranking_context=ranking_context,
            )
            outcome_rows = _candidate_outcome_rows(
                ranked_candidates,
                {pick.ticker for pick in score_picks},
                bucketed_picks,
                target_prices,
                limit=None,
            )
            review_run_id, created = persist_review_bundle(
                settings=settings,
                as_of=signal_date,
                review_date=review_date,
                avg_return=avg_return,
                win_rate=win_rate,
                picks=recent_rows,
                weights=next_weights,
                candidate_outcomes=[row for row in outcome_rows if row["candidate_rank"] <= STORED_CANDIDATE_RANKS],
                deep_candidate_outcomes=[row for row in outcome_rows if row["candidate_rank"] > STORED_CANDIDATE_RANKS],
                signal_snapshot_id=signal_snapshot_id,
                strategy_version=_review_strategy_version(recent_rows),
                pilot_target_prices=target_prices,
                missed_movers=missed_top_movers,
                universe_benchmark=universe_benchmark(review_bars),
                review_snapshot_id=get_latest_snapshot_id(settings, review_date),
            )
            if not created:
                existing_review = get_review_run(settings, signal_date, review_date)
                next_weights = Weights(
                    date=as_of,
                    momentum_weight=existing_review["momentum_weight"],
                    volume_weight=existing_review["volume_weight"],
                )
        elif signal_snapshot_id is not None:
            persist_strategy_pilot_review(
                settings,
                signal_snapshot_id=signal_snapshot_id,
                review_date=review_date,
                target_prices=target_prices,
            )

    persisted_pick_count = get_persisted_pick_count(settings, signal_date)
    missing_price_count = max(persisted_pick_count - len(recent_rows), 0)
    if missing_price_count:
        evaluation_status = "missing_price_outcomes"
        evaluation_note = (
            f"Only {len(recent_rows)} of {persisted_pick_count} persisted picks "
            "had target prices; the review is incomplete."
        )
    elif recent_rows:
        evaluation_status = "evaluated"
        evaluation_note = None
    else:
        evaluation_status = "no_prior_picks"
        evaluation_note = (
            "No persisted picks were available for the signal date, so "
            "avg_return and win_rate are not strategy evidence."
        )

    payload = {
        "dry_run": dry_run,
        "chase_penalty": True,
        "review_run_id": review_run_id,
        "signal_date": signal_date.isoformat(),
        "review_date": review_date.isoformat(),
        "market_context": market_context_for_dates(signal_date, review_date),
        "strategy_pilot": strategy_pilot_payload(
            settings,
            signal_date=signal_date,
        ),
        "performance": {
            "evaluation_status": evaluation_status,
            "incomplete": evaluation_status == "missing_price_outcomes",
            "note": evaluation_note,
            "persisted_pick_count": persisted_pick_count,
            "pick_count": len(recent_rows),
            "missing_price_count": missing_price_count,
            "wins": wins,
            "avg_return": avg_return,
            "win_rate": win_rate,
            "min_win_return": MIN_DAILY_WIN_RETURN,
            "price_basis": "stored open_price; daily_csv imports use previous_close_to_last",
        },
        "reviewed_picks": _reviewed_pick_entries(
            settings,
            recent_rows,
            candidate_rankings,
            effective_pick_count,
        ),
        "missed_top_movers": missed_top_movers,
        "missed_actionable": missed_actionable,
        "missed_non_actionable": missed_non_actionable,
        "rolling_candidate_diagnostics": rolling_candidate_diagnostics(
            get_candidate_outcomes(
                settings,
                limit_sessions=20,
                before_review_date=review_date + timedelta(days=1),
            )
        ),
        "adjustments": {
            "momentum_weight": next_weights.momentum_weight,
            "volume_weight": next_weights.volume_weight,
        },
    }
    if dry_run:
        # `routine` prints this beside the score-ranked vs bucketed comparison instead.
        replays = SnapshotReplays(settings)
        payload["variant_comparison"] = variant_comparison(settings, review_date, effective_pick_count, replays)
        payload["cap_comparison"] = _guarded_report(lambda: cap_comparison(settings, review_date, ranking_context, replays))
    return json.dumps(payload, indent=2)


def session_coverage(settings: Settings, as_of: date, start: date | None = None) -> SessionCoverage:
    """Read-only session coverage report; never imports, ranks, or reviews."""
    if start is not None and start > as_of:
        raise ValueError(
            f"coverage start {start.isoformat()} is after the as-of date {as_of.isoformat()}"
        )
    inputs = load_session_coverage_inputs(settings, start, as_of)
    return assess_session_coverage(
        as_of,
        start,
        inputs["snapshots"],
        inputs["reviewed_snapshot_ids"],
        inputs["legacy_reviewed_signal_dates"],
        inputs["reviewed_signal_dates"],
    )


def routine_session_coverage_warnings(settings: Settings, routine_date: date) -> list[str]:
    """Warnings the routine prints after its review step; reads only."""
    inputs = load_session_coverage_inputs(settings, None, routine_date)
    return routine_coverage_warnings(
        routine_date,
        inputs["snapshots"],
        inputs["reviewed_snapshot_ids"],
        inputs["legacy_reviewed_signal_dates"],
        inputs["reviewed_signal_dates"],
    )


def coverage_output(coverage: SessionCoverage) -> str:
    summary = coverage.summary
    lines = [
        f"Session coverage as of {coverage.as_of.isoformat()}"
        + (f" from {coverage.start.isoformat()}" if coverage.start else " (no operational snapshots)"),
        "",
        "Summary:",
        f"  missing sessions: {summary['missing_sessions']}",
        f"  unreviewed baskets: {summary['unreviewed_baskets']}",
        f"  pending baskets: {summary['pending_baskets']}",
        f"  superseded baskets: {summary['superseded_baskets']}",
        f"  non-session baskets: {summary['non_session_baskets']}",
        f"  non-session snapshots: {summary['non_session_snapshots']}",
        "",
        "Missing sessions (no operational snapshot, before the as-of date):",
    ]
    lines.extend(f"  {day.isoformat()}" for day in coverage.missing_sessions)
    if not coverage.missing_sessions:
        lines.append("  none")
    lines.extend(["", "Baskets without a review:"])
    for basket in coverage.unreviewed_baskets:
        lines.append(
            f"  snapshot {basket.snapshot_id}: signal date {basket.signal_date.isoformat()}, "
            f"target trade date {basket.target_trade_date.isoformat()}, {basket.reason}"
            + (" (newest snapshot for the signal date has no picks)" if basket.newest_snapshot_has_no_picks else "")
            + (
                " (signal date already reviewed from another snapshot)"
                if basket.signal_date_already_reviewed
                else ""
            )
        )
    if not coverage.unreviewed_baskets:
        lines.append("  none")
    lines.extend(["", "Non-session snapshots (stored under a weekend or holiday):"])
    lines.extend(
        f"  snapshot {item.snapshot_id}: {item.snapshot_date.isoformat()}"
        for item in coverage.non_session_snapshots
    )
    if not coverage.non_session_snapshots:
        lines.append("  none")
    lines.extend(["", "Calendar warnings:"])
    lines.extend(f"  {warning}" for warning in coverage.calendar_warnings)
    if not coverage.calendar_warnings:
        lines.append("  none")
    return "\n".join(lines)
