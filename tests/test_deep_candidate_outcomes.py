"""Outcomes of candidates ranked below the top 50 in new reviews (GitHub issue #98).

Real temporary SQLite databases under .test_tmp, seeded with daily_csv
snapshots of 70 tickers. No network.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import unittest
import uuid
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

from stock_expert import database
from stock_expert.comparison_variants import basket_entries, reviewed_sessions
from stock_expert.config import Settings
from stock_expert.constants import STORED_CANDIDATE_RANKS
from stock_expert.database import (
    SCHEMA_VERSION,
    connect,
    get_candidate_outcomes,
    get_latest_weights,
    get_prices_for_date,
    init_db,
    persist_daily_snapshot,
)
from stock_expert.factor_evidence import factor_evidence
from stock_expert.services import (
    ComparisonVariant,
    adaptive_pick_exposure,
    cap_comparison,
    generate_picks,
    rank_candidates,
    review_output,
    rolling_candidate_diagnostics,
    variant_comparison,
)
from stock_expert.web_api import load_review_by_id, load_strategy_evidence, load_strategy_playback
from tests.test_comparison_variants import NEXT_DATE, SEED_DAYS, SIGNAL_DATE, TRADE_DATE, market_row, outcome, pick

TICKERS = [f"D{index:02d}" for index in range(70)]
DEEP_RANK = 55
DEEP_TABLE = "deep_candidate_outcomes"
SCORE_COLUMNS = ("score", "momentum", "volume", "technical", "fundamental", "quality", "setup_penalty")
# The second basket swaps its last pick for one ranked below the top 50.
VARIANTS = (
    ComparisonVariant("top", "operational order", lambda settings, inputs, ranked, count: ranked[:count]),
    ComparisonVariant(
        "deep",
        "operational order with one deep pick",
        lambda settings, inputs, ranked, count: [*ranked[: count - 1], ranked[DEEP_RANK - 1]],
        paired_with="top",
    ),
)


class DeepOutcomeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = self._settings()

    def _settings(self) -> Settings:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"deep_{uuid.uuid4().hex}"
        settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(settings)
        return settings

    def _seed_day(self, settings: Settings, day: date, position: int, advancers: int = 70, flip: bool = False) -> None:
        prices, market = [], []
        for index, ticker in enumerate(TICKERS):
            strength = 69 - index if flip else index
            close = 10.0 + position * (0.02 + 0.002 * strength)
            opened = close - 0.05 if index < advancers else close + 0.05
            prices.append((ticker, day, opened, close, 1_000_000.0))
            market.append(replace(market_row("T5", day, daily_change_pct=1.0 + 0.01 * strength), ticker=ticker))
        persist_daily_snapshot(settings, day, "daily_csv", "data", market, prices)

    def _seed_signal_days(self, settings: Settings, advancers: int = 70) -> None:
        for position, day in enumerate(SEED_DAYS):
            self._seed_day(settings, day, position, advancers if day == SIGNAL_DATE else 70)

    def _seed_review_day(self, settings: Settings, ranked: list[str], without: tuple[str, ...] = ()) -> None:
        """Returns that favour rolling top 3, with winners only below rank 50."""
        prices, market = [], []
        for rank, ticker in enumerate(ranked, start=1):
            if ticker in without:
                continue
            change = 0.01 if rank <= 3 else -0.09 if rank <= 5 else -0.02 if rank <= 50 else 0.05 + 0.001 * (rank - 50)
            prices.append((ticker, TRADE_DATE, 10.0, 10.0 * (1 + change), 1_000_000.0))
            market.append(replace(market_row("T5", TRADE_DATE), ticker=ticker))
        persist_daily_snapshot(settings, TRADE_DATE, "daily_csv", "data", market, prices)

    def _map_new_company(self, settings: Settings, ticker: str) -> None:
        """After the signal date ``ticker`` belongs to a different company (a map correction)."""
        (settings.data_dir / "ticker_map.csv").write_text(
            "company_key,ticker,company_name,matched_name,match_type\n"
            f"OLDCOMPANY,OTHER,Old Company,Old Company,test\nNEWCOMPANY,{ticker},New Company,New Company,test\n",
            encoding="utf-8",
        )
        with connect(settings) as conn:
            conn.execute(
                "UPDATE market_snapshots SET company_name = CASE WHEN date < ? THEN 'Old Company' ELSE 'New Company' END "
                "WHERE ticker = ?",
                (TRADE_DATE.isoformat(), ticker),
            )

    def _review(
        self, settings: Settings, without_ranks: tuple[int, ...] = (), advancers: int = 70, dry_run: bool = False
    ) -> list[str]:
        """Publish and review the signal session; returns the tickers in signal rank order."""
        self._seed_signal_days(settings, advancers)
        generate_picks(settings, SIGNAL_DATE)
        ranked = [row.ticker for row in rank_candidates(settings, SIGNAL_DATE)]
        self.assertEqual(len(ranked), len(TICKERS))
        self._seed_review_day(settings, ranked, tuple(ranked[rank - 1] for rank in without_ranks))
        if not dry_run:
            review_output(settings, TRADE_DATE)
        return ranked

    def _rows(self, settings: Settings, sql: str) -> list[dict[str, object]]:
        with connect(settings) as conn:
            return [dict(row) for row in conn.execute(sql)]

    def _deep_rows(self, settings: Settings) -> list[dict[str, object]]:
        return self._rows(settings, f"SELECT * FROM {DEEP_TABLE} ORDER BY review_run_id, candidate_rank")

    def _remove_deep_rows(self, settings: Settings, where: str = "1") -> None:
        """Make reviews look like the ones stored before #98."""
        with connect(settings) as conn:
            conn.execute(f"DROP TRIGGER {DEEP_TABLE}_no_delete")
            conn.execute(f"DELETE FROM {DEEP_TABLE} WHERE {where}")

    def _dump(self, settings: Settings) -> dict[str, list[tuple]]:
        with connect(settings) as conn:
            tables = [
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
            ]
            result = {}
            for table in tables:
                columns = [
                    row[1] for row in conn.execute(f"PRAGMA table_info({table})") if not str(row[1]).endswith("_at")
                ]
                rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table}")
                result[table] = sorted((tuple(row) for row in rows), key=repr)
            return result


