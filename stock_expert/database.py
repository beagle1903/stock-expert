from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Iterable, Iterator, NotRequired, TypedDict

from stock_expert.config import Settings
from stock_expert.benchmark import UniverseBenchmark
from stock_expert.constants import MIN_DAILY_WIN_RETURN, STORED_CANDIDATE_RANKS, STRATEGY_FAMILY_QUANT
from stock_expert.models import (
    LlmShadowPublication,
    LlmStrategyRunRecord,
    MarketSnapshot,
    PickRow,
    PriceBar,
    SignalRow,
    Weights,
)
from stock_expert.open_close import BarCheck, check_open_close_bar, open_close_return
from stock_expert.pilot import (
    LLM_PILOT_DECISION_REASON,
    LLM_PILOT_PREFIX,
    PILOT_NAME,
    evaluate_pilot_sessions,
)
from stock_expert.session_coverage import CoverageSnapshot
from stock_expert.signal_window import SignalWindowCoverage

if TYPE_CHECKING:
    from stock_expert.datastore import DatastoreBar


MAX_SNAPSHOT_MAPPING_FAILURES = 50
YAHOO_OHLCV_SOURCE = "yahoo_ohlcv"
BIST_DATASTORE_SOURCE = "bist_datastore"
DAILY_CSV_SOURCE = "daily_csv"
LEGACY_SOURCE = "legacy"
OPERATIONAL_SNAPSHOT_SOURCES = (DAILY_CSV_SOURCE, LEGACY_SOURCE)
# Allow-list: only these labels may feed ranking, selection, review pricing, and
# price-history windows. Any other label (yahoo_ohlcv, yahoo_history_browser,
# future repair labels) is non-operational by default. Built from constants only.
OPERATIONAL_SNAPSHOT_SQL = "source_label IN ({})".format(
    ", ".join(f"'{label}'" for label in OPERATIONAL_SNAPSHOT_SOURCES)
)


class SnapshotQuality(TypedDict):
    rows_read: int
    distinct_tickers: int
    mapped_count: int
    skipped_non_equity_count: int
    skipped_unmapped_count: int
    skipped_malformed_count: int
    ticker_coverage: float
    decimal_separator: str
    price_basis: str
    source_files: list[str]
    unmapped_names: list[str]
    market_date: NotRequired[str | None]
    skipped_stale_count: NotRequired[int]
    market_date_override: NotRequired[bool]


SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source_label TEXT NOT NULL,
    source_dir TEXT NOT NULL,
    provenance_captured INTEGER NOT NULL DEFAULT 0,
    rows_read INTEGER,
    distinct_tickers INTEGER,
    mapped_count INTEGER,
    skipped_non_equity_count INTEGER,
    skipped_unmapped_count INTEGER,
    skipped_malformed_count INTEGER,
    ticker_coverage REAL,
    decimal_separator TEXT,
    price_basis TEXT,
    source_files_json TEXT,
    market_date TEXT,
    skipped_stale_count INTEGER,
    market_date_override INTEGER
);

CREATE TABLE IF NOT EXISTS snapshot_mapping_failures (
    snapshot_id INTEGER NOT NULL,
    failure_order INTEGER NOT NULL,
    company_name TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, failure_order),
    FOREIGN KEY (snapshot_id) REFERENCES snapshot_runs(id)
);

CREATE TABLE IF NOT EXISTS stocks (
    snapshot_id INTEGER NOT NULL DEFAULT 0,
    ticker TEXT NOT NULL,
    date TEXT NOT NULL,
    open_price REAL NOT NULL,
    close_price REAL NOT NULL,
    volume REAL NOT NULL,
    PRIMARY KEY (snapshot_id, ticker)
);

CREATE TABLE IF NOT EXISTS signals (
    snapshot_id INTEGER NOT NULL DEFAULT 0,
    ticker TEXT NOT NULL,
    date TEXT NOT NULL,
    kap_score REAL NOT NULL,
    momentum REAL NOT NULL,
    volume_spike REAL NOT NULL,
    PRIMARY KEY (snapshot_id, ticker)
);

CREATE TABLE IF NOT EXISTS picks (
    snapshot_id INTEGER NOT NULL DEFAULT 0,
    date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    score REAL NOT NULL,
    kap REAL NOT NULL,
    momentum REAL NOT NULL,
    volume REAL NOT NULL,
    risk TEXT NOT NULL,
    horizon TEXT NOT NULL,
    selection_bucket TEXT NOT NULL DEFAULT 'score_ranked',
    strategy_family TEXT NOT NULL DEFAULT 'quant' CHECK (strategy_family IN ('quant', 'llm')),
    PRIMARY KEY (snapshot_id, ticker)
);

CREATE TABLE IF NOT EXISTS weights (
    date TEXT PRIMARY KEY,
    kap_weight REAL NOT NULL,
    momentum_weight REAL NOT NULL,
    volume_weight REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS market_snapshots (
    snapshot_id INTEGER NOT NULL DEFAULT 0,
    date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    company_name TEXT NOT NULL,
    last_price REAL NOT NULL,
    high_price REAL NOT NULL,
    low_price REAL NOT NULL,
    daily_change_pct REAL NOT NULL,
    volume REAL NOT NULL,
    weekly_perf_pct REAL NOT NULL,
    monthly_perf_pct REAL NOT NULL,
    ytd_perf_pct REAL NOT NULL,
    yearly_perf_pct REAL NOT NULL,
    technical_hourly TEXT NOT NULL,
    technical_daily TEXT NOT NULL,
    technical_weekly TEXT NOT NULL,
    technical_monthly TEXT NOT NULL,
    avg_volume_3m REAL NOT NULL,
    market_cap REAL NOT NULL,
    beta REAL NOT NULL,
    revenue REAL NOT NULL DEFAULT 0,
    pe_ratio REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (snapshot_id, ticker)
);

CREATE TABLE IF NOT EXISTS review_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    as_of_date TEXT NOT NULL,
    review_date TEXT NOT NULL,
    avg_return REAL NOT NULL,
    win_rate REAL NOT NULL,
    pick_count INTEGER NOT NULL,
    wins INTEGER NOT NULL,
    momentum_weight REAL NOT NULL,
    volume_weight REAL NOT NULL,
    signal_snapshot_id INTEGER,
    weight_date TEXT,
    strategy_version TEXT NOT NULL DEFAULT 'score-v1',
    missed_movers_captured INTEGER NOT NULL DEFAULT 0,
    UNIQUE (as_of_date, review_date)
);

CREATE TABLE IF NOT EXISTS review_pick_results (
    review_run_id INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    score REAL NOT NULL,
    open_price REAL NOT NULL,
    close_price REAL NOT NULL,
    return_pct REAL NOT NULL,
    won INTEGER NOT NULL,
    PRIMARY KEY (review_run_id, ticker),
    FOREIGN KEY (review_run_id) REFERENCES review_runs(id)
);

CREATE TABLE IF NOT EXISTS candidate_outcomes (
    review_run_id INTEGER NOT NULL,
    signal_date TEXT NOT NULL,
    review_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    candidate_rank INTEGER NOT NULL,
    score REAL NOT NULL,
    momentum REAL NOT NULL,
    volume REAL NOT NULL,
    technical REAL NOT NULL,
    fundamental REAL NOT NULL,
    quality REAL NOT NULL,
    setup_penalty REAL NOT NULL,
    selected_score_ranked INTEGER NOT NULL,
    selected_bucketed INTEGER NOT NULL,
    bucketed_bucket TEXT,
    return_pct REAL NOT NULL,
    won INTEGER NOT NULL,
    PRIMARY KEY (signal_date, review_date, ticker),
    FOREIGN KEY (review_run_id) REFERENCES review_runs(id)
);

CREATE TABLE IF NOT EXISTS review_missed_mover_results (
    review_run_id INTEGER NOT NULL,
    mover_order INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    classification TEXT NOT NULL,
    reason TEXT NOT NULL,
    close_change_return REAL NOT NULL,
    data_status TEXT NOT NULL,
    candidate_rank INTEGER,
    selection_note TEXT NOT NULL,
    selection_bucket TEXT,
    momentum REAL,
    volume REAL,
    technical REAL,
    fundamental REAL,
    quality REAL,
    setup_penalty REAL,
    ma_trend REAL,
    liquidity REAL,
    total_boost REAL,
    net_adjustment REAL,
    PRIMARY KEY (review_run_id, ticker),
    UNIQUE (review_run_id, mover_order),
    FOREIGN KEY (review_run_id) REFERENCES review_runs(id)
);

CREATE TABLE IF NOT EXISTS strategy_pilot_state (
    pilot_name TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    started_signal_date TEXT NOT NULL,
    completed_sessions INTEGER NOT NULL DEFAULT 0,
    bucketed_session_wins INTEGER NOT NULL DEFAULT 0,
    score_compounded_return REAL NOT NULL DEFAULT 0,
    bucketed_compounded_return REAL NOT NULL DEFAULT 0,
    compounded_edge REAL NOT NULL DEFAULT 0,
    momentum_weight REAL NOT NULL,
    volume_weight REAL NOT NULL,
    decision_reason TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS strategy_pilot_picks (
    pilot_name TEXT NOT NULL,
    signal_snapshot_id INTEGER NOT NULL,
    signal_date TEXT NOT NULL,
    target_trade_date TEXT NOT NULL,
    strategy TEXT NOT NULL,
    ticker TEXT NOT NULL,
    selection_rank INTEGER NOT NULL,
    candidate_rank INTEGER NOT NULL,
    score REAL NOT NULL,
    selection_bucket TEXT NOT NULL,
    review_date TEXT,
    open_price REAL,
    close_price REAL,
    return_pct REAL,
    won INTEGER,
    strategy_family TEXT NOT NULL DEFAULT 'quant' CHECK (strategy_family IN ('quant', 'llm')),
    PRIMARY KEY (pilot_name, signal_snapshot_id, strategy, ticker),
    FOREIGN KEY (pilot_name) REFERENCES strategy_pilot_state(pilot_name)
);

CREATE TABLE IF NOT EXISTS strategy_pilot_sessions (
    pilot_name TEXT NOT NULL,
    signal_snapshot_id INTEGER NOT NULL,
    signal_date TEXT NOT NULL,
    review_date TEXT NOT NULL,
    strategy TEXT NOT NULL,
    pick_count INTEGER NOT NULL,
    evaluated_count INTEGER NOT NULL,
    wins INTEGER NOT NULL,
    avg_return REAL NOT NULL,
    is_complete INTEGER NOT NULL,
    strategy_family TEXT NOT NULL DEFAULT 'quant' CHECK (strategy_family IN ('quant', 'llm')),
    PRIMARY KEY (pilot_name, signal_snapshot_id, strategy),
    FOREIGN KEY (pilot_name) REFERENCES strategy_pilot_state(pilot_name)
);

CREATE TABLE IF NOT EXISTS signal_window_coverage (
    snapshot_id INTEGER PRIMARY KEY REFERENCES snapshot_runs(id),
    signal_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('contiguous', 'gap')),
    window_bars INTEGER NOT NULL,
    window_start TEXT NOT NULL,
    missing_sessions_json TEXT NOT NULL,
    non_session_dates_json TEXT NOT NULL,
    affected_components_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_strategy_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_snapshot_id INTEGER NOT NULL REFERENCES snapshot_runs(id),
    signal_date TEXT NOT NULL,
    target_trade_date TEXT NOT NULL,
    pilot_name TEXT,
    model_id TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    request_params_json TEXT NOT NULL,
    candidate_tickers_json TEXT NOT NULL,
    raw_response TEXT,
    parsed_picks_json TEXT,
    reasoning_text TEXT,
    status TEXT NOT NULL CHECK (status IN ('ok', 'invalid', 'error')),
    error_message TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    cost_usd REAL,
    latency_ms INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE (signal_snapshot_id, model_id, prompt_version)
);

CREATE TRIGGER IF NOT EXISTS llm_strategy_runs_immutable
BEFORE UPDATE ON llm_strategy_runs
BEGIN
    SELECT RAISE(ABORT, 'llm_strategy_runs rows are immutable evidence');
END;

CREATE TRIGGER IF NOT EXISTS llm_strategy_runs_no_delete
BEFORE DELETE ON llm_strategy_runs
BEGIN
    SELECT RAISE(ABORT, 'llm_strategy_runs rows are immutable evidence');
END;

CREATE TABLE IF NOT EXISTS review_universe_benchmarks (
    review_run_id INTEGER PRIMARY KEY,
    review_date TEXT NOT NULL,
    review_snapshot_id INTEGER,
    universe_size INTEGER NOT NULL,
    mean_return REAL NOT NULL,
    median_return REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (review_run_id) REFERENCES review_runs(id)
);

CREATE TRIGGER IF NOT EXISTS review_universe_benchmarks_immutable
BEFORE UPDATE ON review_universe_benchmarks
BEGIN
    SELECT RAISE(ABORT, 'review_universe_benchmarks rows are immutable evidence');
END;

CREATE TRIGGER IF NOT EXISTS review_universe_benchmarks_no_delete
BEFORE DELETE ON review_universe_benchmarks
BEGIN
    SELECT RAISE(ABORT, 'review_universe_benchmarks rows are immutable evidence');
END;

CREATE INDEX IF NOT EXISTS idx_snapshot_runs_date_id
ON snapshot_runs(snapshot_date, id DESC);

CREATE INDEX IF NOT EXISTS idx_candidate_outcomes_review_rank
ON candidate_outcomes(review_date DESC, candidate_rank);

CREATE INDEX IF NOT EXISTS idx_review_missed_movers_order
ON review_missed_mover_results(review_run_id, mover_order);

CREATE INDEX IF NOT EXISTS idx_strategy_pilot_sessions_order
ON strategy_pilot_sessions(pilot_name, signal_snapshot_id, strategy);

