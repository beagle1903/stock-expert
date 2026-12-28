from __future__ import annotations

import csv
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from stock_expert.config import Settings
from stock_expert.database import DAILY_CSV_SOURCE, persist_daily_snapshot
from stock_expert.models import MarketSnapshot
from stock_expert.trading_calendar import previous_trading_session


HEADER_MAP = str.maketrans(
    {
        "İ": "I",
        "I": "I",
        "ı": "i",
        "Ş": "S",
        "ş": "s",
        "Ğ": "G",
        "ğ": "g",
        "Ü": "U",
        "ü": "u",
        "Ö": "O",
        "ö": "o",
        "Ç": "C",
        "ç": "c",
    }
)


SOURCE_SYMBOL_HEADERS = frozenset({"KOD", "SEMBOL", "SYMBOL", "CODE", "TICKER", "HISSEKODU"})
SOURCE_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]{2,5}$")


def _normalize_key(value: str) -> str:
    normalized = value.translate(HEADER_MAP).upper().strip()
    return "".join(ch for ch in normalized if ch.isalnum())


def _normalize_source_symbol(value: str) -> str | None:
    text = value.strip().translate(HEADER_MAP).upper()
    if text.endswith(".IS"):
        text = text[:-3]
    if SOURCE_SYMBOL_RE.fullmatch(text):
        return text
    return None


def _row_source_symbols(row: dict[str, str]) -> tuple[set[str], bool]:
    symbols: set[str] = set()
    had_invalid = False
    for header in SOURCE_SYMBOL_HEADERS:
        raw = (row.get(header) or "").strip()
        if not raw:
            continue
        normalized = _normalize_source_symbol(raw)
        if normalized:
            symbols.add(normalized)
        else:
            had_invalid = True
    return symbols, had_invalid


def _collect_source_symbols(*rows: dict[str, str] | None) -> tuple[set[str], bool]:
    symbols: set[str] = set()
    had_invalid = False
    for row in rows:
        if not row:
            continue
        row_symbols, row_invalid = _row_source_symbols(row)
        symbols.update(row_symbols)
        had_invalid = had_invalid or row_invalid
    return symbols, had_invalid


CORPORATE_SUFFIXES = (
    ("ANONIM", "ORTAKLIGI"),
    ("ANONIM", "SIRKETI"),
    ("ANONIM", "SIRKET"),
    ("T", "A", "S"),
    ("A", "S"),
    ("TAS",),
    ("AS",),
)
MIN_LIVE_SOURCE_ROWS = 500
MIN_LIVE_TICKER_COVERAGE = 0.75


def _company_alias_keys(value: str) -> set[str]:
    exact = _normalize_key(value)
    aliases = {exact} if exact else set()
    normalized = value.translate(HEADER_MAP).upper().strip()
    tokens = re.findall(r"[A-Z0-9]+", normalized)

    for suffix in CORPORATE_SUFFIXES:
        if len(tokens) >= len(suffix) and tuple(tokens[-len(suffix) :]) == suffix:
            stripped = "".join(tokens[: -len(suffix)])
            if stripped:
                aliases.add(stripped)
            break
    return aliases


ALLOWED_NON_EQUITY_SOURCE_KEYS = {
    "HEDEFPORTFOYYONETIMIAS",
}


def _is_non_equity_key(key: str) -> bool:
    non_equity_markers = (
        "PORTFOYYONETIMI",
        "PORTFOYYON",
        "GYF",
        "FONUY",
    )
    return any(marker in key for marker in non_equity_markers)


class DailyCsvError(RuntimeError):
    """Raised when a daily CSV bundle is unsafe to persist."""


MARKET_DATE_OVERRIDE_FLAG = "--allow-market-date-mismatch"
ZAMAN_DATE_RE = re.compile(r"^(\d{1,2})[./](\d{1,2})$")
ZAMAN_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
# A live-size bundle needs this share of dated rows on the modal date; otherwise
# dropping the rest as stale would publish a thin universe that the coverage gate
# no longer sees.
MIN_MARKET_DATE_CONSENSUS = 0.75


def _local_today() -> date:
    """The capture day a time-of-day Zaman refers to (patched in tests)."""
    return date.today()