class DeepCandidateOutcomeTests(DeepOutcomeTestCase):
    def _variants(self, settings: Settings, review_date: date = TRADE_DATE) -> dict[str, object]:
        with patch("stock_expert.services.COMPARISON_VARIANTS", VARIANTS):
            return variant_comparison(settings, review_date, pick_count=5)

    def test_review_stores_every_priced_candidate_split_at_rank_50(self) -> None:
        ranked = self._review(self.settings, without_ranks=(40, 60))
        signal_rows = {row.ticker: row for row in rank_candidates(self.settings, SIGNAL_DATE)}
        prices = {bar.ticker: bar for bar in get_prices_for_date(self.settings, TRADE_DATE)}
        top = self._rows(self.settings, "SELECT * FROM candidate_outcomes ORDER BY candidate_rank")
        deep = self._deep_rows(self.settings)

        self.assertEqual([row["candidate_rank"] for row in top], [rank for rank in range(1, 51) if rank != 40])
        self.assertEqual([row["candidate_rank"] for row in deep], [rank for rank in range(51, 71) if rank != 60])
        self.assertEqual({row["review_run_id"] for row in deep}, {1})
        for row in [*top, *deep]:
            ticker = str(row["ticker"])
            with self.subTest(ticker=ticker):
                self.assertEqual(ticker, ranked[int(row["candidate_rank"]) - 1])
                bar = prices[ticker]
                self.assertEqual(row["return_pct"], round((bar.close_price - bar.open_price) / bar.open_price, 4))
                self.assertEqual(row["won"], int(row["return_pct"] >= 0.04))
                for column in SCORE_COLUMNS:
                    self.assertEqual(row[column], getattr(signal_rows[ticker], column))

    def test_a_ticker_that_changed_company_gets_no_outcome(self) -> None:
        ranked = self._review(self.settings, dry_run=True)
        changed = ranked[59]
        self._map_new_company(self.settings, changed)
        payload = json.loads(review_output(self.settings, TRADE_DATE))

        with connect(self.settings) as conn:
            stored = {row[0] for row in conn.execute("SELECT ticker FROM candidate_outcomes")}
            stored |= {row[0] for row in conn.execute("SELECT ticker FROM deep_candidate_outcomes")}
        self.assertEqual(stored, set(ranked) - {changed})
        movers = [row for row in payload["missed_top_movers"] if row["ticker"] == changed]
        self.assertTrue(movers)
        self.assertEqual({row["attribution"]["candidate_rank"] for row in movers}, {None})

    def test_a_pick_that_changed_company_has_no_primary_or_pilot_return(self) -> None:
        self._review(self.settings, dry_run=True)
        with connect(self.settings) as conn:
            picks = [row[0] for row in conn.execute("SELECT ticker FROM picks ORDER BY score DESC")]
        changed = picks[0]
        self._map_new_company(self.settings, changed)
        performance = json.loads(review_output(self.settings, TRADE_DATE))["performance"]

        self.assertEqual(performance["evaluation_status"], "missing_price_outcomes")
        self.assertEqual((performance["pick_count"], performance["missing_price_count"]), (len(picks) - 1, 1))
        with connect(self.settings) as conn:
            stored = {row[0] for row in conn.execute("SELECT ticker FROM review_pick_results")}
            pilot = conn.execute(
                "SELECT ticker, return_pct FROM strategy_pilot_picks WHERE review_date IS NOT NULL"
            ).fetchall()
            universe = conn.execute("SELECT universe_size FROM review_universe_benchmarks").fetchone()[0]
        self.assertEqual(stored, set(picks) - {changed})
        self.assertIn(changed, {row[0] for row in pilot})
        self.assertEqual({row[0] for row in pilot if row[1] is None}, {changed})
        self.assertEqual(universe, len(TICKERS))

    def test_include_deep_adds_rows_with_the_same_columns_and_sessions(self) -> None:
        self._review(self.settings)
        top = [dict(row) for row in get_candidate_outcomes(self.settings)]
        combined = [dict(row) for row in get_candidate_outcomes(self.settings, include_deep=True)]
        self.assertEqual(len(top), STORED_CANDIDATE_RANKS)
        self.assertEqual(combined[:STORED_CANDIDATE_RANKS], top)
        self.assertEqual([row["candidate_rank"] for row in combined], list(range(1, 71)))
        self.assertEqual({tuple(row) for row in combined}, {tuple(top[0])})
        self.assertEqual(
            {(row["signal_date"], row["review_date"], row["signal_snapshot_id"]) for row in combined},
            {(top[0]["signal_date"], top[0]["review_date"], top[0]["signal_snapshot_id"])},
        )
        self.assertTrue(all(row["signal_daily_change_pct"] is not None for row in combined))
        self.assertEqual(get_candidate_outcomes(self.settings, before_review_date=TRADE_DATE, include_deep=True), [])

    def test_existing_readers_ignore_deep_rows(self) -> None:
        self._review(self.settings)

        def readers() -> dict[str, object]:
            outcomes = [dict(row) for row in get_candidate_outcomes(self.settings)]
            dry_run = json.loads(review_output(self.settings, TRADE_DATE, dry_run=True))
            return {
                "outcomes": outcomes,
                "diagnostics": rolling_candidate_diagnostics(outcomes),
                "review_diagnostics": dry_run["rolling_candidate_diagnostics"],
                "adjustments": dry_run["adjustments"],
                "exposure": adaptive_pick_exposure(
                    self.settings, get_prices_for_date(self.settings, TRADE_DATE), before_review_date=NEXT_DATE
                ),
                "factors": factor_evidence(outcomes),
                "evidence": load_strategy_evidence(self.settings, window=None),
                "playback": load_strategy_playback(self.settings, 1),
                "review": load_review_by_id(self.settings, 1),
                "weights": get_latest_weights(self.settings),
                "picks": generate_picks(self.settings, TRADE_DATE, dry_run=True),
            }

        self.assertEqual(len(self._deep_rows(self.settings)), 20)
        with_deep = readers()
        # The rolling evidence is really consulted.
        self.assertIn("top_3_evidence_gate", with_deep["exposure"])
        self._remove_deep_rows(self.settings)
        self.assertEqual(self._deep_rows(self.settings), [])
        self.assertEqual(readers(), with_deep)

    def test_only_the_comparisons_ask_for_deep_rows(self) -> None:
        # Exposure uses ranks up to 50 of whatever it is given, so results alone cannot show a leak.
        with patch("stock_expert.services.get_candidate_outcomes", wraps=get_candidate_outcomes) as read:
            self._review(self.settings, advancers=15)
            generate_picks(self.settings, TRADE_DATE)
            operational = [call.kwargs.get("include_deep", False) for call in read.call_args_list]
            read.reset_mock()
            cap_comparison(self.settings, TRADE_DATE)
            compared = [call.kwargs.get("include_deep", False) for call in read.call_args_list]
        self.assertTrue(operational)
        self.assertNotIn(True, operational)
        self.assertEqual(compared.count(True), 1)

    def test_every_other_table_is_identical_without_deep_rows(self) -> None:
        other = self._settings()
        self._review(self.settings)
        with patch("stock_expert.database._insert_deep_candidate_outcomes_conn"):
            self._review(other)
        dumps = []
        for settings in (self.settings, other):
            generate_picks(settings, TRADE_DATE)
            dumps.append(self._dump(settings))
        self.assertEqual([len(dump.pop(DEEP_TABLE)) for dump in dumps], [20, 0])
        self.assertEqual(dumps[0], dumps[1])

    def test_a_failed_deep_insert_stores_no_review_at_all(self) -> None:
        self._review(self.settings, dry_run=True)
        before = self._dump(self.settings)
        with patch("stock_expert.database._insert_deep_candidate_outcomes_conn", side_effect=RuntimeError("deep failure")):
            with self.assertRaisesRegex(RuntimeError, "deep failure"):
                review_output(self.settings, TRADE_DATE)
        after = self._dump(self.settings)
        for table in ("review_runs", "candidate_outcomes", DEEP_TABLE):
            self.assertEqual(after[table], [])
        self.assertEqual(after, before)

    def test_rerun_and_reimport_keep_the_stored_rows(self) -> None:
        ranked = self._review(self.settings)
        stored = self._deep_rows(self.settings)
        review_output(self.settings, TRADE_DATE)
        self.assertEqual(self._deep_rows(self.settings), stored)
        self._seed_review_day(self.settings, list(reversed(ranked)))
        review_output(self.settings, TRADE_DATE)
        self.assertEqual(self._deep_rows(self.settings), stored)

    def test_rerun_never_backfills_an_old_review(self) -> None:
        self._review(self.settings)
        self._remove_deep_rows(self.settings)
        review_output(self.settings, TRADE_DATE)
        self.assertEqual(self._deep_rows(self.settings), [])

    def test_rows_are_immutable_and_never_hold_a_top_rank(self) -> None:
        self._review(self.settings)
        for statement in (f"UPDATE {DEEP_TABLE} SET return_pct = 0", f"DELETE FROM {DEEP_TABLE}"):
            with self.subTest(statement=statement), connect(self.settings) as conn:
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable evidence"):
                    conn.execute(statement)
        with connect(self.settings) as conn, self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK"):
            conn.execute(
                f"INSERT INTO {DEEP_TABLE} SELECT review_run_id, 'NEW', 50, score, momentum, volume, technical, fundamental, "
                f"quality, setup_penalty, 0, 0, NULL, return_pct, won FROM {DEEP_TABLE} LIMIT 1"
            )

    def test_dry_run_review_writes_nothing(self) -> None:
        self._review(self.settings, dry_run=True)
        before = self._dump(self.settings)
        review_output(self.settings, TRADE_DATE, dry_run=True)
        self.assertEqual(self._dump(self.settings), before)

    def test_deep_pick_is_scored_only_when_its_review_stored_it(self) -> None:
        ranked = self._review(self.settings)
        deep_ticker = ranked[DEEP_RANK - 1]

        payload = self._variants(self.settings)
        variant = payload["variants"][1]
        self.assertEqual((payload["window"]["sessions"], payload["window"]["deep_outcome_sessions"]), (1, 1))
        self.assertEqual(payload["window"]["replay_matched_sessions"], 1)
        entry = variant["basket"][-1]
        self.assertEqual((entry["ticker"], entry["operational_rank"], entry["return"]), (deep_ticker, DEEP_RANK, 0.055))
        self.assertEqual(variant["missing_outcome_picks"], [])
        self.assertEqual((variant["paired"]["all_sizes"]["sessions"], variant["paired"]["left_out_sessions"]), (1, []))

        self._remove_deep_rows(self.settings)
        payload = self._variants(self.settings)
        variant = payload["variants"][1]
        self.assertEqual((payload["window"]["sessions"], payload["window"]["deep_outcome_sessions"]), (1, 0))
        self.assertEqual(
            [(row["ticker"], row["reason"]) for row in variant["missing_outcome_picks"]],
            [(deep_ticker, "outside_stored_candidates")],
        )
        self.assertEqual(variant["paired"]["all_sizes"]["sessions"], 0)
        self.assertEqual(variant["paired"]["left_out_sessions"], [{"signal_date": "2026-11-18", "missing_outcomes": [deep_ticker]}])

    def test_a_gap_in_a_deep_review_is_a_missing_price(self) -> None:
        rows = [outcome(1, "AAA", 1, 0.05), outcome(1, "BBB", 51, 0.05)]
        session = reviewed_sessions(rows)[0]
        self.assertTrue(session.has_deep_outcomes)
        self.assertFalse(reviewed_sessions(rows[:1])[0].has_deep_outcomes)
        entries = basket_entries([pick("LAST")], {"LAST": 52}, session)
        self.assertEqual(entries[0]["missing_outcome"], "no_stored_outcome")

    def test_cap_comparison_reports_deep_coverage(self) -> None:
        self._review(self.settings, advancers=7)
        history = cap_comparison(self.settings, TRADE_DATE)["history"]
        self.assertEqual((history["undersized_sessions"], history["scored_sessions"], history["deep_outcome_sessions"]), (1, 1, 1))
        self._remove_deep_rows(self.settings)
        history = cap_comparison(self.settings, TRADE_DATE)["history"]
        self.assertEqual((history["undersized_sessions"], history["deep_outcome_sessions"]), (1, 0))

    def test_later_data_never_changes_an_earlier_comparison_and_windows_can_mix(self) -> None:
        self._review(self.settings)
        before = (self._variants(self.settings), cap_comparison(self.settings, TRADE_DATE))
        self._seed_day(self.settings, SEED_DAYS[2], 30, flip=True)
        self._seed_day(self.settings, SIGNAL_DATE, 1, flip=True)
        generate_picks(self.settings, TRADE_DATE)
        self._seed_day(self.settings, NEXT_DATE, 20, flip=True)
        review_output(self.settings, NEXT_DATE)
        self.assertEqual({row["review_run_id"] for row in self._deep_rows(self.settings)}, {1, 2})
        self.assertEqual((self._variants(self.settings), cap_comparison(self.settings, TRADE_DATE)), before)

        # One review from before #98 and one after it in the same window.
        self._remove_deep_rows(self.settings, "review_run_id = 1")
        payload = self._variants(self.settings, NEXT_DATE)
        self.assertEqual((payload["window"]["sessions"], payload["window"]["deep_outcome_sessions"]), (2, 1))
        variant = payload["variants"][1]
        self.assertEqual(
            [(row["signal_date"], row["reason"]) for row in variant["missing_outcome_picks"]],
            [("2026-11-18", "outside_stored_candidates")],
        )
        self.assertEqual(variant["paired"]["all_sizes"]["sessions"], 1)