CREATE INDEX IF NOT EXISTS idx_llm_strategy_runs_signal_date
ON llm_strategy_runs(signal_date);
"""


@contextmanager
def connect(settings: Settings) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(settings.db_path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def init_db(settings: Settings) -> None:
    with connect(settings) as conn:
        conn.executescript(SCHEMA)
        _migrate_intraday_snapshots(conn)
        _ensure_market_snapshot_enrichment_columns(conn)
        _ensure_picks_selection_bucket_column(conn)
        _ensure_strategy_family_columns(conn)
        _ensure_review_integrity(conn)
        _ensure_snapshot_provenance(conn)
        _apply_versioned_migrations(conn)


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row["name"] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _legacy_snapshot_dates(conn: sqlite3.Connection) -> list[str]:
    dates: set[str] = set()
    for table in ("stocks", "signals", "picks", "market_snapshots"):
        if conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
            dates.update(row["date"] for row in conn.execute(f"SELECT DISTINCT date FROM {table}"))
    return sorted(dates)


def _legacy_snapshot_map_sql() -> str:
    return """
        SELECT snapshot_date, MIN(id) AS id
        FROM snapshot_runs
        WHERE source_label = 'legacy'
        GROUP BY snapshot_date
    """


def _migrate_intraday_snapshots(conn: sqlite3.Connection) -> None:
    old_schema = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'stocks'").fetchone()
    if not old_schema or _has_column(conn, "stocks", "snapshot_id"):
        return

    for day in _legacy_snapshot_dates(conn):
        conn.execute(
            """
            INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
            VALUES (?, 'legacy', 'data archive')
            """,
            (day,),
        )

    legacy_tables = [table for table in ("stocks", "signals", "picks", "market_snapshots") if not _has_column(conn, table, "snapshot_id")]
    for table in legacy_tables:
        conn.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")

    conn.executescript(SCHEMA)
    snapshot_map = _legacy_snapshot_map_sql()
    if "stocks" in legacy_tables:
        conn.execute(
            f"""
            INSERT INTO stocks (snapshot_id, ticker, date, open_price, close_price, volume)
            SELECT m.id, s.ticker, s.date, s.open_price, s.close_price, s.volume
            FROM stocks_legacy s
            JOIN ({snapshot_map}) m ON m.snapshot_date = s.date
            """
        )
        conn.execute("DROP TABLE stocks_legacy")
    if "signals" in legacy_tables:
        conn.execute(
            f"""
            INSERT INTO signals (snapshot_id, ticker, date, kap_score, momentum, volume_spike)
            SELECT m.id, s.ticker, s.date, s.kap_score, s.momentum, s.volume_spike
            FROM signals_legacy s
            JOIN ({snapshot_map}) m ON m.snapshot_date = s.date
            """
        )
        conn.execute("DROP TABLE signals_legacy")
    if "picks" in legacy_tables:
        conn.execute(
            f"""
            INSERT INTO picks (snapshot_id, date, ticker, score, kap, momentum, volume, risk, horizon)
            SELECT m.id, p.date, p.ticker, p.score, p.kap, p.momentum, p.volume, p.risk, p.horizon
            FROM picks_legacy p
            JOIN ({snapshot_map}) m ON m.snapshot_date = p.date
            """
        )
        conn.execute("DROP TABLE picks_legacy")
    if "market_snapshots" in legacy_tables:
        conn.execute(
            f"""
            INSERT INTO market_snapshots (
                snapshot_id, date, ticker, company_name, last_price, high_price, low_price,
                daily_change_pct, volume, weekly_perf_pct, monthly_perf_pct, ytd_perf_pct,
                yearly_perf_pct, technical_hourly, technical_daily, technical_weekly,
                technical_monthly, avg_volume_3m, market_cap, beta, revenue, pe_ratio
            )
            SELECT
                m.id, ms.date, ms.ticker, ms.company_name, ms.last_price, ms.high_price,
                ms.low_price, ms.daily_change_pct, ms.volume, ms.weekly_perf_pct,
                ms.monthly_perf_pct, ms.ytd_perf_pct, ms.yearly_perf_pct,
                ms.technical_hourly, ms.technical_daily, ms.technical_weekly,
                ms.technical_monthly, ms.avg_volume_3m, ms.market_cap, ms.beta, 0.0, 0.0
            FROM market_snapshots_legacy ms
            JOIN ({snapshot_map}) m ON m.snapshot_date = ms.date
            """
        )
        conn.execute("DROP TABLE market_snapshots_legacy")


def _ensure_market_snapshot_enrichment_columns(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'market_snapshots'").fetchone():
        return
    if not _has_column(conn, "market_snapshots", "revenue"):
        conn.execute("ALTER TABLE market_snapshots ADD COLUMN revenue REAL NOT NULL DEFAULT 0")
    if not _has_column(conn, "market_snapshots", "pe_ratio"):
        conn.execute("ALTER TABLE market_snapshots ADD COLUMN pe_ratio REAL NOT NULL DEFAULT 0")


def _ensure_picks_selection_bucket_column(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'picks'").fetchone():
        return
    if not _has_column(conn, "picks", "selection_bucket"):
        conn.execute("ALTER TABLE picks ADD COLUMN selection_bucket TEXT NOT NULL DEFAULT 'score_ranked'")


_STRATEGY_FAMILY_TABLES = ("picks", "strategy_pilot_picks", "strategy_pilot_sessions")


def _ensure_strategy_family_columns(conn: sqlite3.Connection) -> None:
    """Add strategy_family to pre-#66 tables; existing rows backfill to 'quant'."""
    for table in _STRATEGY_FAMILY_TABLES:
        if not conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
            continue
        if not _has_column(conn, table, "strategy_family"):
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN strategy_family TEXT NOT NULL DEFAULT 'quant' "
                "CHECK (strategy_family IN ('quant', 'llm'))"
            )


