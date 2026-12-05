from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date

from stock_expert.config import Settings
from stock_expert.constants import MIN_DAILY_WIN_RETURN
from stock_expert.database import (
    ensure_strategy_pilot,
    get_candidate_outcomes,
    get_conflicting_review_runs,
    get_latest_weights,
    get_latest_snapshot_id,
    get_market_snapshots_for_date,
    get_operational_snapshot_dates,
    get_pick_results,
    get_persisted_pick_count,
    get_prices_for_date,
    get_recent_price_history,
    get_recent_review_runs,
    get_review_run,
    get_signal_window_coverage,
    get_strategy_pilot_state,
    get_top_movers,
    get_weights_as_of,
    init_db,
    insert_weights,
    persist_review_bundle,
    persist_strategy_pilot_review,
    replace_picks_and_strategy_pilot_baskets,
    replace_picks_for_date,
    upsert_signals,
)
from stock_expert.models import PickRow, SignalRow, Weights
from stock_expert.pilot import (
    PILOT_MIN_BUCKETED_WINS,
    PILOT_NAME,
    PILOT_PROMOTION_EDGE,
    PILOT_ROLLBACK_EDGE,
    PILOT_SESSION_TARGET,
    operational_strategy,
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
    init_db(settings)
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
    price_rows = get_recent_price_history(settings, as_of, bars=10)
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
) -> list[PickRow]:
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
    add(core_candidates, "core_momentum", 2)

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
    add(breakout_candidates, "breakout_technical", 2)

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
    add(recovery_candidates, "coverage_recovery", 1)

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
    pilot_state = get_strategy_pilot_state(settings)
    if (
        pilot_state is not None
        and pilot_state["status"] == "active"
        and as_of >= date.fromisoformat(str(pilot_state["started_signal_date"]))
    ):
        weights = Weights(
            date=as_of,
            momentum_weight=float(pilot_state["momentum_weight"]),
            volume_weight=float(pilot_state["volume_weight"]),
        )
    else:
        weights = get_weights_as_of(settings, as_of) or default_weights(as_of)
    latest_prices = {bar.ticker: bar for bar in get_prices_for_date(settings, as_of)}
    snapshots = {item.ticker: item for item in get_market_snapshots_for_date(settings, as_of)}
    history_by_ticker = group_bars_by_ticker(get_recent_price_history(settings, as_of, bars=4))
    reduced_breadth = weak_market_breadth(settings, list(latest_prices.values()))
    ranked: list[PickRow] = []
    for base_signal in signals:
        snapshot = snapshots.get(base_signal.ticker)
        latest_price = latest_prices.get(base_signal.ticker)
        if not passes_risk_filter(settings, base_signal, as_of, latest_price=latest_price):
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
            compute_setup_penalty(snapshot, latest_price),
        )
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
            prior_close_returns_pct(history_by_ticker.get(base_signal.ticker, []), as_of),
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
    return ranked, signals, snapshot_id


def rank_candidates(
    settings: Settings,
    as_of: date,
    ranking_context: RankingContext | None = None,
) -> list[PickRow]:
    init_db(settings)
    ranked, _, _ = _ranked_candidate_rows(settings, as_of, ranking_context)
    return ranked


def generate_picks(
    settings: Settings,
    as_of: date,
    pick_count: int | None = None,
    dry_run: bool = False,
    ranking_context: RankingContext | None = None,
    selection_strategy: str | None = None,
) -> list[PickRow]:
    ensure_base_state(settings, as_of, dry_run=dry_run)
    if not dry_run:
        pilot_state = ensure_bucketed_default_pilot(settings, as_of)
    else:
        state_row = get_strategy_pilot_state(settings)
        pilot_state = dict(state_row) if state_row is not None else None
    ranked, signals, snapshot_id = _ranked_candidate_rows(settings, as_of, ranking_context)
    pilot_applies = _pilot_applies_to_signal_date(pilot_state, as_of)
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
    if not dry_run:
        upsert_signals(settings, signals, snapshot_id=snapshot_id)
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
        if pilot_applies:
            replace_picks_and_strategy_pilot_baskets(
                settings,
                rows=limited,
                target_date=as_of,
                snapshot_id=snapshot_id,
                signal_date=as_of,
                target_trade_date=next_trading_session(as_of),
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
            )
        else:
            replace_picks_for_date(
                settings,
                limited,
                as_of,
                snapshot_id=snapshot_id,
                signal_window=coverage,
            )
    return limited