class DeepCandidateOutcomeMigrationTests(DeepOutcomeTestCase):
    """Version-3 databases gain the table and keep their stored outcomes."""

    def setUp(self) -> None:
        super().setUp()
        self._review(self.settings)
        with connect(self.settings) as conn:
            conn.execute(f"DROP TRIGGER {DEEP_TABLE}_immutable")
            conn.execute(f"DROP TRIGGER {DEEP_TABLE}_no_delete")
            conn.execute(f"DROP TABLE {DEEP_TABLE}")
            conn.execute("PRAGMA user_version = 3")
        self.before = self._dump(self.settings)

    def _schema(self) -> list[tuple[str, str]]:
        with connect(self.settings) as conn:
            rows = conn.execute("SELECT type, name FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL", (DEEP_TABLE,))
            return sorted((row["type"], row["name"]) for row in rows)

    def _version(self) -> int:
        with connect(self.settings) as conn:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def test_version_three_database_gains_an_empty_table(self) -> None:
        self.assertEqual(self._schema(), [])
        for _ in range(2):  # idempotent
            init_db(self.settings)
            self.assertEqual(self._version(), SCHEMA_VERSION)
            self.assertEqual(
                self._schema(),
                [("table", DEEP_TABLE), ("trigger", f"{DEEP_TABLE}_immutable"), ("trigger", f"{DEEP_TABLE}_no_delete")],
            )
            after = self._dump(self.settings)
            self.assertEqual(after.pop(DEEP_TABLE), [])
            self.assertEqual(after, self.before)
        self.assertEqual(len(self.before["candidate_outcomes"]), STORED_CANDIDATE_RANKS)

    def test_a_failed_migration_rolls_back(self) -> None:
        create = database._create_deep_candidate_outcomes

        def create_then_fail(conn: sqlite3.Connection) -> None:
            create(conn)
            raise RuntimeError("boom")

        with patch("stock_expert.database._create_deep_candidate_outcomes", side_effect=create_then_fail):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                init_db(self.settings)
        self.assertEqual((self._version(), self._schema()), (3, []))
        self.assertEqual(self._dump(self.settings), self.before)


if __name__ == "__main__":
    unittest.main()
