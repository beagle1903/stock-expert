from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from functools import lru_cache
from pathlib import Path

from stock_expert.config import Settings
from stock_expert.daily_csv import _load_ticker_map, _normalize_key, _resolve_ticker
from stock_expert.database import get_stored_company_names
from stock_expert.models import PriceBar


# Funds that ticker_map.csv once put on an equity's ticker. They have no ticker now,
# so their stored bars need naming here to be told apart from an unmapped rename.
FORMERLY_MAPPED_FUNDS = frozenset({"HEDEFPORTFOYYONETIMIAS", "TERAPORTFOYYONETIMIAS", "ALBARAKAPORTFOYGYO"})


@lru_cache(maxsize=4)
def _cached_ticker_map(path: Path, modified_ns: int) -> dict[str, str]:
    return _load_ticker_map(path)


def _ticker_map(settings: Settings) -> dict[str, str]:
    path = settings.data_dir / "ticker_map.csv"
    return _cached_ticker_map(path, path.stat().st_mtime_ns) if path.exists() else {}


def _owner(name: str, ticker_map: Mapping[str, str]) -> str | None:
    key = _normalize_key(name)
    return f"fund:{key}" if key in FORMERLY_MAPPED_FUNDS else _resolve_ticker(ticker_map, name)


def _different_companies(name: str | None, other: str | None, ticker_map: Mapping[str, str]) -> bool:
    """True when two stored names have different known owners; a rename or an unmapped name is not a difference."""
    if not name or not other or _normalize_key(name) == _normalize_key(other):
        return False
    owner, other_owner = _owner(name, ticker_map), _owner(other, ticker_map)
    return bool(owner and other_owner and owner != other_owner)


def drop_other_company_bars(
    bars: list[PriceBar],
    names: Mapping[tuple[str, date], str],
    ticker_map: Mapping[str, str],
) -> list[PriceBar]:
    """Cut each ticker's history at the last bar stored for a different company.

    A corrected ``ticker_map.csv`` row can put a new company on a ticker whose
    stored bars belong to another one (#112). Each bar's stored name is compared
    with the ticker's newest stored name.
    """
    newest: dict[str, date] = {}
    for bar in bars:
        newest[bar.ticker] = max(bar.date, newest.get(bar.ticker, bar.date))
    cutoff: dict[str, date] = {}
    for bar in bars:
        current_name = names.get((bar.ticker, newest[bar.ticker]))
        if _different_companies(names.get((bar.ticker, bar.date)), current_name, ticker_map):
            cutoff[bar.ticker] = max(bar.date, cutoff.get(bar.ticker, bar.date))
    return [bar for bar in bars if bar.ticker not in cutoff or bar.date > cutoff[bar.ticker]]


def own_price_history(
    settings: Settings, bars: list[PriceBar], max_snapshot_id: int | None = None
) -> list[PriceBar]:
    """``bars`` without another company's prices; ``max_snapshot_id`` keeps a replay point-in-time."""
    if not bars:
        return bars
    names = get_stored_company_names(settings, {bar.date for bar in bars}, max_snapshot_id)
    return drop_other_company_bars(bars, names, _ticker_map(settings))


def tickers_with_another_company(settings: Settings, signal_date: date, review_date: date) -> set[str]:
    """Tickers stored for one company on the signal date and a different one on the review date."""
    names = get_stored_company_names(settings, {signal_date, review_date})
    ticker_map = _ticker_map(settings)
    return {
        ticker
        for (ticker, day), name in names.items()
        if day == signal_date and _different_companies(name, names.get((ticker, review_date)), ticker_map)
    }
