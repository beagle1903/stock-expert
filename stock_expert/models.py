from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from stock_expert.constants import STRATEGY_FAMILY_QUANT


@dataclass(frozen=True)
class PriceBar:
    ticker: str
    date: date
    open_price: float
    close_price: float
    volume: float


@dataclass(frozen=True)
class SignalRow:
    ticker: str
    date: date
    momentum: float
    volume_spike: float
    technical: float = 0.0
    fundamental: float = 0.0
    quality: float = 0.0
    setup_penalty: float = 0.0
    short_momentum: float = 0.0
    medium_momentum: float = 0.0
    ma_trend: float = 0.0
    liquidity: float = 0.0


@dataclass(frozen=True)
class PickRow:
    date: date
    ticker: str
    score: float
    momentum: float
    volume: float
    risk: str
    technical: float = 0.0
    fundamental: float = 0.0
    quality: float = 0.0
    setup_penalty: float = 0.0
    ma_trend: float = 0.0
    liquidity: float = 0.0
    horizon: str = "intraday"
    selection_bucket: str = "score_ranked"
    strategy_family: str = STRATEGY_FAMILY_QUANT


@dataclass(frozen=True)
class Weights:
    date: date
    momentum_weight: float
    volume_weight: float


@dataclass(frozen=True)
class MarketSnapshot:
    date: date
    ticker: str
    company_name: str
    last_price: float
    high_price: float
    low_price: float
    daily_change_pct: float
    volume: float
    weekly_perf_pct: float
    monthly_perf_pct: float
    ytd_perf_pct: float
    yearly_perf_pct: float
    technical_hourly: str
    technical_daily: str
    technical_weekly: str
    technical_monthly: str
    avg_volume_3m: float
    market_cap: float
    beta: float
    revenue: float = 0.0
    pe_ratio: float = 0.0


@dataclass(frozen=True)
class LlmStrategyRunRecord:
    """One LLM strategy call, persisted once as immutable evidence.

    JSON-shaped fields hold Python objects; the database layer serializes them.
    There is deliberately no field for an API key.
    """

    signal_snapshot_id: int
    signal_date: date
    target_trade_date: date
    model_id: str
    prompt_version: str
    prompt_hash: str
    request_params: dict
    candidate_tickers: list
    status: str
    pilot_name: str | None = None
    raw_response: str | None = None
    parsed_picks: list | None = None
    reasoning_text: str | None = None
    error_message: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: float | None = None
    latency_ms: int | None = None
    created_at: str | None = None


@dataclass(frozen=True)
class LlmShadowPublication:
    """LLM shadow pilot rows published inside the signal-publication transaction.

    ``record`` is a fresh LLM call to insert once (None when a stored run is
    reused). ``basket_rows`` hold the quant control rows and, for an ``ok``
    run, the llm re-rank rows. They go to ``strategy_pilot_picks`` only,
    never to ``picks``.
    """

    pilot_name: str
    weights: Weights
    basket_rows: list
    record: LlmStrategyRunRecord | None = None