def _ensure_review_integrity(conn: sqlite3.Connection) -> None:
    if not _has_column(conn, "review_runs", "signal_snapshot_id"):
        conn.execute("ALTER TABLE review_runs ADD COLUMN signal_snapshot_id INTEGER")
    if not _has_column(conn, "review_runs", "weight_date"):
        conn.execute("ALTER TABLE review_runs ADD COLUMN weight_date TEXT")
    if not _has_column(conn, "review_runs", "strategy_version"):
        conn.execute("ALTER TABLE review_runs ADD COLUMN strategy_version TEXT NOT NULL DEFAULT 'score-v1'")
    if not _has_column(conn, "review_runs", "missed_movers_captured"):
        conn.execute("ALTER TABLE review_runs ADD COLUMN missed_movers_captured INTEGER NOT NULL DEFAULT 0")
    if not _has_column(conn, "candidate_outcomes", "review_run_id"):
        conn.execute("ALTER TABLE candidate_outcomes ADD COLUMN review_run_id INTEGER")

    duplicate_ids = [
        int(row["id"])
        for row in conn.execute(
            """
            SELECT id
            FROM review_runs
            WHERE id NOT IN (
                SELECT MAX(id)
                FROM review_runs
                GROUP BY as_of_date, review_date
            )
            """
        )
    ]
    if duplicate_ids:
        placeholders = ",".join("?" for _ in duplicate_ids)
        conn.execute(f"DELETE FROM review_missed_mover_results WHERE review_run_id IN ({placeholders})", duplicate_ids)
        conn.execute(f"DELETE FROM review_pick_results WHERE review_run_id IN ({placeholders})", duplicate_ids)
        conn.execute(f"DELETE FROM review_runs WHERE id IN ({placeholders})", duplicate_ids)
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_review_runs_signal_review
        ON review_runs(as_of_date, review_date)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_candidate_outcomes_review_rank
        ON candidate_outcomes(review_date DESC, candidate_rank)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_review_missed_movers_order
        ON review_missed_mover_results(review_run_id, mover_order)
        """
    )


# PRAGMA user_version: 1 = candidate_outcomes rebuilt with an owning review (#51);
# 2 = snapshot_runs records the Zaman market date and stale-row count (#46);
# 3 = open_close_returns, the secondary Yahoo open-to-close evidence (#50);
# 4 = deep_candidate_outcomes, review outcomes below the top stored ranks (#98);
# 5 = open_close_returns also accepts Borsa Istanbul DataStore bars (#121).
SCHEMA_VERSION = 5

# Secondary, source-labeled open-to-close return per (review date, ticker) for
# reviewed picks and both bucketed-default pilot arms (#50). Kept apart from every
# primary figure (review_pick_results, strategy_pilot_picks, candidate_outcomes):
# nothing in ranking, selection, pilot decisions, or primary review returns reads
# it. Rows are insert-once; a missing row is reported as not_captured.
_OPEN_CLOSE_RETURNS_STATEMENTS = (
    f"""
    CREATE TABLE IF NOT EXISTS open_close_returns (
        review_date TEXT NOT NULL,
        ticker TEXT NOT NULL,
        source_label TEXT NOT NULL CHECK (source_label IN ('{YAHOO_OHLCV_SOURCE}', '{BIST_DATASTORE_SOURCE}')),
        source_snapshot_id INTEGER NOT NULL REFERENCES snapshot_runs(id),
        open_price REAL NOT NULL CHECK (open_price > 0),
        close_price REAL NOT NULL CHECK (close_price > 0),
        return_pct REAL NOT NULL,
        captured_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (review_date, ticker)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS open_close_returns_immutable
    BEFORE UPDATE ON open_close_returns
    BEGIN
        SELECT RAISE(ABORT, 'open_close_returns rows are immutable evidence');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS open_close_returns_no_delete
    BEFORE DELETE ON open_close_returns
    BEGIN
        SELECT RAISE(ABORT, 'open_close_returns rows are immutable evidence');
    END
    """,
)

# Outcomes of ranked candidates below STORED_CANDIDATE_RANKS (#98), written once with
# their review. Kept apart from candidate_outcomes so its readers (exposure, rolling
# diagnostics, factor evidence, web API) stay on the top ranks. Only the reporting-only
# comparisons read it. Earlier reviews have no rows and are never backfilled.
_DEEP_CANDIDATE_OUTCOMES_STATEMENTS = (
    f"""
    CREATE TABLE IF NOT EXISTS deep_candidate_outcomes (
        review_run_id INTEGER NOT NULL REFERENCES review_runs(id),
        ticker TEXT NOT NULL,
        candidate_rank INTEGER NOT NULL CHECK (candidate_rank > {STORED_CANDIDATE_RANKS}),
        score REAL NOT NULL,
        momentum REAL NOT NULL,
        volume REAL NOT NULL,
        technical REAL NOT NULL,
        fundamental REAL NOT NULL,
        quality REAL NOT NULL,
        setup_penalty REAL NOT NULL,
        selected_score_ranked INTEGER NOT NULL,
        selected_bucketed INTEGER NOT NULL,
        bucketed_bucket TEXT,
        return_pct REAL NOT NULL,
        won INTEGER NOT NULL,
        PRIMARY KEY (review_run_id, ticker)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS deep_candidate_outcomes_immutable
    BEFORE UPDATE ON deep_candidate_outcomes
    BEGIN
        SELECT RAISE(ABORT, 'deep_candidate_outcomes rows are immutable evidence');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS deep_candidate_outcomes_no_delete
    BEFORE DELETE ON deep_candidate_outcomes
    BEGIN
        SELECT RAISE(ABORT, 'deep_candidate_outcomes rows are immutable evidence');
    END
    """,
)

# Columns added by user_version 2. Existing snapshots keep NULL: not captured.
_SNAPSHOT_MARKET_DATE_COLUMNS = {
    "market_date": "TEXT",
    "skipped_stale_count": "INTEGER",
    "market_date_override": "INTEGER",
}

_CANDIDATE_OUTCOME_COLUMNS = (
    "signal_date, review_date, ticker, candidate_rank, score, momentum, volume, technical, "
    "fundamental, quality, setup_penalty, selected_score_ranked, selected_bucketed, "
    "bucketed_bucket, return_pct, won"
)


def _apply_versioned_migrations(conn: sqlite3.Connection) -> None:
    if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= SCHEMA_VERSION:
        return
    # Earlier init_db steps may hold an implicit transaction; finish it so the rebuild
    # runs in its own explicit transaction and rolls back as one unit.
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Another process may have migrated while this one waited for the write lock.
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= SCHEMA_VERSION:
            conn.execute("COMMIT")
            return
        if version < 1:
            _rebuild_candidate_outcome_owners(conn)
            _check_candidate_outcome_foreign_keys(conn)
        if version < 2:
            _add_snapshot_market_date_columns(conn)
        if version < 3:
            _create_open_close_returns(conn)
        if version < 4:
            _create_deep_candidate_outcomes(conn)
        if version in (3, 4):
            _widen_open_close_sources(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _add_snapshot_market_date_columns(conn: sqlite3.Connection) -> None:
    # A fresh database already has them from SCHEMA.
    for name, definition in _SNAPSHOT_MARKET_DATE_COLUMNS.items():
        if not _has_column(conn, "snapshot_runs", name):
            conn.execute(f"ALTER TABLE snapshot_runs ADD COLUMN {name} {definition}")


def _create_open_close_returns(conn: sqlite3.Connection) -> None:
    # Statement by statement: executescript would commit the migration transaction.
    for statement in _OPEN_CLOSE_RETURNS_STATEMENTS:
        conn.execute(statement)


def _widen_open_close_sources(conn: sqlite3.Connection) -> None:
    """Rebuild open_close_returns for the wider source CHECK, which SQLite cannot alter.
    Rows are copied unchanged; the triggers are dropped first because their names stay taken."""
    conn.execute("DROP TRIGGER IF EXISTS open_close_returns_immutable")
    conn.execute("DROP TRIGGER IF EXISTS open_close_returns_no_delete")
    conn.execute("ALTER TABLE open_close_returns RENAME TO open_close_returns_old")
    _create_open_close_returns(conn)
    conn.execute("INSERT INTO open_close_returns SELECT * FROM open_close_returns_old")
    conn.execute("DROP TABLE open_close_returns_old")


def _create_deep_candidate_outcomes(conn: sqlite3.Connection) -> None:
    for statement in _DEEP_CANDIDATE_OUTCOMES_STATEMENTS:
        conn.execute(statement)


def _candidate_outcomes_table_sql() -> str:
    start = SCHEMA.index("CREATE TABLE IF NOT EXISTS candidate_outcomes (")
    return SCHEMA[start : SCHEMA.index(");", start) + 2]


def _rebuild_candidate_outcome_owners(conn: sqlite3.Connection) -> None:
    """Rebuild candidate_outcomes so every row is owned by a review run (#51).

    Owner = the review_runs row with the same (signal_date, review_date); that pair is
    unique on review_runs, so the dates decide ownership even when a legacy
    review_run_id is NULL, dangling (deleted duplicate run) or points elsewhere.
    Rows with no matching review are moved, unchanged, to candidate_outcomes_orphans.
    The (signal_date, review_date, ticker) primary key already rules out duplicates.
    """
    conn.execute("ALTER TABLE candidate_outcomes RENAME TO candidate_outcomes_legacy")
    conn.execute("DROP INDEX IF EXISTS idx_candidate_outcomes_review_rank")
    conn.execute(_candidate_outcomes_table_sql())
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_candidate_outcomes_review_rank
        ON candidate_outcomes(review_date DESC, candidate_rank)
        """
    )
    conn.execute(
        f"""
        INSERT INTO candidate_outcomes (review_run_id, {_CANDIDATE_OUTCOME_COLUMNS})
        SELECT rr.id, {", ".join(f"co.{name.strip()}" for name in _CANDIDATE_OUTCOME_COLUMNS.split(","))}
        FROM candidate_outcomes_legacy co
        JOIN review_runs rr
            ON rr.as_of_date = co.signal_date
            AND rr.review_date = co.review_date
        """
    )
    orphan_filter = """
        FROM candidate_outcomes_legacy co
        WHERE NOT EXISTS (
            SELECT 1 FROM review_runs rr
            WHERE rr.as_of_date = co.signal_date AND rr.review_date = co.review_date
        )
    """
    if conn.execute(f"SELECT 1 {orphan_filter} LIMIT 1").fetchone():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_outcomes_orphans (
                signal_date TEXT NOT NULL,
                review_date TEXT NOT NULL,
                ticker TEXT NOT NULL,
                candidate_rank INTEGER NOT NULL,
                score REAL NOT NULL,
                momentum REAL NOT NULL,
                volume REAL NOT NULL,
                technical REAL NOT NULL,
                fundamental REAL NOT NULL,
                quality REAL NOT NULL,
                setup_penalty REAL NOT NULL,
                selected_score_ranked INTEGER NOT NULL,
                selected_bucketed INTEGER NOT NULL,
                bucketed_bucket TEXT,
                return_pct REAL NOT NULL,
                won INTEGER NOT NULL,
                legacy_review_run_id INTEGER,
                quarantined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (signal_date, review_date, ticker)
            )
            """
        )
        legacy_owner = "co.review_run_id" if _has_column(conn, "candidate_outcomes_legacy", "review_run_id") else "NULL"
        conn.execute(
            f"""
            INSERT INTO candidate_outcomes_orphans ({_CANDIDATE_OUTCOME_COLUMNS}, legacy_review_run_id)
            SELECT {", ".join(f"co.{name.strip()}" for name in _CANDIDATE_OUTCOME_COLUMNS.split(","))},
                {legacy_owner}
            {orphan_filter}
            """
        )
    conn.execute("DROP TABLE candidate_outcomes_legacy")


def _check_candidate_outcome_foreign_keys(conn: sqlite3.Connection) -> None:
    violations = conn.execute("PRAGMA foreign_key_check(candidate_outcomes)").fetchall()
    if violations:
        raise sqlite3.IntegrityError(
            f"candidate_outcomes has {len(violations)} rows without a review_runs owner"
        )


def _ensure_snapshot_provenance(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'snapshot_runs'").fetchone():
        return
    columns = {
        "provenance_captured": "INTEGER NOT NULL DEFAULT 0",
        "rows_read": "INTEGER",
        "distinct_tickers": "INTEGER",
        "mapped_count": "INTEGER",
        "skipped_non_equity_count": "INTEGER",
        "skipped_unmapped_count": "INTEGER",
        "skipped_malformed_count": "INTEGER",
        "ticker_coverage": "REAL",
        "decimal_separator": "TEXT",
        "price_basis": "TEXT",
        "source_files_json": "TEXT",
    }
    for name, definition in columns.items():
        if not _has_column(conn, "snapshot_runs", name):
            conn.execute(f"ALTER TABLE snapshot_runs ADD COLUMN {name} {definition}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS snapshot_mapping_failures (
            snapshot_id INTEGER NOT NULL,
            failure_order INTEGER NOT NULL,
            company_name TEXT NOT NULL,
            PRIMARY KEY (snapshot_id, failure_order),
            FOREIGN KEY (snapshot_id) REFERENCES snapshot_runs(id)
        )
        """
    )


def create_snapshot_run(settings: Settings, snapshot_date: date, source_label: str, source_dir: str) -> int:
    with connect(settings) as conn:
        cursor = conn.execute(
            """
            INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
            VALUES (?, ?, ?)
            """,
            (snapshot_date.isoformat(), source_label, source_dir),
        )
        return int(cursor.lastrowid)


def persist_daily_snapshot(
    settings: Settings,
    snapshot_date: date,
    source_label: str,
    source_dir: str,
    market_rows: Iterable[MarketSnapshot],
    price_rows: Iterable[tuple[str, date, float, float, float]],
    quality: SnapshotQuality | None = None,
) -> int:
    with connect(settings) as conn:
        cursor = conn.execute(
            """
            INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
            VALUES (?, ?, ?)
            """,
            (snapshot_date.isoformat(), source_label, source_dir),
        )
        snapshot_id = int(cursor.lastrowid)
        _upsert_market_snapshots_conn(conn, market_rows, snapshot_id)
        _upsert_prices_conn(
            conn,
            [(snapshot_id, ticker, day.isoformat(), open_p, close_p, volume) for ticker, day, open_p, close_p, volume in price_rows],
        )
        if quality is not None:
            conn.execute(
                """
                UPDATE snapshot_runs
                SET provenance_captured = 1,
                    rows_read = ?,
                    distinct_tickers = ?,
                    mapped_count = ?,
                    skipped_non_equity_count = ?,
                    skipped_unmapped_count = ?,
                    skipped_malformed_count = ?,
                    ticker_coverage = ?,
                    decimal_separator = ?,
                    price_basis = ?,
                    source_files_json = ?,
                    market_date = ?,
                    skipped_stale_count = ?,
                    market_date_override = ?
                WHERE id = ?
                """,
                (
                    quality["rows_read"],
                    quality["distinct_tickers"],
                    quality["mapped_count"],
                    quality["skipped_non_equity_count"],
                    quality["skipped_unmapped_count"],
                    quality["skipped_malformed_count"],
                    quality["ticker_coverage"],
                    quality["decimal_separator"],
                    quality["price_basis"],
                    json.dumps(quality["source_files"]),
                    quality.get("market_date"),
                    quality.get("skipped_stale_count"),
                    int(bool(quality.get("market_date_override", False))),
                    snapshot_id,
                ),
            )
            for failure_order, company_name in enumerate(quality["unmapped_names"][:MAX_SNAPSHOT_MAPPING_FAILURES]):
                conn.execute(
                    """
                    INSERT INTO snapshot_mapping_failures (snapshot_id, failure_order, company_name)
                    VALUES (?, ?, ?)
                    """,
                    (snapshot_id, failure_order, company_name),
                )
        return snapshot_id


def get_latest_snapshot_id(settings: Settings, target_date: date) -> int | None:
    with connect(settings) as conn:
        row = conn.execute(
            f"""
            SELECT id
            FROM snapshot_runs
            WHERE snapshot_date = ?
              AND {OPERATIONAL_SNAPSHOT_SQL}
            ORDER BY id DESC
            LIMIT 1
            """,
            (target_date.isoformat(),),
        ).fetchone()
    return int(row["id"]) if row else None


def _latest_snapshot_ids_between(conn: sqlite3.Connection, start_date: date, end_date: date) -> list[int]:
    rows = conn.execute(
            f"""
        SELECT id, snapshot_date
        FROM snapshot_runs
        WHERE snapshot_date BETWEEN ? AND ?
          AND {OPERATIONAL_SNAPSHOT_SQL}
        ORDER BY snapshot_date DESC, id DESC
        """,
        (start_date.isoformat(), end_date.isoformat()),
    )
    seen: set[str] = set()
    snapshot_ids: list[int] = []
    for row in rows:
        if row["snapshot_date"] in seen:
            continue
        seen.add(row["snapshot_date"])
        snapshot_ids.append(int(row["id"]))
    return snapshot_ids


def upsert_prices(settings: Settings, rows: Iterable[tuple]) -> None:
    raw_rows = list(rows)
    with connect(settings) as conn:
        legacy_dates = sorted({row[1] for row in raw_rows if len(row) == 5})
        snapshot_ids: dict[date, int] = {}
        if legacy_dates:
            placeholders = ",".join("?" for _ in legacy_dates)
            for row in conn.execute(
                f"""
                SELECT id, snapshot_date
                FROM snapshot_runs
                WHERE snapshot_date IN ({placeholders})
                  AND {OPERATIONAL_SNAPSHOT_SQL}
                ORDER BY id DESC
                """,
                [day.isoformat() for day in legacy_dates],
            ):
                snapshot_ids.setdefault(date.fromisoformat(row["snapshot_date"]), int(row["id"]))
            for day in legacy_dates:
                if day in snapshot_ids:
                    continue
                cursor = conn.execute(
                    """
                    INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
                    VALUES (?, ?, 'unknown')
                    """,
                    (day.isoformat(), LEGACY_SOURCE),
                )
                snapshot_ids[day] = int(cursor.lastrowid)

        normalized = []
        for row in raw_rows:
            if len(row) == 6:
                snapshot_id, ticker, day, open_p, close_p, volume = row
            else:
                ticker, day, open_p, close_p, volume = row
                snapshot_id = snapshot_ids[day]
            normalized.append((snapshot_id, ticker, day.isoformat(), open_p, close_p, volume))
        _upsert_prices_conn(conn, normalized)


def persist_yahoo_prices(
    settings: Settings,
    rows: Iterable[tuple[str, date, float, float, float]],
    source_dir: str = "data/yahoo_ohlcv.csv",
    fetched_at: datetime | None = None,
) -> dict[date, int]:
    """Store Yahoo bars as source-owned yahoo_ohlcv runs.

    ``fetched_at`` (UTC) is when the download started; when given it becomes the
    runs' ``imported_at``, so the open-to-close after-close gate (#50) sees the
    earliest moment any bar in the batch was retrieved, not the batch's save time.
    """
    raw_rows = list(rows)
    imported_at = (
        fetched_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if fetched_at is not None else None
    )
    if not raw_rows:
        return {}
    snapshot_ids: dict[date, int] = {}
    normalized: list[tuple[int, str, str, float, float, float]] = []
    with connect(settings) as conn:
        for ticker, day, open_p, close_p, volume in raw_rows:
            if day not in snapshot_ids:
                cursor = conn.execute(
                    """
                    INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir, imported_at)
                    VALUES (?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))
                    """,
                    (day.isoformat(), YAHOO_OHLCV_SOURCE, source_dir, imported_at),
                )
                snapshot_ids[day] = int(cursor.lastrowid)
            normalized.append((snapshot_ids[day], ticker, day.isoformat(), open_p, close_p, volume))
        _upsert_prices_conn(conn, normalized)
        # Late fill (#50): Yahoo bars that arrive after a review add the missing
        # secondary rows for already-reviewed picks; primary results are untouched.
        for day in snapshot_ids:
            _capture_open_close_returns_conn(conn, day)
    return snapshot_ids


# A Yahoo run counts for open-to-close only when imported after the review day's
# close: BIST closes 18:00 Istanbul (15:00 UTC) plus the closing auction, and
# snapshot_runs.imported_at is UTC. An intraday download would otherwise freeze a
# partial bar as permanent evidence (#50, same risk as #46).
OPEN_CLOSE_MIN_IMPORT_UTC_TIME = "15:30:00"


def capture_open_close_returns(settings: Settings, review_date: date) -> int:
    with connect(settings) as conn:
        return _capture_open_close_returns_conn(conn, review_date)


def _reviewed_prices_conn(conn: sqlite3.Connection, review_date: date) -> dict[str, tuple[float | None, float | None]]:
    """Stored (previous close, close) per ticker that may get an open-to-close row:
    operational review picks and both bucketed-default pilot arms, not LLM shadow pilots."""
    rows = conn.execute(
        """
        SELECT pilot.ticker, pilot.open_price, pilot.close_price
        FROM strategy_pilot_picks AS pilot
        WHERE pilot.pilot_name = :pilot AND pilot.review_date = :day
        UNION ALL
        SELECT result.ticker, result.open_price, result.close_price
        FROM review_pick_results AS result
        JOIN review_runs AS review ON review.id = result.review_run_id
        WHERE review.review_date = :day
        """,
        {"day": review_date.isoformat(), "pilot": PILOT_NAME},
    ).fetchall()
    # Review picks come last, so they win: they are the primary evidence and, unlike
    # a pilot arm's, never NULL. Both are priced from the same review-date snapshot.
    return {str(row["ticker"]): (row["open_price"], row["close_price"]) for row in rows}


def _uncaptured_open_close_bars_conn(conn: sqlite3.Connection, review_date: date) -> list[dict[str, object]]:
    """The newest usable ``yahoo_ohlcv`` bar per reviewed ticker with no captured row,
    each with its check against the stored review price (#121).

    Only bars dated ``review_date`` itself count, so no later bar can leak in, and
    only from a run imported after that day's close, so never a partial intraday bar.
    The previous close comes from the same download: an adjustment between two
    downloads would otherwise change the scale inside the daily return.
    """
    day = review_date.isoformat()
    reviewed = _reviewed_prices_conn(conn, review_date)
    rows = conn.execute(
        f"""
        SELECT s.ticker, s.snapshot_id, s.open_price, s.close_price, r.imported_at, r.source_dir
        FROM stocks AS s
        JOIN snapshot_runs AS r ON r.id = s.snapshot_id
        WHERE r.source_label = '{YAHOO_OHLCV_SOURCE}'
          AND r.snapshot_date = :day
          AND r.imported_at >= :after_close
          AND s.date = :day
          AND s.open_price > 0
          AND s.close_price > 0
          AND s.ticker NOT IN (SELECT ticker FROM open_close_returns WHERE review_date = :day)
        ORDER BY s.snapshot_id
        """,
        {"day": day, "after_close": f"{day} {OPEN_CLOSE_MIN_IMPORT_UTC_TIME}"},
    ).fetchall()
    newest = {str(row["ticker"]): row for row in rows if str(row["ticker"]) in reviewed}
    bars = []
    for ticker, row in sorted(newest.items()):
        previous = conn.execute(
            f"""
            SELECT s.close_price
            FROM snapshot_runs AS r
            JOIN stocks AS s ON s.snapshot_id = r.id
            WHERE r.source_label = '{YAHOO_OHLCV_SOURCE}'
              AND r.imported_at = ? AND r.source_dir = ? AND r.snapshot_date < ?
              AND s.ticker = ? AND s.close_price > 0
            ORDER BY r.snapshot_date DESC, r.id DESC
            LIMIT 1
            """,
            (row["imported_at"], row["source_dir"], day, ticker),
        ).fetchone()
        stored_previous_close, stored_close = reviewed[ticker]
        bars.append(
            {
                "ticker": ticker,
                "snapshot_id": int(row["snapshot_id"]),
                "open_price": float(row["open_price"]),
                "close_price": float(row["close_price"]),
                "previous_close": float(previous["close_price"]) if previous is not None else None,
                "stored_previous_close": stored_previous_close,
                "stored_close": stored_close,
                "check": check_open_close_bar(
                    stored_previous_close,
                    stored_close,
                    float(row["close_price"]),
                    float(previous["close_price"]) if previous is not None else None,
                ),
            }
        )
    return bars


def _capture_open_close_returns_conn(conn: sqlite3.Connection, review_date: date) -> int:
    """Record the secondary Yahoo open-to-close return for one review date (#50).

    Insert-once, so a bar is captured only when it agrees with the stored review
    price (#121); ``open_close_capture_status`` reports the ones that do not.
    Nothing here touches a primary figure. Returns rows added.
    """
    agreeing = [bar for bar in _uncaptured_open_close_bars_conn(conn, review_date) if bar["check"].agrees]
    conn.executemany(
        """
        INSERT OR IGNORE INTO open_close_returns (
            review_date, ticker, source_label, source_snapshot_id,
            open_price, close_price, return_pct
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                review_date.isoformat(),
                bar["ticker"],
                YAHOO_OHLCV_SOURCE,
                bar["snapshot_id"],
                bar["open_price"],
                bar["close_price"],
                open_close_return(bar["open_price"], bar["close_price"]),
            )
            for bar in agreeing
        ],
    )
    return len(agreeing)


def _disagreement(day: date, ticker: str, check: BarCheck, stored: tuple, bar_close: float, bar_previous: float | None) -> dict[str, object]:
    return {
        "review_date": day.isoformat(),
        "ticker": ticker,
        "reason": check.status,
        "stored_previous_close": stored[0],
        "stored_close": stored[1],
        "bar_previous_close": bar_previous,
        "bar_close": bar_close,
    }


def import_open_close_bars(
    settings: Settings, bars: Iterable[DatastoreBar], source_label: str, dry_run: bool = False
) -> dict[str, object]:
    """Capture open-to-close rows from operator-supplied end-of-day files (#121).

    Only bars that become evidence are stored: a reviewed (review date, ticker) pair
    with no captured row, whose close agrees with the stored review price. Prices are
    taken as traded, so an adjusted file shows up as disagreements. Everything else is
    counted or listed. One transaction; ``dry_run`` reports without writing.
    """
    by_day: dict[date, dict[str, DatastoreBar]] = {}
    for bar in bars:
        by_day.setdefault(bar.day, {})[bar.ticker] = bar
    reviewed_count = already_captured = captured = 0
    disagreements: list[dict[str, object]] = []
    missing: list[dict[str, str]] = []
    with connect(settings) as conn:
        for day in sorted(by_day):
            reviewed = _reviewed_prices_conn(conn, day)
            done = {
                str(row["ticker"])
                for row in conn.execute("SELECT ticker FROM open_close_returns WHERE review_date = ?", (day.isoformat(),))
            }
            reviewed_count += len(reviewed)
            already_captured += len(reviewed.keys() & done)
            agreeing = []
            for ticker in sorted(reviewed.keys() - done):
                bar = by_day[day].get(ticker)
                if bar is None:
                    missing.append({"review_date": day.isoformat(), "ticker": ticker})
                    continue
                check = check_open_close_bar(*reviewed[ticker], bar.close_price, None)
                if check.agrees:
                    agreeing.append(bar)
                else:
                    disagreements.append(_disagreement(day, ticker, check, reviewed[ticker], bar.close_price, None))
            captured += len(agreeing)
            if agreeing and not dry_run:
                _insert_open_close_bars_conn(conn, day, agreeing, source_label)
    return {
        "reviewed": reviewed_count,
        "already_captured": already_captured,
        "captured": captured,
        "disagreements": disagreements,
        "missing": missing,
    }


def _insert_open_close_bars_conn(
    conn: sqlite3.Connection, day: date, bars: list[DatastoreBar], source_label: str
) -> None:
    snapshot_id = conn.execute(
        "INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir) VALUES (?, ?, ?)",
        (day.isoformat(), source_label, ", ".join(sorted({bar.file_name for bar in bars}))),
    ).lastrowid
    _upsert_prices_conn(
        conn,
        [(snapshot_id, bar.ticker, day.isoformat(), bar.open_price, bar.close_price, bar.volume) for bar in bars],
    )
    conn.executemany(
        """
        INSERT INTO open_close_returns (
            review_date, ticker, source_label, source_snapshot_id,
            open_price, close_price, return_pct
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                day.isoformat(),
                bar.ticker,
                source_label,
                snapshot_id,
                bar.open_price,
                bar.close_price,
                open_close_return(bar.open_price, bar.close_price),
            )
            for bar in bars
        ],
    )


def open_close_capture_status(settings: Settings, review_dates: Iterable[date]) -> dict[str, object]:
    """Read-only: how many reviewed (review date, ticker) pairs on these dates have an
    open-to-close row, and which stored bars were refused by the price check (#121)."""
    reviewed = captured = 0
    disagreements: list[dict[str, object]] = []
    with connect(settings) as conn:
        for day in sorted(set(review_dates)):
            tickers = _reviewed_prices_conn(conn, day)
            if not tickers:
                continue
            reviewed += len(tickers)
            captured += conn.execute(
                "SELECT COUNT(*) FROM open_close_returns WHERE review_date = ?", (day.isoformat(),)
            ).fetchone()[0]
            disagreements.extend(
                _disagreement(
                    day,
                    bar["ticker"],
                    bar["check"],
                    (bar["stored_previous_close"], bar["stored_close"]),
                    bar["close_price"],
                    bar["previous_close"],
                )
                for bar in _uncaptured_open_close_bars_conn(conn, day)
                if not bar["check"].agrees
            )
    return {
        "reviewed": reviewed,
        "captured": captured,
        "not_captured": reviewed - captured,
        "disagreements": disagreements,
    }


def _upsert_prices_conn(conn: sqlite3.Connection, rows: Iterable[tuple]) -> None:
    conn.executemany(
        """
        INSERT INTO stocks (snapshot_id, ticker, date, open_price, close_price, volume)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (snapshot_id, ticker) DO UPDATE SET
            open_price = excluded.open_price,
            close_price = excluded.close_price,
            volume = excluded.volume
        """,
        rows,
    )


def _upsert_signals_conn(conn: sqlite3.Connection, rows: Iterable[SignalRow], snapshot_id: int) -> None:
    """Write a snapshot's signals in the caller's publication transaction (#107)."""
    conn.executemany(
        """
        INSERT INTO signals (snapshot_id, ticker, date, kap_score, momentum, volume_spike)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (snapshot_id, ticker) DO UPDATE SET
            kap_score = excluded.kap_score,
            momentum = excluded.momentum,
            volume_spike = excluded.volume_spike
        """,
        [(snapshot_id, row.ticker, row.date.isoformat(), 0.0, row.momentum, row.volume_spike) for row in rows],
    )


def replace_picks_for_date(
    settings: Settings,
    rows: Iterable[PickRow],
    target_date: date,
    snapshot_id: int | None = None,
    signal_window: SignalWindowCoverage | None = None,
    llm_shadow: LlmShadowPublication | None = None,
    target_trade_date: date | None = None,
    signals: Iterable[SignalRow] = (),
) -> None:
    _check_signal_window_date(signal_window, target_date)
    if llm_shadow is not None and target_trade_date is None:
        raise ValueError("an llm shadow publication needs the target trade date")
    snapshot_id = snapshot_id or get_latest_snapshot_id(settings, target_date) or create_snapshot_run(settings, target_date, LEGACY_SOURCE, "unknown")
    with connect(settings) as conn:
        _upsert_signals_conn(conn, signals, snapshot_id)
        _replace_picks_for_snapshot_conn(conn, rows, snapshot_id)
        _publish_signal_window_coverage_conn(conn, snapshot_id, signal_window)
        if llm_shadow is None:
            _delete_unreviewed_llm_pilot_baskets_conn(conn, snapshot_id)
        else:
            _publish_llm_shadow_conn(
                conn,
                llm_shadow,
                snapshot_id=snapshot_id,
                signal_date=target_date,
                target_trade_date=target_trade_date,
            )


def _check_signal_window_date(signal_window: SignalWindowCoverage | None, signal_date: date) -> None:
    if signal_window is not None and signal_window.signal_date != signal_date:
        raise ValueError(
            f"signal window for {signal_window.signal_date.isoformat()} cannot be "
            f"published with the {signal_date.isoformat()} basket"
        )


def _snapshot_has_review_conn(conn: sqlite3.Connection, snapshot_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM review_runs WHERE signal_snapshot_id = ? LIMIT 1",
            (snapshot_id,),
        ).fetchone()
        is not None
    )