@dataclass(frozen=True)
class MarketDateCheck:
    """What fiyat.csv's Zaman column says about the bundle's market date."""

    signal_date: date
    market_date: date | None
    row_count: int
    modal_row_count: int
    dated_row_count: int
    zaman_missing_count: int
    stale_rows: frozenset[int]
    # Intraday rows from a capture day after the market date: future data for that snapshot.
    newer_row_count: int = 0

    @property
    def stale_count(self) -> int:
        return len(self.stale_rows)

    @property
    def status(self) -> str:
        if self.market_date is None:
            return "unavailable"
        return "match" if self.market_date == self.signal_date else "mismatch"


def _zaman_day_month(value: str) -> tuple[int, int] | None:
    match = ZAMAN_DATE_RE.fullmatch(value)
    if not match:
        return None
    day, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        return None
    return day, month


def _nearest_year_date(day: int, month: int, reference: date) -> date | None:
    """Zaman has no year: pick the year that puts DD/MM closest to the reference date."""
    candidates: list[date] = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    return min(candidates, key=lambda candidate: abs((candidate - reference).days)) if candidates else None


def _on_or_before_date(day: int, month: int, anchor: date) -> date | None:
    """A row cannot have traded after the market date, so DD/MM later than it is last year."""
    for year in range(anchor.year, anchor.year - 5, -1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate <= anchor:
            return candidate
    return None


def _is_skipped_name(company_name: str) -> bool:
    key = _normalize_key(company_name)
    return not company_name or (_is_non_equity_key(key) and key not in ALLOWED_NON_EQUITY_SOURCE_KEYS)


def inspect_market_date(fiyat: list[dict[str, str]], signal_date: date) -> MarketDateCheck:
    """Derive the modal market date from fiyat.csv's Zaman column and find stale rows.

    After the close Zaman is DD/MM; during the session it is a time of day, which
    means the row traded on the capture day (machine-local today), never the
    requested signal date: an intraday file must not pass as an earlier session. Blank or unreadable values count as missing
    and never make a row stale. Stale rows (dated before the modal date) are counted
    only among equity rows the import would otherwise consider.
    """
    parsed: list[tuple[int, int] | str | None] = []
    votes: Counter[date] = Counter()
    capture_day = _local_today()
    missing = 0
    for row in fiyat:
        raw = (row.get("ZAMAN") or "").strip()
        if ZAMAN_TIME_RE.fullmatch(raw):
            parsed.append("time")
            votes[capture_day] += 1
            continue
        day_month = _zaman_day_month(raw)
        resolved = _nearest_year_date(*day_month, signal_date) if day_month else None
        if day_month is None or resolved is None:
            parsed.append(None)
            missing += 1
            continue
        parsed.append(day_month)
        votes[resolved] += 1

    if not votes:
        return MarketDateCheck(signal_date, None, len(fiyat), 0, 0, missing, frozenset())
    # Ties go to the most recent date.
    market_date, modal_count = max(votes.items(), key=lambda item: (item[1], item[0]))
    newer = sum(1 for value in parsed if value == "time") if capture_day > market_date else 0
    stale: set[int] = set()
    for index, (row, value) in enumerate(zip(fiyat, parsed)):
        if not isinstance(value, tuple) or _is_skipped_name((row.get("ISIM") or "").strip()):
            continue
        row_date = _on_or_before_date(*value, market_date)
        if row_date is not None and row_date < market_date:
            stale.add(index)
    return MarketDateCheck(
        signal_date=signal_date,
        market_date=market_date,
        row_count=len(fiyat),
        modal_row_count=modal_count,
        dated_row_count=sum(votes.values()),
        zaman_missing_count=missing,
        stale_rows=frozenset(stale),
        newer_row_count=newer,
    )


def inspect_market_date_file(path: Path, signal_date: date) -> MarketDateCheck:
    """Read-only Zaman check of one fiyat.csv, for the routine preview."""
    return inspect_market_date(_read_csv(path), signal_date)


def market_date_consensus_problem(check: MarketDateCheck) -> str | None:
    """A bundle that is unsafe even with the override: newer rows, or (live-size) too little agreement."""
    if check.market_date is not None and check.newer_row_count:
        return (
            f"{check.newer_row_count} fiyat.csv rows show an intraday time, so they traded after the modal "
            f"Zaman date {check.market_date.isoformat()}; storing them under that date would be future data. "
            "The bundle mixes sessions; refresh it after the close."
        )
    if check.market_date is None or check.row_count < MIN_LIVE_SOURCE_ROWS or not check.dated_row_count:
        return None
    share = check.modal_row_count / check.dated_row_count
    if share >= MIN_MARKET_DATE_CONSENSUS:
        return None
    return (
        f"Only {check.modal_row_count}/{check.dated_row_count} ({share:.1%}) fiyat.csv rows share the modal "
        f"Zaman date {check.market_date.isoformat()}; required at least {MIN_MARKET_DATE_CONSENSUS:.0%}. "
        "The bundle looks like a partial or broken refresh."
    )


def market_date_problem(check: MarketDateCheck) -> str | None:
    """Why the bundle cannot be stored under its signal date, or None when it can."""
    if check.market_date is None:
        if check.row_count >= MIN_LIVE_SOURCE_ROWS:
            return (
                "fiyat.csv has no readable Zaman values, so the market date of the bundle cannot be "
                f"checked against the signal date {check.signal_date.isoformat()}."
            )
        return None
    if check.market_date != check.signal_date:
        return (
            f"fiyat.csv Zaman values put the market date at {check.market_date.isoformat()} "
            f"({check.modal_row_count}/{check.dated_row_count} dated rows), but the signal date is "
            f"{check.signal_date.isoformat()}."
        )
    return None


def validate_market_date(check: MarketDateCheck, *, allow_mismatch: bool = False) -> None:
    """Refuse a bundle whose Zaman market date is not the signal date it would be stored under."""
    consensus = market_date_consensus_problem(check)
    if consensus:
        raise DailyCsvError(consensus)
    problem = market_date_problem(check)
    if problem and not allow_mismatch:
        raise DailyCsvError(
            f"{problem} Refresh the CSVs for that session, or pass {MARKET_DATE_OVERRIDE_FLAG} "
            "after confirming the date by hand."
        )


def _parse_number(value: str, decimal_separator: str = ",") -> float:
    if decimal_separator not in {",", "."}:
        raise ValueError("decimal_separator must be ',' or '.'")

    text = value.strip().replace("\u00a0", "").replace(" ", "")
    if not text:
        return 0.0
    text = text.replace("%", "")
    multiplier = 1.0
    if text.endswith("Mlr"):
        text = text[:-3]
        multiplier = 1_000_000_000
    elif text.endswith("Mln"):
        text = text[:-3]
        multiplier = 1_000_000
    elif text.endswith("B"):
        text = text[:-1]
        multiplier = 1_000_000_000
    elif text.endswith("T"):
        text = text[:-1]
        multiplier = 1_000_000_000_000
    elif text.endswith("M"):
        text = text[:-1]
        multiplier = 1_000_000
    elif text.endswith("K"):
        text = text[:-1]
        multiplier = 1_000
    grouping_separator = "." if decimal_separator == "," else ","
    text = text.replace(grouping_separator, "").replace(decimal_separator, ".")
    return float(text) * multiplier


def _parse_optional_number(value: str, decimal_separator: str = ",") -> float:
    try:
        parsed = _parse_number(value, decimal_separator=decimal_separator)
        return parsed if math.isfinite(parsed) else 0.0
    except (AttributeError, ValueError):
        return 0.0


def _parse_required_row_number(row: dict[str, str], key: str, decimal_separator: str = ",") -> float:
    parsed = _parse_number(row[key], decimal_separator=decimal_separator)
    if not math.isfinite(parsed):
        raise ValueError(f"{key} must be finite")
    return parsed


def _detect_decimal_separator(rows: list[dict[str, str]]) -> str:
    for row in rows:
        value = row.get("FARK", "").strip().replace("%", "")
        match = re.search(r"[.,](\d{1,4})$", value)
        if match:
            return value[match.start()]
    return ","


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows: list[dict[str, str]] = []
        for row in reader:
            normalized = {_normalize_key(key): (value or "").strip() for key, value in row.items() if key}
            rows.append(normalized)
        return rows


def _load_ticker_map(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        candidates: dict[str, set[str]] = {}
        for row in reader:
            ticker = (row.get("ticker", "") or "").strip().upper()
            company_key = (row.get("company_key", "") or "").strip()
            if not ticker or not company_key:
                continue

            aliases = {company_key, _normalize_key(ticker)}
            for field in ("company_name", "matched_name"):
                aliases.update(_company_alias_keys((row.get(field, "") or "").strip()))
            for alias in aliases:
                if alias:
                    candidates.setdefault(alias, set()).add(ticker)

        return {alias: next(iter(tickers)) for alias, tickers in candidates.items() if len(tickers) == 1}


def _resolve_ticker(ticker_map: dict[str, str], company_name: str) -> str | None:
    matches = {ticker_map[alias] for alias in _company_alias_keys(company_name) if alias in ticker_map}
    return next(iter(matches)) if len(matches) == 1 else None


def _validate_live_ticker_coverage(source_rows: int, eligible_rows: int, distinct_tickers: int) -> float:
    coverage = distinct_tickers / eligible_rows if eligible_rows else 0.0
    if source_rows >= MIN_LIVE_SOURCE_ROWS and coverage < MIN_LIVE_TICKER_COVERAGE:
        raise DailyCsvError(
            "Daily CSV ticker coverage is too low for publication: "
            f"{distinct_tickers}/{eligible_rows} ({coverage:.1%}); "
            f"required at least {MIN_LIVE_TICKER_COVERAGE:.0%}"
        )
    return coverage


CsvRow = dict[str, str]


def _rows_by_symbol(rows: list[CsvRow]) -> dict[str, CsvRow] | None:
    """Rows keyed by source symbol, or None unless each row has its own single valid symbol."""
    keyed: dict[str, CsvRow] = {}
    for row in rows:
        symbols, _ = _row_source_symbols(row)
        if len(symbols) != 1 or symbols & keyed.keys():
            return None
        keyed[symbols.pop()] = row
    return keyed


def _join_tables(
    fiyat: list[CsvRow],
    performans: list[CsvRow],
    teknik: list[CsvRow],
    temel: list[CsvRow],
    decimal_separator: str,
) -> tuple[dict[int, tuple[CsvRow, CsvRow, CsvRow]], set[int]]:
    """Match each fiyat row to its own row in the other three tables (#106).

    Investing.com lists several instruments under one display name, so a name used
    once in every table joins by name, and a repeated name joins by source symbol.
    Without symbols it joins by row position, only when all tables list the same
    names in the same order and the daily change agrees. Such rows cannot be told
    apart by name, so only the one with the highest average traded value keeps it.

    Returns the joined rows by fiyat index and the indexes of rejected duplicates.
    A name missing from a table is in neither.
    """
    tables = (fiyat, performans, teknik, temel)
    names = [[_normalize_key(row.get("ISIM", "")) for row in table] for table in tables]
    positions: list[dict[str, list[int]]] = []
    for table_names in names:
        by_name: dict[str, list[int]] = {}
        for index, name in enumerate(table_names):
            if name:
                by_name.setdefault(name, []).append(index)
        positions.append(by_name)
    same_order = all(table_names == names[0] for table_names in names[1:])

    joined: dict[int, tuple[CsvRow, CsvRow, CsvRow]] = {}
    rejected: set[int] = set()
    for name, indexes in positions[0].items():
        groups = [by_name.get(name, []) for by_name in positions]
        if not all(groups):
            continue
        if all(len(group) == 1 for group in groups):
            joined[indexes[0]] = (performans[groups[1][0]], teknik[groups[2][0]], temel[groups[3][0]])
            continue

        by_symbol = [_rows_by_symbol([table[i] for i in group]) for table, group in zip(tables, groups)]
        if all(keyed is not None and keyed.keys() == by_symbol[0].keys() for keyed in by_symbol):
            for index, symbol in zip(indexes, by_symbol[0]):
                joined[index] = (by_symbol[1][symbol], by_symbol[2][symbol], by_symbol[3][symbol])
            continue

        rejected.update(indexes)
        if not same_order or any(
            _parse_optional_number(fiyat[i].get("FARK", ""), decimal_separator)
            != _parse_optional_number(performans[i].get("GUNLUK", ""), decimal_separator)
            for i in indexes
        ):
            continue
        traded_value = {
            i: _parse_optional_number(fiyat[i].get("SON", ""), decimal_separator)
            * _parse_optional_number(temel[i].get("ORTALAMAHACIM3AY", ""), decimal_separator)
            for i in indexes
        }
        highest = max(traded_value.values())
        main_rows = [i for i, value in traded_value.items() if value == highest]
        if highest > 0 and len(main_rows) == 1:
            main = main_rows[0]
            joined[main] = (performans[main], teknik[main], temel[main])
            rejected.discard(main)
    return joined, rejected


def import_daily_csv_command(
    settings: Settings,
    snapshot_date: str,
    data_dir: str = "data",
    *,
    allow_market_date_mismatch: bool = False,
) -> str:
    target_date = date.fromisoformat(snapshot_date)
    base = settings.base_dir / data_dir
    ticker_map = _load_ticker_map(settings.data_dir / "ticker_map.csv")
    fiyat = _read_csv(base / "fiyat.csv")
    performans = _read_csv(base / "performans.csv")
    teknik = _read_csv(base / "teknik.csv")
    temel = _read_csv(base / "temel.csv")
    decimal_separator = _detect_decimal_separator(fiyat)
    market_check = inspect_market_date(fiyat, target_date)
    validate_market_date(market_check, allow_mismatch=allow_market_date_mismatch)
    market_date_override = allow_market_date_mismatch and market_date_problem(market_check) is not None

    joined_rows, duplicate_rows = _join_tables(fiyat, performans, teknik, temel, decimal_separator)

    snapshots: list[MarketSnapshot] = []
    price_rows: list[tuple[str, date, float, float, float]] = []
    mapped_count = 0
    source_symbol_count = 0
    ticker_map_fallback_count = 0
    skipped_non_equity_count = 0
    skipped_unmapped_count = 0
    skipped_malformed_count = 0
    skipped_stale_count = 0
    skipped_symbol_conflict_count = 0
    skipped_duplicate_name_count = 0
    invalid_symbol_count = 0
    source_map_disagreement_count = 0
    unmapped_names: list[str] = []
    used_tickers: set[str] = set()

    for row_index, row in enumerate(fiyat):
        company_name = row.get("ISIM", "").strip()
        if not company_name:
            continue
        key = _normalize_key(company_name)
        if _is_non_equity_key(key) and key not in ALLOWED_NON_EQUITY_SOURCE_KEYS:
            skipped_non_equity_count += 1
            continue
        # A row whose last trade predates the market date is an old price, not today's.
        if row_index in market_check.stale_rows:
            skipped_stale_count += 1
            continue
        if row_index in duplicate_rows:
            skipped_duplicate_name_count += 1
            skipped_unmapped_count += 1
            unmapped_names.append(company_name)
            continue
        joined = joined_rows.get(row_index)
        if joined is None:
            continue
        perf, tech, fund = joined

        source_symbols, had_invalid = _collect_source_symbols(row, perf, tech, fund)
        if had_invalid:
            invalid_symbol_count += 1

        used_source_symbol = False
        if len(source_symbols) > 1:
            skipped_symbol_conflict_count += 1
            skipped_unmapped_count += 1
            unmapped_names.append(company_name)
            continue
        if len(source_symbols) == 1:
            ticker = next(iter(source_symbols))
            used_source_symbol = True
        else:
            ticker = _resolve_ticker(ticker_map, company_name)
            if not ticker:
                skipped_unmapped_count += 1
                unmapped_names.append(company_name)
                continue

        try:
            last_price = _parse_required_row_number(row, "SON", decimal_separator)
            daily_pct = _parse_required_row_number(row, "FARK", decimal_separator)
            reference_price = last_price / (1 + (daily_pct / 100.0)) if daily_pct != -100 else last_price
            volume = _parse_required_row_number(row, "HAC", decimal_separator)
            high_price = _parse_required_row_number(row, "YUKSEK", decimal_separator)
            low_price = _parse_required_row_number(row, "DUSUK", decimal_separator)
            weekly_perf_pct = _parse_required_row_number(perf, "HAFTALIK", decimal_separator)
            monthly_perf_pct = _parse_required_row_number(perf, "1AYLIK", decimal_separator)
            ytd_perf_pct = _parse_required_row_number(perf, "YTD", decimal_separator)
            yearly_perf_pct = _parse_required_row_number(perf, "1YILLIK", decimal_separator)
            if last_price <= 0 or high_price <= 0 or low_price <= 0 or volume < 0:
                raise ValueError("price and volume values are outside their valid domain")
        except (KeyError, ValueError):
            skipped_malformed_count += 1
            continue

        if ticker in used_tickers:
            skipped_symbol_conflict_count += 1
            skipped_unmapped_count += 1
            unmapped_names.append(company_name)
            continue
        used_tickers.add(ticker)

        mapped_count += 1
        if used_source_symbol:
            source_symbol_count += 1
        else:
            ticker_map_fallback_count += 1

        mapped_ticker = _resolve_ticker(ticker_map, company_name)
        if used_source_symbol and mapped_ticker and mapped_ticker != ticker:
            source_map_disagreement_count += 1

        snapshots.append(
            MarketSnapshot(
                date=target_date,
                ticker=ticker,
                company_name=company_name,
                last_price=last_price,
                high_price=high_price,
                low_price=low_price,
                daily_change_pct=daily_pct,
                volume=volume,
                weekly_perf_pct=weekly_perf_pct,
                monthly_perf_pct=monthly_perf_pct,
                ytd_perf_pct=ytd_perf_pct,
                yearly_perf_pct=yearly_perf_pct,
                technical_hourly=tech["SAATLIK"].strip(),
                technical_daily=tech["GUNLUK"].strip(),
                technical_weekly=tech["HAFTALIK"].strip(),
                technical_monthly=tech["AYLIK"].strip(),
                avg_volume_3m=_parse_optional_number(fund.get("ORTALAMAHACIM3AY", ""), decimal_separator),
                market_cap=_parse_optional_number(fund.get("PIYASADEGERI", ""), decimal_separator),
                beta=_parse_optional_number(fund.get("BETA", ""), decimal_separator),
                revenue=_parse_optional_number(fund.get("GELIR", ""), decimal_separator),
                pe_ratio=_parse_optional_number(fund.get("FIYATKAZANCORANI", ""), decimal_separator),
            )
        )
        price_rows.append((ticker, target_date, reference_price, last_price, volume))

    distinct_tickers = len({snapshot.ticker for snapshot in snapshots})
    eligible_rows = max(len(fiyat) - skipped_non_equity_count - skipped_stale_count, 0)
    ticker_coverage = _validate_live_ticker_coverage(len(fiyat), eligible_rows, distinct_tickers)
    source_files = ["fiyat.csv", "performans.csv", "teknik.csv", "temel.csv"]
    price_basis = "previous_close_to_last_from_daily_change_pct"

    snapshot_id = persist_daily_snapshot(
        settings=settings,
        snapshot_date=target_date,
        source_label=DAILY_CSV_SOURCE,
        source_dir=data_dir,
        market_rows=snapshots,
        price_rows=price_rows,
        quality={
            "rows_read": len(snapshots),
            "distinct_tickers": distinct_tickers,
            "mapped_count": mapped_count,
            "skipped_non_equity_count": skipped_non_equity_count,
            "skipped_unmapped_count": skipped_unmapped_count,
            "skipped_malformed_count": skipped_malformed_count,
            "ticker_coverage": round(ticker_coverage, 4),
            "decimal_separator": decimal_separator,
            "price_basis": price_basis,
            "source_files": source_files,
            "unmapped_names": unmapped_names,
            "market_date": market_check.market_date.isoformat() if market_check.market_date else None,
            "skipped_stale_count": skipped_stale_count,
            "market_date_override": market_date_override,
        },
    )
    return json.dumps(
        {
            "snapshot_id": snapshot_id,
            "snapshot_date": target_date.isoformat(),
            "rows_read": len(snapshots),
            "distinct_generated_tickers": distinct_tickers,
            "mapped_count": mapped_count,
            "fallback_count": skipped_unmapped_count,
            "source_symbol_count": source_symbol_count,
            "ticker_map_fallback_count": ticker_map_fallback_count,
            "skipped_symbol_conflict_count": skipped_symbol_conflict_count,
            "skipped_duplicate_name_count": skipped_duplicate_name_count,
            "invalid_symbol_count": invalid_symbol_count,
            "source_map_disagreement_count": source_map_disagreement_count,
            "skipped_non_equity_count": skipped_non_equity_count,
            "skipped_unmapped_count": skipped_unmapped_count,
            "skipped_malformed_count": skipped_malformed_count,
            "market_date": market_check.market_date.isoformat() if market_check.market_date else None,
            "market_date_status": market_check.status,
            "market_date_override": market_date_override,
            "skipped_stale_count": skipped_stale_count,
            "zaman_missing_count": market_check.zaman_missing_count,
            "decimal_separator": decimal_separator,
            "ticker_coverage": round(ticker_coverage, 4),
            "price_basis": price_basis,
            "source_files": source_files,
        },
        indent=2,
    )


def import_daily_csv_folder_command(
    settings: Settings, folder: str, *, allow_market_date_mismatch: bool = False
) -> str:
    folder_path = settings.base_dir / folder
    folder_date = folder_path.name
    target_trade_date = None
    if len(folder_date) == 8 and folder_date.isdigit():
        label_date = date(int(folder_date[:4]), int(folder_date[4:6]), int(folder_date[6:]))
        target_trade_date = label_date
        snapshot_date = previous_trading_session(label_date).isoformat()
    else:
        snapshot_date = folder_date
    result = json.loads(
        import_daily_csv_command(
            settings=settings,
            snapshot_date=snapshot_date,
            data_dir=folder,
            allow_market_date_mismatch=allow_market_date_mismatch,
        )
    )
    if target_trade_date is not None:
        result["target_trade_date"] = target_trade_date.isoformat()
    return json.dumps(result, indent=2)