def adaptive_default_pick_count(
    settings: Settings,
    prices: object,
    before_review_date: date | None = None,
) -> int:
    return int(adaptive_pick_exposure(settings, prices, before_review_date=before_review_date)["pick_count_cap"])


def adaptive_pick_exposure(
    settings: Settings,
    prices: object,
    before_review_date: date | None = None,
) -> dict[str, object]:
    exposure = market_breadth_exposure(settings, prices)
    cap = int(exposure["pick_count_cap"])
    diagnostics = rolling_candidate_diagnostics(
        get_candidate_outcomes(
            settings,
            limit_sessions=20,
            before_review_date=before_review_date,
        )
    )
    cutoff_analysis = diagnostics["cutoff_analysis"]
    if cutoff_analysis["best_cutoff"] != "top_3":
        return exposure
    cutoff_rows = {row["cutoff"]: row for row in cutoff_analysis["cutoffs"]}
    top_three = cutoff_rows.get("top_3")
    top_five = cutoff_rows.get("top_5")
    if top_three is None or top_five is None:
        return exposure
    if top_five["avg_return"] < 0 and top_three["avg_return"] > top_five["avg_return"]:
        adjusted = dict(exposure)
        adjusted["breadth_pick_count_cap"] = cap
        adjusted["pick_count_cap"] = min(cap, 3)
        adjusted["policy"] = "reduced_for_rolling_top_3" if cap > 3 else exposure["policy"]
        adjusted["evidence_cutoff"] = "top_3"
        adjusted["evidence_top_3_avg_return"] = top_three["avg_return"]
        adjusted["evidence_top_5_avg_return"] = top_five["avg_return"]
        return adjusted
    return exposure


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
    limit: int = 50,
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
    init_db(settings)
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
) -> str:
    picks = generate_picks(
        settings,
        as_of,
        dry_run=dry_run,
        ranking_context=ranking_context,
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
        "selection_note": "Pilot comparison; persisted picks follow the current strategy_pilot selected_strategy.",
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

    if dry_run:
        target_prices = {bar.ticker: bar for bar in get_prices_for_date(settings, review_date)}
        recent = _pick_result_rows(generated_picks, target_prices, review_date)
    else:
        recent = get_pick_results(settings, signal_date, review_date)
    recent_rows = [dict(row) for row in recent]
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
        candidate = candidate_rankings.get(mover["ticker"])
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
        target_prices = {bar.ticker: bar for bar in get_prices_for_date(settings, review_date)}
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
            review_run_id, created = persist_review_bundle(
                settings=settings,
                as_of=signal_date,
                review_date=review_date,
                avg_return=avg_return,
                win_rate=win_rate,
                picks=recent_rows,
                weights=next_weights,
                candidate_outcomes=_candidate_outcome_rows(
                    ranked_candidates,
                    {pick.ticker for pick in score_picks},
                    bucketed_picks,
                    target_prices,
                ),
                signal_snapshot_id=signal_snapshot_id,
                strategy_version=_review_strategy_version(recent_rows),
                pilot_target_prices=target_prices,
                missed_movers=missed_top_movers,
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
                before_review_date=next_trading_session(review_date),
            )
        ),
        "adjustments": {
            "momentum_weight": next_weights.momentum_weight,
            "volume_weight": next_weights.volume_weight,
        },
    }
    return json.dumps(payload, indent=2)