def _publish_signal_window_coverage_conn(
    conn: sqlite3.Connection,
    snapshot_id: int,
    signal_window: SignalWindowCoverage | None,
) -> None:
    """Record a publication's signal-window coverage in the caller's transaction.

    A reviewed signal snapshot keeps the coverage it was published with (or
    none): a later republish neither writes nor clears it, so playback never
    shows recomputed coverage as publication-time evidence. An unreviewed
    republish replaces the row, or clears it when no coverage was assessed.
    """
    if _snapshot_has_review_conn(conn, snapshot_id):
        return
    if signal_window is None:
        conn.execute("DELETE FROM signal_window_coverage WHERE snapshot_id = ?", (snapshot_id,))
        return
    _replace_signal_window_coverage_conn(conn, snapshot_id, signal_window)


def _replace_signal_window_coverage_conn(
    conn: sqlite3.Connection,
    snapshot_id: int,
    signal_window: SignalWindowCoverage,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO signal_window_coverage (
            snapshot_id, signal_date, status, window_bars, window_start,
            missing_sessions_json, non_session_dates_json, affected_components_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            snapshot_id,
            signal_window.signal_date.isoformat(),
            signal_window.status,
            signal_window.window_bars,
            signal_window.window_start.isoformat(),
            json.dumps([day.isoformat() for day in signal_window.missing_sessions]),
            json.dumps([day.isoformat() for day in signal_window.non_session_dates]),
            json.dumps(list(signal_window.affected_components)),
        ),
    )


def get_signal_window_coverage(settings: Settings, snapshot_id: int) -> dict[str, object] | None:
    """The signal-window coverage stored with a basket publication, never recomputed."""
    with connect(settings) as conn:
        row = conn.execute(
            """
            SELECT snapshot_id, signal_date, status, window_bars, window_start,
                   missing_sessions_json, non_session_dates_json, affected_components_json
            FROM signal_window_coverage
            WHERE snapshot_id = ?
            """,
            (snapshot_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "snapshot_id": int(row["snapshot_id"]),
        "signal_date": str(row["signal_date"]),
        "status": str(row["status"]),
        "window_bars": int(row["window_bars"]),
        "window_start": str(row["window_start"]),
        "window_end": str(row["signal_date"]),
        "missing_sessions": list(json.loads(row["missing_sessions_json"])),
        "non_session_dates": list(json.loads(row["non_session_dates_json"])),
        "affected_components": list(json.loads(row["affected_components_json"])),
    }


def _replace_picks_for_snapshot_conn(
    conn: sqlite3.Connection,
    rows: Iterable[PickRow],
    snapshot_id: int,
) -> None:
    pick_rows = list(rows)
    conn.execute("DELETE FROM picks WHERE snapshot_id = ?", (snapshot_id,))
    conn.executemany(
        """
        INSERT INTO picks (
            snapshot_id, date, ticker, score, kap, momentum, volume, risk,
            horizon, selection_bucket, strategy_family
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                snapshot_id,
                row.date.isoformat(),
                row.ticker,
                row.score,
                0.0,
                row.momentum,
                row.volume,
                row.risk,
                row.horizon,
                row.selection_bucket,
                row.strategy_family,
            )
            for row in pick_rows
        ],
    )


def replace_picks_and_strategy_pilot_baskets(
    settings: Settings,
    rows: Iterable[PickRow],
    target_date: date,
    snapshot_id: int,
    signal_date: date,
    target_trade_date: date,
    basket_rows: Iterable[dict[str, object]],
    signal_window: SignalWindowCoverage | None = None,
    llm_shadow: LlmShadowPublication | None = None,
    signals: Iterable[SignalRow] = (),
) -> None:
    _check_signal_window_date(signal_window, signal_date)
    pick_rows = list(rows)
    pilot_rows = list(basket_rows)
    with connect(settings) as conn:
        _replace_strategy_pilot_baskets_conn(
            conn,
            snapshot_id=snapshot_id,
            signal_date=signal_date,
            target_trade_date=target_trade_date,
            basket_rows=pilot_rows,
        )
        _upsert_signals_conn(conn, signals, snapshot_id)
        _replace_picks_for_snapshot_conn(conn, pick_rows, snapshot_id)
        _publish_signal_window_coverage_conn(conn, snapshot_id, signal_window)
        if llm_shadow is None:
            _delete_unreviewed_llm_pilot_baskets_conn(conn, snapshot_id)
        else:
            _publish_llm_shadow_conn(
                conn,
                llm_shadow,
                snapshot_id=snapshot_id,
                signal_date=signal_date,
                target_trade_date=target_trade_date,
            )


def _delete_unreviewed_llm_pilot_baskets_conn(conn: sqlite3.Connection, snapshot_id: int) -> None:
    """Drop a snapshot's unreviewed LLM pilot baskets when it is republished without them.

    The quant control must equal the published operational basket, so a
    republish that carries no LLM publication (``picks``, a skip, or the
    ``publication_failed`` fallback) removes stale LLM baskets. Reviewed
    baskets are immutable and stay. Run rows and pilot state are untouched.
    """
    conn.execute(
        """
        DELETE FROM strategy_pilot_picks
        WHERE signal_snapshot_id = ?
          AND substr(pilot_name, 1, ?) = ?
          AND NOT EXISTS (
              SELECT 1
              FROM strategy_pilot_sessions AS sessions
              WHERE sessions.pilot_name = strategy_pilot_picks.pilot_name
                AND sessions.signal_snapshot_id = strategy_pilot_picks.signal_snapshot_id
          )
        """,
        (snapshot_id, len(LLM_PILOT_PREFIX), LLM_PILOT_PREFIX),
    )


def _publish_llm_shadow_conn(
    conn: sqlite3.Connection,
    publication: LlmShadowPublication,
    snapshot_id: int,
    signal_date: date,
    target_trade_date: date,
) -> None:
    """Record the LLM shadow pilot inside the caller's publication transaction.

    The run row is insert-once; the pilot state row is created once with this
    signal date as its start; the pilot baskets replace any unreviewed baskets
    for this snapshot. Nothing here writes to ``picks``.
    """
    if not publication.pilot_name.startswith(LLM_PILOT_PREFIX):
        raise ValueError(f"not an llm shadow pilot: {publication.pilot_name!r}")
    if publication.record is not None:
        if publication.record.signal_snapshot_id != snapshot_id:
            raise ValueError("llm strategy run belongs to a different snapshot")
        _insert_llm_strategy_run_conn(conn, publication.record)
    conn.execute(
        """
        INSERT OR IGNORE INTO strategy_pilot_state (
            pilot_name, status, started_signal_date, momentum_weight,
            volume_weight, decision_reason
        )
        VALUES (?, 'active', ?, ?, ?, ?)
        """,
        (
            publication.pilot_name,
            signal_date.isoformat(),
            publication.weights.momentum_weight,
            publication.weights.volume_weight,
            LLM_PILOT_DECISION_REASON,
        ),
    )
    _replace_strategy_pilot_baskets_conn(
        conn,
        snapshot_id=snapshot_id,
        signal_date=signal_date,
        target_trade_date=target_trade_date,
        basket_rows=publication.basket_rows,
        pilot_name=publication.pilot_name,
    )


def insert_weights(settings: Settings, row: Weights) -> None:
    with connect(settings) as conn:
        conn.execute(
            """
            INSERT INTO weights (date, kap_weight, momentum_weight, volume_weight)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (date) DO UPDATE SET
                kap_weight = excluded.kap_weight,
                momentum_weight = excluded.momentum_weight,
                volume_weight = excluded.volume_weight
            """,
            (row.date.isoformat(), 0.0, row.momentum_weight, row.volume_weight),
        )


def upsert_market_snapshots(settings: Settings, rows: Iterable[MarketSnapshot], snapshot_id: int) -> None:
    with connect(settings) as conn:
        _upsert_market_snapshots_conn(conn, rows, snapshot_id)


def _upsert_market_snapshots_conn(
    conn: sqlite3.Connection,
    rows: Iterable[MarketSnapshot],
    snapshot_id: int,
) -> None:
    conn.executemany(
            """
            INSERT INTO market_snapshots (
                snapshot_id, date, ticker, company_name, last_price, high_price, low_price, daily_change_pct, volume,
                weekly_perf_pct, monthly_perf_pct, ytd_perf_pct, yearly_perf_pct,
                technical_hourly, technical_daily, technical_weekly, technical_monthly,
                avg_volume_3m, market_cap, beta, revenue, pe_ratio
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (snapshot_id, ticker) DO UPDATE SET
                company_name = excluded.company_name,
                last_price = excluded.last_price,
                high_price = excluded.high_price,
                low_price = excluded.low_price,
                daily_change_pct = excluded.daily_change_pct,
                volume = excluded.volume,
                weekly_perf_pct = excluded.weekly_perf_pct,
                monthly_perf_pct = excluded.monthly_perf_pct,
                ytd_perf_pct = excluded.ytd_perf_pct,
                yearly_perf_pct = excluded.yearly_perf_pct,
                technical_hourly = excluded.technical_hourly,
                technical_daily = excluded.technical_daily,
                technical_weekly = excluded.technical_weekly,
                technical_monthly = excluded.technical_monthly,
                avg_volume_3m = excluded.avg_volume_3m,
                market_cap = excluded.market_cap,
                beta = excluded.beta,
                revenue = excluded.revenue,
                pe_ratio = excluded.pe_ratio
            """,
            [
                (
                    snapshot_id,
                    row.date.isoformat(),
                    row.ticker,
                    row.company_name,
                    row.last_price,
                    row.high_price,
                    row.low_price,
                    row.daily_change_pct,
                    row.volume,
                    row.weekly_perf_pct,
                    row.monthly_perf_pct,
                    row.ytd_perf_pct,
                    row.yearly_perf_pct,
                    row.technical_hourly,
                    row.technical_daily,
                    row.technical_weekly,
                    row.technical_monthly,
                    row.avg_volume_3m,
                    row.market_cap,
                    row.beta,
                    row.revenue,
                    row.pe_ratio,
                )
                for row in rows
            ],
    )


def get_latest_weights(settings: Settings) -> Weights | None:
    with connect(settings) as conn:
        row = conn.execute(
            """
            SELECT date, kap_weight, momentum_weight, volume_weight
            FROM weights
            ORDER BY date DESC
            LIMIT 1
            """
        ).fetchone()
    if row is None:
        return None
    return Weights(
        date=date.fromisoformat(row["date"]),
        momentum_weight=row["momentum_weight"],
        volume_weight=row["volume_weight"],
    )


def get_weights_as_of(settings: Settings, target_date: date) -> Weights | None:
    with connect(settings) as conn:
        row = conn.execute(
            """
            SELECT date, momentum_weight, volume_weight
            FROM weights
            WHERE date <= ?
            ORDER BY date DESC
            LIMIT 1
            """,
            (target_date.isoformat(),),
        ).fetchone()
    if row is None:
        return None
    return Weights(
        date=date.fromisoformat(row["date"]),
        momentum_weight=row["momentum_weight"],
        volume_weight=row["volume_weight"],
    )


def get_pick_results(settings: Settings, signal_date: date, target_date: date) -> list[sqlite3.Row]:
    signal_snapshot_id = get_latest_snapshot_id(settings, signal_date)
    target_snapshot_id = get_latest_snapshot_id(settings, target_date)
    if signal_snapshot_id is None or target_snapshot_id is None:
        return []
    with connect(settings) as conn:
        return list(
            conn.execute(
                """
                SELECT
                    p.date AS signal_date,
                    ? AS target_date,
                    p.ticker,
                    p.score,
                    p.selection_bucket,
                    s.open_price,
                    s.close_price
                FROM picks p
                JOIN stocks s
                  ON s.ticker = p.ticker
                 AND s.snapshot_id = ?
                WHERE p.snapshot_id = ?
                ORDER BY p.score DESC
                """,
                (target_date.isoformat(), target_snapshot_id, signal_snapshot_id),
            )
        )


def get_persisted_pick_count(settings: Settings, signal_date: date) -> int:
    signal_snapshot_id = get_latest_snapshot_id(settings, signal_date)
    if signal_snapshot_id is None:
        return 0
    with connect(settings) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS pick_count FROM picks WHERE snapshot_id = ?",
            (signal_snapshot_id,),
        ).fetchone()
    return int(row["pick_count"])


# Deep rows carry no dates of their own; the owning review has them.
_ALL_CANDIDATE_OUTCOMES_SQL = f"""
    SELECT review_run_id, {_CANDIDATE_OUTCOME_COLUMNS}
    FROM candidate_outcomes
    UNION ALL
    SELECT deep.review_run_id, owner.as_of_date, owner.review_date, deep.ticker, deep.candidate_rank,
        deep.score, deep.momentum, deep.volume, deep.technical, deep.fundamental, deep.quality,
        deep.setup_penalty, deep.selected_score_ranked, deep.selected_bucketed, deep.bucketed_bucket,
        deep.return_pct, deep.won
    FROM deep_candidate_outcomes deep
    JOIN review_runs owner ON owner.id = deep.review_run_id
"""


def get_candidate_outcomes(
    settings: Settings,
    limit_sessions: int = 20,
    before_review_date: date | None = None,
    include_deep: bool = False,
) -> list[sqlite3.Row]:
    """Stored outcomes of the latest sessions; ``include_deep`` adds ranks below the top 50 (#98).

    Only the reporting-only comparisons may pass ``include_deep``. It never changes which
    sessions are returned.
    """
    source = f"({_ALL_CANDIDATE_OUTCOMES_SQL})" if include_deep else "candidate_outcomes"
    where = ""
    params: list[object] = []
    if before_review_date is not None:
        where = "WHERE review_date < ?"
        params.append(before_review_date.isoformat())
    params.append(limit_sessions)
    # Read-only reporting columns: the review's exact signal snapshot and its signal-day move.
    # review_runs.id and market_snapshots (snapshot_id, ticker) are primary keys, so the
    # LEFT JOINs cannot duplicate candidate rows; missing links yield NULL.
    with connect(settings) as conn:
        return list(
            conn.execute(
                f"""
                SELECT co.*, rr.signal_snapshot_id, ms.daily_change_pct AS signal_daily_change_pct
                FROM {source} co
                LEFT JOIN review_runs rr
                    ON rr.id = co.review_run_id
                LEFT JOIN market_snapshots ms
                    ON ms.snapshot_id = rr.signal_snapshot_id
                    AND ms.ticker = co.ticker
                WHERE co.review_date IN (
                    SELECT DISTINCT review_date
                    FROM candidate_outcomes
                    {where}
                    ORDER BY review_date DESC
                    LIMIT ?
                )
                ORDER BY co.review_date DESC, co.candidate_rank ASC
                """,
                params,
            )
        )


def get_review_run(settings: Settings, as_of: date, review_date: date) -> sqlite3.Row | None:
    with connect(settings) as conn:
        return conn.execute(
            """
            SELECT id, momentum_weight, volume_weight
            FROM review_runs
            WHERE as_of_date = ? AND review_date = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (as_of.isoformat(), review_date.isoformat()),
        ).fetchone()


def get_conflicting_review_runs(
    settings: Settings,
    signal_date: date,
    review_date: date,
) -> list[sqlite3.Row]:
    """Return stored reviews that share one side of the (signal, review) key.

    A row with the same review date but another signal date, or the same
    signal date but another review date, would make a new persisted review
    contradict stored evidence. The exact key is the idempotent rerun and is
    not returned.
    """
    with connect(settings) as conn:
        return list(
            conn.execute(
                """
                SELECT id, as_of_date, review_date
                FROM review_runs
                WHERE (review_date = ? AND as_of_date != ?)
                   OR (as_of_date = ? AND review_date != ?)
                ORDER BY id
                """,
                (
                    review_date.isoformat(),
                    signal_date.isoformat(),
                    signal_date.isoformat(),
                    review_date.isoformat(),
                ),
            )
        )


def ensure_strategy_pilot(
    settings: Settings,
    signal_date: date,
    weights: Weights,
) -> sqlite3.Row:
    with connect(settings) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO strategy_pilot_state (
                pilot_name, status, started_signal_date, momentum_weight,
                volume_weight, decision_reason
            )
            VALUES (?, 'active', ?, ?, ?, 'pilot_active')
            """,
            (
                PILOT_NAME,
                signal_date.isoformat(),
                weights.momentum_weight,
                weights.volume_weight,
            ),
        )
        return conn.execute(
            "SELECT * FROM strategy_pilot_state WHERE pilot_name = ?",
            (PILOT_NAME,),
        ).fetchone()


def get_strategy_pilot_state(settings: Settings) -> sqlite3.Row | None:
    with connect(settings) as conn:
        return conn.execute(
            "SELECT * FROM strategy_pilot_state WHERE pilot_name = ?",
            (PILOT_NAME,),
        ).fetchone()


def replace_strategy_pilot_baskets(
    settings: Settings,
    snapshot_id: int,
    signal_date: date,
    target_trade_date: date,
    basket_rows: Iterable[dict[str, object]],
) -> None:
    rows = list(basket_rows)
    with connect(settings) as conn:
        _replace_strategy_pilot_baskets_conn(
            conn,
            snapshot_id=snapshot_id,
            signal_date=signal_date,
            target_trade_date=target_trade_date,
            basket_rows=rows,
        )


def _replace_strategy_pilot_baskets_conn(
    conn: sqlite3.Connection,
    snapshot_id: int,
    signal_date: date,
    target_trade_date: date,
    basket_rows: Iterable[dict[str, object]],
    pilot_name: str = PILOT_NAME,
) -> None:
    reviewed = conn.execute(
        """
        SELECT 1
        FROM strategy_pilot_sessions
        WHERE pilot_name = ? AND signal_snapshot_id = ?
        LIMIT 1
        """,
        (pilot_name, snapshot_id),
    ).fetchone()
    if reviewed is not None:
        raise ValueError(
            f"reviewed pilot basket is immutable for snapshot {snapshot_id}"
        )
    rows = list(basket_rows)
    conn.execute(
        """
        DELETE FROM strategy_pilot_picks
        WHERE pilot_name = ? AND signal_snapshot_id = ?
        """,
        (pilot_name, snapshot_id),
    )
    conn.executemany(
        """
        INSERT INTO strategy_pilot_picks (
            pilot_name, signal_snapshot_id, signal_date, target_trade_date,
            strategy, ticker, selection_rank, candidate_rank, score,
            selection_bucket, strategy_family
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                pilot_name,
                snapshot_id,
                signal_date.isoformat(),
                target_trade_date.isoformat(),
                row["strategy"],
                row["ticker"],
                row["selection_rank"],
                row["candidate_rank"],
                row["score"],
                row["selection_bucket"],
                row.get("strategy_family", STRATEGY_FAMILY_QUANT),
            )
            for row in rows
        ],
    )


def get_strategy_pilot_baskets(
    settings: Settings,
    snapshot_id: int,
    pilot_name: str = PILOT_NAME,
) -> list[sqlite3.Row]:
    with connect(settings) as conn:
        return list(
            conn.execute(
                """
                SELECT *
                FROM strategy_pilot_picks
                WHERE pilot_name = ? AND signal_snapshot_id = ?
                ORDER BY strategy, selection_rank
                """,
                (pilot_name, snapshot_id),
            )
        )


def get_strategy_pilot_state_named(settings: Settings, pilot_name: str) -> sqlite3.Row | None:
    with connect(settings) as conn:
        return conn.execute(
            "SELECT * FROM strategy_pilot_state WHERE pilot_name = ?",
            (pilot_name,),
        ).fetchone()


def get_strategy_pilot_sessions(
    settings: Settings,
    pilot_name: str,
    since_signal_date: date | None = None,
    signal_snapshot_id: int | None = None,
) -> list[sqlite3.Row]:
    where = "WHERE pilot_name = ?"
    params: list[object] = [pilot_name]
    if since_signal_date is not None:
        where += " AND signal_date >= ?"
        params.append(since_signal_date.isoformat())
    if signal_snapshot_id is not None:
        where += " AND signal_snapshot_id = ?"
        params.append(signal_snapshot_id)
    with connect(settings) as conn:
        return list(
            conn.execute(
                f"""
                SELECT *
                FROM strategy_pilot_sessions
                {where}
                ORDER BY signal_date, signal_snapshot_id, strategy
                """,
                params,
            )
        )


def get_recent_review_runs(
    settings: Settings,
    limit: int = 20,
    before_review_date: date | None = None,
) -> list[sqlite3.Row]:
    with connect(settings) as conn:
        where = "WHERE pick_count > 0"
        params: list[object] = []
        if before_review_date is not None:
            where += " AND review_date < ?"
            params.append(before_review_date.isoformat())
        params.append(limit)
        return list(
            conn.execute(
                f"""
                SELECT as_of_date, review_date, avg_return, win_rate, pick_count, wins
                FROM review_runs
                {where}
                ORDER BY review_date DESC
                LIMIT ?
                """,
                params,
            )
        )


def persist_review_bundle(
    settings: Settings,
    as_of: date,
    review_date: date,
    avg_return: float,
    win_rate: float,
    picks: Iterable[sqlite3.Row],
    weights: Weights,
    candidate_outcomes: Iterable[dict[str, object]],
    signal_snapshot_id: int | None,
    strategy_version: str = "score-v1",
    pilot_target_prices: dict[str, object] | None = None,
    missed_movers: Iterable[dict[str, object]] | None = None,
    universe_benchmark: UniverseBenchmark | None = None,
    review_snapshot_id: int | None = None,
    deep_candidate_outcomes: Iterable[dict[str, object]] = (),
) -> tuple[int, bool]:
    pick_rows = list(picks)
    outcome_rows = list(candidate_outcomes)
    deep_outcome_rows = list(deep_candidate_outcomes)
    missed_mover_rows = None if missed_movers is None else list(missed_movers)
    wins = sum(1 for row in pick_rows if _review_pick_won(row))
    with connect(settings) as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO review_runs (
                as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                momentum_weight, volume_weight, signal_snapshot_id, weight_date,
                strategy_version, missed_movers_captured
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                as_of.isoformat(),
                review_date.isoformat(),
                avg_return,
                win_rate,
                len(pick_rows),
                wins,
                weights.momentum_weight,
                weights.volume_weight,
                signal_snapshot_id,
                weights.date.isoformat(),
                strategy_version,
                1 if missed_mover_rows is not None else 0,
            ),
        )
        if cursor.rowcount == 0:
            existing = conn.execute(
                """
                SELECT id
                FROM review_runs
                WHERE as_of_date = ? AND review_date = ?
                """,
                (as_of.isoformat(), review_date.isoformat()),
            ).fetchone()
            return int(existing["id"]), False

        review_run_id = int(cursor.lastrowid)
        conn.execute(
            """
            INSERT INTO weights (date, kap_weight, momentum_weight, volume_weight)
            VALUES (?, 0.0, ?, ?)
            ON CONFLICT (date) DO UPDATE SET
                momentum_weight = excluded.momentum_weight,
                volume_weight = excluded.volume_weight
            """,
            (weights.date.isoformat(), weights.momentum_weight, weights.volume_weight),
        )
        _insert_review_pick_results_conn(conn, review_run_id, pick_rows)
        _insert_candidate_outcomes_conn(conn, review_run_id, as_of, review_date, outcome_rows)
        _insert_deep_candidate_outcomes_conn(conn, review_run_id, deep_outcome_rows)
        if missed_mover_rows is not None:
            _insert_review_missed_movers_conn(conn, review_run_id, missed_mover_rows)
        if universe_benchmark is not None:
            # Insert-once with the review row (issue #42); triggers block edits.
            conn.execute(
                """
                INSERT INTO review_universe_benchmarks (
                    review_run_id, review_date, review_snapshot_id,
                    universe_size, mean_return, median_return
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    review_run_id,
                    review_date.isoformat(),
                    review_snapshot_id,
                    universe_benchmark.universe_size,
                    universe_benchmark.mean_return,
                    universe_benchmark.median_return,
                ),
            )
        if signal_snapshot_id is not None and pilot_target_prices is not None:
            _insert_strategy_pilot_results_conn(
                conn,
                signal_snapshot_id=signal_snapshot_id,
                review_date=review_date,
                target_prices=pilot_target_prices,
            )
        # Secondary evidence only (#50): written after every primary figure. An
        # idempotent rerun returns early above; bars stored after the first run
        # are picked up by the late fill in persist_yahoo_prices instead.
        _capture_open_close_returns_conn(conn, review_date)
        return review_run_id, True


def _insert_review_pick_results_conn(
    conn: sqlite3.Connection,
    review_run_id: int,
    pick_rows: Iterable[sqlite3.Row],
) -> None:
    conn.executemany(
        """
        INSERT INTO review_pick_results (
            review_run_id, ticker, score, open_price, close_price, return_pct, won
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                review_run_id,
                row["ticker"],
                row["score"],
                row["open_price"],
                row["close_price"],
                (row["close_price"] - row["open_price"]) / row["open_price"] if row["open_price"] else 0.0,
                1 if _review_pick_won(row) else 0,
            )
            for row in pick_rows
        ],
    )


def _insert_candidate_outcomes_conn(
    conn: sqlite3.Connection,
    review_run_id: int,
    signal_date: date,
    review_date: date,
    outcome_rows: Iterable[dict[str, object]],
) -> None:
    conn.executemany(
        """
        INSERT INTO candidate_outcomes (
            review_run_id, signal_date, review_date, ticker, candidate_rank, score,
            momentum, volume, technical, fundamental, quality, setup_penalty,
            selected_score_ranked, selected_bucketed, bucketed_bucket, return_pct, won
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                review_run_id,
                signal_date.isoformat(),
                review_date.isoformat(),
                row["ticker"],
                row["candidate_rank"],
                row["score"],
                row["momentum"],
                row["volume"],
                row["technical"],
                row["fundamental"],
                row["quality"],
                row["setup_penalty"],
                row["selected_score_ranked"],
                row["selected_bucketed"],
                row["bucketed_bucket"],
                row["return_pct"],
                row["won"],
            )
            for row in outcome_rows
        ],
    )


def _insert_deep_candidate_outcomes_conn(
    conn: sqlite3.Connection,
    review_run_id: int,
    outcome_rows: Iterable[dict[str, object]],
) -> None:
    conn.executemany(
        """
        INSERT INTO deep_candidate_outcomes (
            review_run_id, ticker, candidate_rank, score, momentum, volume, technical,
            fundamental, quality, setup_penalty, selected_score_ranked, selected_bucketed,
            bucketed_bucket, return_pct, won
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                review_run_id,
                row["ticker"],
                row["candidate_rank"],
                row["score"],
                row["momentum"],
                row["volume"],
                row["technical"],
                row["fundamental"],
                row["quality"],
                row["setup_penalty"],
                row["selected_score_ranked"],
                row["selected_bucketed"],
                row["bucketed_bucket"],
                row["return_pct"],
                row["won"],
            )
            for row in outcome_rows
        ],
    )


def _insert_review_missed_movers_conn(
    conn: sqlite3.Connection,
    review_run_id: int,
    missed_movers: Iterable[dict[str, object]],
) -> None:
    values = []
    for mover_order, row in enumerate(missed_movers, start=1):
        attribution = row.get("attribution")
        attribution = attribution if isinstance(attribution, dict) else {}
        signals = attribution.get("signals")
        signals = signals if isinstance(signals, dict) else {}
        adjustments = attribution.get("adjustments")
        adjustments = adjustments if isinstance(adjustments, dict) else {}
        values.append(
            (
                review_run_id,
                mover_order,
                row["ticker"],
                row["classification"],
                row["reason"],
                row["close_change_return"],
                attribution.get("data_status", "not_in_current_ranked_candidates"),
                attribution.get("candidate_rank"),
                attribution.get("selection_note", "Evidence unavailable."),
                attribution.get("selection_bucket"),
                signals.get("momentum"),
                signals.get("volume"),
                signals.get("technical"),
                signals.get("fundamental"),
                signals.get("quality"),
                signals.get("setup_penalty"),
                signals.get("ma_trend"),
                signals.get("liquidity"),
                adjustments.get("total_boost"),
                adjustments.get("net_adjustment"),
            )
        )
    conn.executemany(
        """
        INSERT INTO review_missed_mover_results (
            review_run_id, mover_order, ticker, classification, reason,
            close_change_return, data_status, candidate_rank, selection_note,
            selection_bucket, momentum, volume, technical, fundamental, quality,
            setup_penalty, ma_trend, liquidity, total_boost, net_adjustment
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )


def _pilot_price_value(price: object, field: str) -> float:
    if isinstance(price, sqlite3.Row):
        return float(price[field])
    if isinstance(price, dict):
        return float(price[field])
    return float(getattr(price, field))


def persist_strategy_pilot_review(
    settings: Settings,
    signal_snapshot_id: int,
    review_date: date,
    target_prices: dict[str, object],
) -> bool:
    with connect(settings) as conn:
        created = _insert_strategy_pilot_results_conn(
            conn,
            signal_snapshot_id=signal_snapshot_id,
            review_date=review_date,
            target_prices=target_prices,
        )
        _capture_open_close_returns_conn(conn, review_date)
        return created


def _insert_strategy_pilot_results_conn(
    conn: sqlite3.Connection,
    signal_snapshot_id: int,
    review_date: date,
    target_prices: dict[str, object],
) -> bool:
    """Review every pilot basket stored for the signal snapshot, in the caller's transaction.

    Returns whether the bucketed-default pilot session was newly written; the
    LLM shadow pilots (one per model and prompt version) are reviewed after it
    with the same prices and the same immutability rule.
    """
    created = _insert_bucketed_pilot_results_conn(
        conn,
        signal_snapshot_id=signal_snapshot_id,
        review_date=review_date,
        target_prices=target_prices,
    )
    _insert_llm_shadow_pilot_results_conn(
        conn,
        signal_snapshot_id=signal_snapshot_id,
        review_date=review_date,
        target_prices=target_prices,
    )
    return created


def _insert_llm_shadow_pilot_results_conn(
    conn: sqlite3.Connection,
    signal_snapshot_id: int,
    review_date: date,
    target_prices: dict[str, object],
) -> list[str]:
    """Write LLM shadow pilot outcomes once per pilot and snapshot.

    Shadow pilots get per-strategy session rows only: no promotion or rollback
    evaluation and no state statistics, so their status stays ``active``.
    """
    pilot_names = [
        str(row["pilot_name"])
        for row in conn.execute(
            """
            SELECT DISTINCT pilot_name
            FROM strategy_pilot_picks
            WHERE signal_snapshot_id = ? AND substr(pilot_name, 1, ?) = ?
            ORDER BY pilot_name
            """,
            (signal_snapshot_id, len(LLM_PILOT_PREFIX), LLM_PILOT_PREFIX),
        )
    ]
    reviewed_pilots: list[str] = []
    for pilot_name in pilot_names:
        existing_session = conn.execute(
            """
            SELECT 1
            FROM strategy_pilot_sessions
            WHERE pilot_name = ? AND signal_snapshot_id = ?
            LIMIT 1
            """,
            (pilot_name, signal_snapshot_id),
        ).fetchone()
        if existing_session is not None:
            continue
        basket_rows = list(
            conn.execute(
                """
                SELECT *
                FROM strategy_pilot_picks
                WHERE pilot_name = ? AND signal_snapshot_id = ?
                ORDER BY strategy, selection_rank
                """,
                (pilot_name, signal_snapshot_id),
            )
        )
        for row in basket_rows:
            price = target_prices.get(str(row["ticker"]))
            open_price = _pilot_price_value(price, "open_price") if price is not None else None
            close_price = _pilot_price_value(price, "close_price") if price is not None else None
            return_pct = None
            won = None
            if open_price:
                return_pct = round((close_price - open_price) / open_price, 6)
                won = 1 if return_pct >= MIN_DAILY_WIN_RETURN else 0
            conn.execute(
                """
                UPDATE strategy_pilot_picks
                SET review_date = ?, open_price = ?, close_price = ?,
                    return_pct = ?, won = ?
                WHERE pilot_name = ? AND signal_snapshot_id = ?
                  AND strategy = ? AND ticker = ?
                """,
                (
                    review_date.isoformat(),
                    open_price,
                    close_price,
                    return_pct,
                    won,
                    pilot_name,
                    signal_snapshot_id,
                    row["strategy"],
                    row["ticker"],
                ),
            )
        reviewed_rows = list(
            conn.execute(
                """
                SELECT *
                FROM strategy_pilot_picks
                WHERE pilot_name = ? AND signal_snapshot_id = ?
                ORDER BY strategy, selection_rank
                """,
                (pilot_name, signal_snapshot_id),
            )
        )
        for strategy in sorted({str(row["strategy"]) for row in reviewed_rows}):
            strategy_rows = [row for row in reviewed_rows if row["strategy"] == strategy]
            returns = [
                float(row["return_pct"])
                for row in strategy_rows
                if row["return_pct"] is not None
            ]
            pick_count = len(strategy_rows)
            evaluated_count = len(returns)
            is_complete = 1 if pick_count > 0 and evaluated_count == pick_count else 0
            avg_return = round(sum(returns) / evaluated_count, 6) if returns else 0.0
            wins = sum(1 for value in returns if value >= MIN_DAILY_WIN_RETURN)
            conn.execute(
                """
                INSERT INTO strategy_pilot_sessions (
                    pilot_name, signal_snapshot_id, signal_date, review_date,
                    strategy, pick_count, evaluated_count, wins, avg_return,
                    is_complete, strategy_family
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pilot_name,
                    signal_snapshot_id,
                    strategy_rows[0]["signal_date"],
                    review_date.isoformat(),
                    strategy,
                    pick_count,
                    evaluated_count,
                    wins,
                    avg_return,
                    is_complete,
                    strategy_rows[0]["strategy_family"],
                ),
            )
        reviewed_pilots.append(pilot_name)
    return reviewed_pilots


def _insert_bucketed_pilot_results_conn(
    conn: sqlite3.Connection,
    signal_snapshot_id: int,
    review_date: date,
    target_prices: dict[str, object],
) -> bool:
    existing_session = conn.execute(
        """
        SELECT 1
        FROM strategy_pilot_sessions
        WHERE pilot_name = ? AND signal_snapshot_id = ?
        LIMIT 1
        """,
        (PILOT_NAME, signal_snapshot_id),
    ).fetchone()
    if existing_session is not None:
        return False
    basket_rows = list(
        conn.execute(
            """
            SELECT *
            FROM strategy_pilot_picks
            WHERE pilot_name = ? AND signal_snapshot_id = ?
            ORDER BY strategy, selection_rank
            """,
            (PILOT_NAME, signal_snapshot_id),
        )
    )
    if not basket_rows:
        return False

    for row in basket_rows:
        price = target_prices.get(str(row["ticker"]))
        open_price = _pilot_price_value(price, "open_price") if price is not None else None
        close_price = _pilot_price_value(price, "close_price") if price is not None else None
        return_pct = None
        won = None
        if open_price:
            return_pct = round((close_price - open_price) / open_price, 6)
            won = 1 if return_pct >= MIN_DAILY_WIN_RETURN else 0
        conn.execute(
            """
            UPDATE strategy_pilot_picks
            SET review_date = ?, open_price = ?, close_price = ?,
                return_pct = ?, won = ?
            WHERE pilot_name = ? AND signal_snapshot_id = ?
              AND strategy = ? AND ticker = ?
            """,
            (
                review_date.isoformat(),
                open_price,
                close_price,
                return_pct,
                won,
                PILOT_NAME,
                signal_snapshot_id,
                row["strategy"],
                row["ticker"],
            ),
        )

    reviewed_rows = list(
        conn.execute(
            """
            SELECT *
            FROM strategy_pilot_picks
            WHERE pilot_name = ? AND signal_snapshot_id = ?
            ORDER BY strategy, selection_rank
            """,
            (PILOT_NAME, signal_snapshot_id),
        )
    )
    for strategy in ("score_ranked", "bucketed"):
        strategy_rows = [row for row in reviewed_rows if row["strategy"] == strategy]
        if not strategy_rows:
            continue
        returns = [
            float(row["return_pct"])
            for row in strategy_rows
            if row["return_pct"] is not None
        ]
        pick_count = len(strategy_rows)
        evaluated_count = len(returns)
        is_complete = 1 if pick_count > 0 and evaluated_count == pick_count else 0
        avg_return = round(sum(returns) / evaluated_count, 6) if returns else 0.0
        wins = sum(1 for value in returns if value >= MIN_DAILY_WIN_RETURN)
        conn.execute(
            """
            INSERT INTO strategy_pilot_sessions (
                pilot_name, signal_snapshot_id, signal_date, review_date,
                strategy, pick_count, evaluated_count, wins, avg_return,
                is_complete, strategy_family
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                PILOT_NAME,
                signal_snapshot_id,
                strategy_rows[0]["signal_date"],
                review_date.isoformat(),
                strategy,
                pick_count,
                evaluated_count,
                wins,
                avg_return,
                is_complete,
                STRATEGY_FAMILY_QUANT,
            ),
        )

    state = conn.execute(
        """
        SELECT status, started_signal_date
        FROM strategy_pilot_state
        WHERE pilot_name = ?
        """,
        (PILOT_NAME,),
    ).fetchone()
    if state is None or state["status"] != "active":
        return True
    session_rows = list(
        conn.execute(
            """
            SELECT
                signal_snapshot_id, signal_date, strategy, avg_return,
                is_complete
            FROM strategy_pilot_sessions
            WHERE pilot_name = ? AND signal_date >= ?
            ORDER BY signal_date, signal_snapshot_id, strategy
            """,
            (PILOT_NAME, state["started_signal_date"]),
        )
    )
    evaluation = evaluate_pilot_sessions(session_rows)
    conn.execute(
        """
        UPDATE strategy_pilot_state
        SET status = ?, completed_sessions = ?, bucketed_session_wins = ?,
            score_compounded_return = ?, bucketed_compounded_return = ?,
            compounded_edge = ?, decision_reason = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE pilot_name = ?
        """,
        (
            evaluation.status,
            evaluation.completed_sessions,
            evaluation.bucketed_session_wins,
            evaluation.score_compounded_return,
            evaluation.bucketed_compounded_return,
            evaluation.compounded_edge,
            evaluation.decision_reason,
            PILOT_NAME,
        ),
    )
    return True


def insert_review_run(
    settings: Settings,
    as_of: date,
    review_date: date,
    avg_return: float,
    win_rate: float,
    picks: Iterable[sqlite3.Row],
    weights: Weights,
) -> int:
    pick_rows = list(picks)
    wins = sum(1 for row in pick_rows if _review_pick_won(row))
    with connect(settings) as conn:
        cursor = conn.execute(
            """
            INSERT INTO review_runs (
                as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                momentum_weight, volume_weight
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                as_of.isoformat(),
                review_date.isoformat(),
                avg_return,
                win_rate,
                len(pick_rows),
                wins,
                weights.momentum_weight,
                weights.volume_weight,
            ),
        )
        review_run_id = int(cursor.lastrowid)
        conn.executemany(
            """
            INSERT INTO review_pick_results (
                review_run_id, ticker, score, open_price, close_price, return_pct, won
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    review_run_id,
                    row["ticker"],
                    row["score"],
                    row["open_price"],
                    row["close_price"],
                    (row["close_price"] - row["open_price"]) / row["open_price"] if row["open_price"] else 0.0,
                    1 if _review_pick_won(row) else 0,
                )
                for row in pick_rows
            ],
        )
        return review_run_id


def _review_pick_won(row: sqlite3.Row) -> bool:
    if not row["open_price"]:
        return False
    return ((row["close_price"] - row["open_price"]) / row["open_price"]) >= MIN_DAILY_WIN_RETURN


def get_top_movers(settings: Settings, as_of: date, days: int, limit: int = 10) -> list[sqlite3.Row]:
    start_date = (as_of - timedelta(days=days - 1)).isoformat()
    end_date = as_of.isoformat()
    with connect(settings) as conn:
        snapshot_ids = _latest_snapshot_ids_between(conn, date.fromisoformat(start_date), date.fromisoformat(end_date))
        if not snapshot_ids:
            return []
        placeholders = ",".join("?" for _ in snapshot_ids)
        return list(
            conn.execute(
                f"""
                SELECT ticker, date, open_price, close_price, volume,
                       ((close_price - open_price) / open_price) AS day_return
                FROM stocks
                WHERE snapshot_id IN ({placeholders})
                ORDER BY day_return DESC
                LIMIT ?
                """,
                (*snapshot_ids, limit),
            )
        )


def review_benchmark_rows_conn(
    conn: sqlite3.Connection,
    end_review_date: date | None = None,
) -> list[sqlite3.Row]:
    """Every review with its stored universe benchmark (NULLs when not
    captured), oldest first. Read-only; never recomputes a benchmark."""
    where = ""
    params: list[object] = []
    if end_review_date is not None:
        where = "WHERE r.review_date <= ?"
        params.append(end_review_date.isoformat())
    return list(
        conn.execute(
            f"""
            SELECT r.id AS review_run_id, r.as_of_date, r.review_date, r.avg_return,
                   r.strategy_version, b.universe_size, b.mean_return AS universe_mean_return,
                   b.median_return AS universe_median_return, b.review_snapshot_id
            FROM review_runs r
            LEFT JOIN review_universe_benchmarks b ON b.review_run_id = r.id
            {where}
            ORDER BY r.review_date, r.id
            """,
            params,
        )
    )


def get_prices_for_date(settings: Settings, target_date: date) -> list[PriceBar]:
    snapshot_id = get_latest_snapshot_id(settings, target_date)
    if snapshot_id is None:
        return []
    with connect(settings) as conn:
        rows = list(
            conn.execute(
                """
                SELECT ticker, date, open_price, close_price, volume
                FROM stocks
                WHERE snapshot_id = ?
                ORDER BY ticker
                """,
                (snapshot_id,),
            )
        )
    return [
        PriceBar(
            ticker=row["ticker"],
            date=date.fromisoformat(row["date"]),
            open_price=row["open_price"],
            close_price=row["close_price"],
            volume=row["volume"],
        )
        for row in rows
    ]


def get_prices_between(settings: Settings, start_date: date, end_date: date) -> list[PriceBar]:
    with connect(settings) as conn:
        snapshot_ids = _latest_snapshot_ids_between(conn, start_date, end_date)
        if not snapshot_ids:
            return []
        placeholders = ",".join("?" for _ in snapshot_ids)
        rows = list(
            conn.execute(
                f"""
                SELECT ticker, date, open_price, close_price, volume
                FROM stocks
                WHERE snapshot_id IN ({placeholders})
                ORDER BY ticker, date
                """,
                snapshot_ids,
            )
        )
    return [
        PriceBar(
            ticker=row["ticker"],
            date=date.fromisoformat(row["date"]),
            open_price=row["open_price"],
            close_price=row["close_price"],
            volume=row["volume"],
        )
        for row in rows
    ]


def _operational_snapshot_dates_conn(conn: sqlite3.Connection, as_of: date, limit: int) -> list[str]:
    """Newest-first distinct operational snapshot dates on or before ``as_of``.

    Price-history windows and signal-window coverage both read this, so the
    coverage describes exactly the dates the signal components index. Only
    allow-listed operational sources count (``OPERATIONAL_SNAPSHOT_SOURCES``).
    """
    return [
        str(row["date"])
        for row in conn.execute(
            f"""
            SELECT DISTINCT snapshot_date AS date
            FROM snapshot_runs
            WHERE snapshot_date <= ?
              AND {OPERATIONAL_SNAPSHOT_SQL}
            ORDER BY snapshot_date DESC
            LIMIT ?
            """,
            (as_of.isoformat(), limit),
        )
    ]


class SessionCoverageInputs(TypedDict):
    snapshots: list[CoverageSnapshot]
    reviewed_snapshot_ids: set[int]
    legacy_reviewed_signal_dates: set[date]
    reviewed_signal_dates: set[date]


def load_session_coverage_inputs(settings: Settings, start: date | None, end: date) -> SessionCoverageInputs:
    """Read-only inputs for ``session_coverage``: plain SELECTs, no writes.

    Only allow-listed operational snapshots are returned; Yahoo and any other
    source label never appear. Review rows are reported by the snapshot they
    point at, and older rows without a snapshot id by their signal date.
    Only reviews recorded on or before ``end`` count, so a historical report
    never sees a review made after its as-of date.
    """
    where = f"snapshot_date <= ? AND {OPERATIONAL_SNAPSHOT_SQL}"
    params: list[object] = [end.isoformat()]
    if start is not None:
        where += " AND snapshot_date >= ?"
        params.append(start.isoformat())
    with connect(settings) as conn:
        snapshot_rows = conn.execute(
            f"""
            SELECT id,
                   snapshot_date,
                   EXISTS (SELECT 1 FROM picks WHERE picks.snapshot_id = snapshot_runs.id) AS has_picks
            FROM snapshot_runs
            WHERE {where}
            ORDER BY snapshot_date, id
            """,
            params,
        ).fetchall()
        review_rows = conn.execute(
            "SELECT signal_snapshot_id, as_of_date FROM review_runs WHERE review_date <= ?",
            (end.isoformat(),),
        ).fetchall()
    return {
        "snapshots": [
            CoverageSnapshot(
                snapshot_id=int(row["id"]),
                snapshot_date=date.fromisoformat(str(row["snapshot_date"])),
                has_picks=bool(row["has_picks"]),
            )
            for row in snapshot_rows
        ],
        "reviewed_snapshot_ids": {
            int(row["signal_snapshot_id"]) for row in review_rows if row["signal_snapshot_id"] is not None
        },
        "legacy_reviewed_signal_dates": {
            date.fromisoformat(str(row["as_of_date"])) for row in review_rows if row["signal_snapshot_id"] is None
        },
        "reviewed_signal_dates": {date.fromisoformat(str(row["as_of_date"])) for row in review_rows},
    }


def get_operational_snapshot_dates(settings: Settings, as_of: date, limit: int) -> list[date]:
    with connect(settings) as conn:
        dates = _operational_snapshot_dates_conn(conn, as_of, limit)
    return [date.fromisoformat(day) for day in dates]


def get_recent_price_history(settings: Settings, as_of: date, bars: int) -> list[PriceBar]:
    with connect(settings) as conn:
        dates = _operational_snapshot_dates_conn(conn, as_of, bars)
    if not dates:
        return []
    if dates[0] != as_of.isoformat():
        return []
    start_date = date.fromisoformat(dates[-1])
    return get_prices_between(settings, start_date, as_of)


def get_stored_company_names(
    settings: Settings, dates: Iterable[date], max_snapshot_id: int | None = None
) -> dict[tuple[str, date], str]:
    """Company name by (ticker, date) from each date's latest operational snapshot, optionally up to an id."""
    days = sorted({day.isoformat() for day in dates})
    if not days:
        return {}
    placeholders = ",".join("?" for _ in days)
    params: list[object] = list(days)
    id_filter = ""
    if max_snapshot_id is not None:
        id_filter = "AND id <= ?"
        params.append(max_snapshot_id)
    with connect(settings) as conn:
        rows = conn.execute(
            f"""
            SELECT ticker, date, company_name
            FROM market_snapshots
            WHERE snapshot_id IN (
                SELECT MAX(id)
                FROM snapshot_runs
                WHERE snapshot_date IN ({placeholders}) {id_filter}
                  AND {OPERATIONAL_SNAPSHOT_SQL}
                GROUP BY snapshot_date
            )
            """,
            params,
        ).fetchall()
    return {(str(row["ticker"]), date.fromisoformat(row["date"])): str(row["company_name"] or "") for row in rows}


def _market_snapshot(row: sqlite3.Row) -> MarketSnapshot:
    return MarketSnapshot(
        date=date.fromisoformat(row["date"]),
        ticker=row["ticker"],
        company_name=row["company_name"],
        last_price=row["last_price"],
        high_price=row["high_price"],
        low_price=row["low_price"],
        daily_change_pct=row["daily_change_pct"],
        volume=row["volume"],
        weekly_perf_pct=row["weekly_perf_pct"],
        monthly_perf_pct=row["monthly_perf_pct"],
        ytd_perf_pct=row["ytd_perf_pct"],
        yearly_perf_pct=row["yearly_perf_pct"],
        technical_hourly=row["technical_hourly"],
        technical_daily=row["technical_daily"],
        technical_weekly=row["technical_weekly"],
        technical_monthly=row["technical_monthly"],
        avg_volume_3m=row["avg_volume_3m"],
        market_cap=row["market_cap"],
        beta=row["beta"],
        revenue=row["revenue"],
        pe_ratio=row["pe_ratio"],
    )


def get_market_snapshots_for_date(settings: Settings, target_date: date) -> list[MarketSnapshot]:
    snapshot_id = get_latest_snapshot_id(settings, target_date)
    if snapshot_id is None:
        return []
    with connect(settings) as conn:
        rows = list(
            conn.execute(
                """
                SELECT *
                FROM market_snapshots
                WHERE snapshot_id = ?
                ORDER BY company_name
                """,
                (snapshot_id,),
            )
        )
    return [_market_snapshot(row) for row in rows]


def get_point_in_time_market_data(
    settings: Settings,
    snapshot_id: int,
    bars: int,
) -> tuple[list[PriceBar], list[MarketSnapshot], list[date]]:
    """Price history, market rows, and newest-first history dates as they stood when ``snapshot_id`` was the newest import.

    The signal date reads exactly ``snapshot_id``. Each earlier date reads its latest
    operational snapshot with a lower id, so later re-imports, repairs, and any later
    date never enter. Empty when the snapshot is unknown or not operational. Read-only.
    """
    with connect(settings) as conn:
        history_rows = conn.execute(
            f"""
            SELECT MAX(id) AS id, snapshot_date
            FROM snapshot_runs
            WHERE id <= ?
              AND snapshot_date <= (SELECT snapshot_date FROM snapshot_runs WHERE id = ?)
              AND {OPERATIONAL_SNAPSHOT_SQL}
            GROUP BY snapshot_date
            ORDER BY snapshot_date DESC
            LIMIT ?
            """,
            (snapshot_id, snapshot_id, bars),
        ).fetchall()
        history_ids = [int(row["id"]) for row in history_rows]
        if snapshot_id not in history_ids:
            return [], [], []
        placeholders = ",".join("?" for _ in history_ids)
        price_rows = conn.execute(
            f"""
            SELECT ticker, date, open_price, close_price, volume
            FROM stocks
            WHERE snapshot_id IN ({placeholders})
            ORDER BY ticker, date
            """,
            history_ids,
        ).fetchall()
        market_rows = conn.execute(
            "SELECT * FROM market_snapshots WHERE snapshot_id = ? ORDER BY company_name",
            (snapshot_id,),
        ).fetchall()
    return (
        [
            PriceBar(
                ticker=row["ticker"],
                date=date.fromisoformat(row["date"]),
                open_price=row["open_price"],
                close_price=row["close_price"],
                volume=row["volume"],
            )
            for row in price_rows
        ],
        [_market_snapshot(row) for row in market_rows],
        [date.fromisoformat(row["snapshot_date"]) for row in history_rows],
    )


def get_published_pick_counts(settings: Settings) -> dict[int, int]:
    """Operational basket size per signal snapshot, including picks that never got a price."""
    with connect(settings) as conn:
        return {
            int(row["snapshot_id"]): int(row["pick_count"])
            for row in conn.execute(
                "SELECT snapshot_id, COUNT(*) AS pick_count FROM picks WHERE snapshot_id IS NOT NULL GROUP BY snapshot_id"
            )
        }


def get_reviewed_basket_rows(settings: Settings, through_review_date: date) -> list[sqlite3.Row]:
    """Each review up to a date with its published picks and their stored results.

    One row per published pick; a review whose basket is no longer stored has one row
    with a NULL ticker. ``result_count`` and ``priced_at_review`` expose a basket
    republished after its review. Read-only.
    """
    with connect(settings) as conn:
        return list(
            conn.execute(
                f"""
                SELECT rr.id AS review_run_id, rr.as_of_date AS signal_date, rr.review_date,
                       rr.signal_snapshot_id, rr.pick_count,
                       p.ticker, p.selection_bucket, rp.return_pct,
                       (SELECT COUNT(*) FROM review_pick_results r WHERE r.review_run_id = rr.id) AS result_count,
                       rp.ticker IS NULL AND EXISTS (
                           SELECT 1
                           FROM stocks s
                           WHERE s.ticker = p.ticker
                             -- The operational snapshot the review priced picks from.
                             AND s.snapshot_id = (
                                 SELECT MAX(id)
                                 FROM snapshot_runs
                                 WHERE snapshot_date = rr.review_date
                                   AND datetime(imported_at) <= datetime(rr.created_at)
                                   AND {OPERATIONAL_SNAPSHOT_SQL}
                             )
                       ) AS priced_at_review
                FROM review_runs rr
                LEFT JOIN picks p
                    ON p.snapshot_id = rr.signal_snapshot_id
                LEFT JOIN review_pick_results rp
                    ON rp.review_run_id = rr.id
                    AND rp.ticker = p.ticker
                WHERE rr.review_date <= ?
                ORDER BY rr.review_date, rr.id, p.score DESC, p.ticker
                """,
                (through_review_date.isoformat(),),
            )
        )


LLM_STRATEGY_RUN_STATUSES = ("ok", "invalid", "error")
_PARSED_PICK_KEYS = ("ticker", "rank", "rationale")
_LLM_STRATEGY_RUN_COLUMNS = """
    id, signal_snapshot_id, signal_date, target_trade_date, pilot_name,
    model_id, prompt_version, prompt_hash, request_params_json,
    candidate_tickers_json, raw_response, parsed_picks_json, reasoning_text,
    status, error_message, prompt_tokens, completion_tokens, cost_usd,
    latency_ms, created_at
"""


def _validate_llm_strategy_run(record: LlmStrategyRunRecord) -> None:
    if record.status not in LLM_STRATEGY_RUN_STATUSES:
        raise ValueError(f"unknown llm strategy run status: {record.status!r}")
    for name in ("model_id", "prompt_version", "prompt_hash"):
        if not str(getattr(record, name) or "").strip():
            raise ValueError(f"llm strategy run requires a non-empty {name}")
    if not isinstance(record.request_params, dict):
        raise ValueError("llm strategy run request_params must be a dict")
    if not isinstance(record.candidate_tickers, list):
        raise ValueError("llm strategy run candidate_tickers must be a list")
    if record.parsed_picks is not None:
        if not isinstance(record.parsed_picks, list):
            raise ValueError("llm strategy run parsed_picks must be a list")
        for pick in record.parsed_picks:
            if not isinstance(pick, dict) or any(key not in pick for key in _PARSED_PICK_KEYS):
                raise ValueError("each parsed pick needs ticker, rank, and rationale")


def insert_llm_strategy_run(settings: Settings, record: LlmStrategyRunRecord) -> int:
    """Persist one LLM strategy call once; a repeat returns the existing id unchanged."""
    with connect(settings) as conn:
        return _insert_llm_strategy_run_conn(conn, record)


def _insert_llm_strategy_run_conn(conn: sqlite3.Connection, record: LlmStrategyRunRecord) -> int:
    """Insert-once inside the caller's transaction (rows are immutable evidence)."""
    _validate_llm_strategy_run(record)
    created_at = record.created_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    # json.dumps raises TypeError for non-serializable values before anything is written.
    request_params_json = json.dumps(record.request_params, sort_keys=True)
    candidate_tickers_json = json.dumps(record.candidate_tickers)
    parsed_picks_json = None if record.parsed_picks is None else json.dumps(record.parsed_picks)
    conn.execute(
        """
        INSERT INTO llm_strategy_runs (
            signal_snapshot_id, signal_date, target_trade_date, pilot_name,
            model_id, prompt_version, prompt_hash, request_params_json,
            candidate_tickers_json, raw_response, parsed_picks_json, reasoning_text,
            status, error_message, prompt_tokens, completion_tokens, cost_usd,
            latency_ms, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (signal_snapshot_id, model_id, prompt_version) DO NOTHING
        """,
        (
            record.signal_snapshot_id,
            record.signal_date.isoformat(),
            record.target_trade_date.isoformat(),
            record.pilot_name,
            record.model_id,
            record.prompt_version,
            record.prompt_hash,
            request_params_json,
            candidate_tickers_json,
            record.raw_response,
            parsed_picks_json,
            record.reasoning_text,
            record.status,
            record.error_message,
            record.prompt_tokens,
            record.completion_tokens,
            record.cost_usd,
            record.latency_ms,
            created_at,
        ),
    )
    row = conn.execute(
        """
        SELECT id FROM llm_strategy_runs
        WHERE signal_snapshot_id = ? AND model_id = ? AND prompt_version = ?
        """,
        (record.signal_snapshot_id, record.model_id, record.prompt_version),
    ).fetchone()
    return int(row["id"])


def _llm_strategy_run_dict(row: sqlite3.Row) -> dict[str, object]:
    parsed_picks_json = row["parsed_picks_json"]
    return {
        "id": int(row["id"]),
        "signal_snapshot_id": int(row["signal_snapshot_id"]),
        "signal_date": str(row["signal_date"]),
        "target_trade_date": str(row["target_trade_date"]),
        "pilot_name": row["pilot_name"],
        "model_id": str(row["model_id"]),
        "prompt_version": str(row["prompt_version"]),
        "prompt_hash": str(row["prompt_hash"]),
        "request_params": json.loads(row["request_params_json"]),
        "candidate_tickers": json.loads(row["candidate_tickers_json"]),
        "raw_response": row["raw_response"],
        "parsed_picks": None if parsed_picks_json is None else json.loads(parsed_picks_json),
        "reasoning_text": row["reasoning_text"],
        "status": str(row["status"]),
        "error_message": row["error_message"],
        "prompt_tokens": row["prompt_tokens"],
        "completion_tokens": row["completion_tokens"],
        "cost_usd": row["cost_usd"],
        "latency_ms": row["latency_ms"],
        "created_at": str(row["created_at"]),
    }


def get_llm_strategy_run(
    settings: Settings,
    signal_snapshot_id: int,
    model_id: str,
    prompt_version: str,
) -> dict[str, object] | None:
    with connect(settings) as conn:
        row = conn.execute(
            f"""
            SELECT {_LLM_STRATEGY_RUN_COLUMNS}
            FROM llm_strategy_runs
            WHERE signal_snapshot_id = ? AND model_id = ? AND prompt_version = ?
            """,
            (signal_snapshot_id, model_id, prompt_version),
        ).fetchone()
    return None if row is None else _llm_strategy_run_dict(row)


def find_llm_strategy_run_for_prompt(
    settings: Settings,
    signal_date: date,
    model_id: str,
    prompt_version: str,
    prompt_hash: str,
    statuses: tuple[str, ...] = ("ok", "invalid"),
) -> dict[str, object] | None:
    """Latest run on the signal date that answered the exact same prompt.

    Only model answers (``ok``/``invalid`` by default) qualify: an ``error``
    run never answered, so a later snapshot may call again.
    """
    placeholders = ", ".join("?" for _ in statuses)
    with connect(settings) as conn:
        row = conn.execute(
            f"""
            SELECT {_LLM_STRATEGY_RUN_COLUMNS}
            FROM llm_strategy_runs
            WHERE signal_date = ? AND model_id = ? AND prompt_version = ?
              AND prompt_hash = ? AND status IN ({placeholders})
            ORDER BY id DESC
            LIMIT 1
            """,
            (signal_date.isoformat(), model_id, prompt_version, prompt_hash, *statuses),
        ).fetchone()
    return None if row is None else _llm_strategy_run_dict(row)


def list_llm_strategy_runs_for_date(settings: Settings, signal_date: date) -> list[dict[str, object]]:
    with connect(settings) as conn:
        rows = list(
            conn.execute(
                f"""
                SELECT {_LLM_STRATEGY_RUN_COLUMNS}
                FROM llm_strategy_runs
                WHERE signal_date = ?
                ORDER BY id
                """,
                (signal_date.isoformat(),),
            )
        )
    return [_llm_strategy_run_dict(row) for row in rows]
