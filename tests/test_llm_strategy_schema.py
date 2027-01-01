from __future__ import annotations

import shutil
import sqlite3
import unittest
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path

from stock_expert.config import Settings
from stock_expert.constants import STRATEGY_FAMILIES, STRATEGY_FAMILY_LLM, STRATEGY_FAMILY_QUANT
from stock_expert.database import (
    create_snapshot_run,
    ensure_strategy_pilot,
    get_llm_strategy_run,
    init_db,
    insert_llm_strategy_run,
    list_llm_strategy_runs_for_date,
    persist_strategy_pilot_review,
    replace_picks_and_strategy_pilot_baskets,
    replace_picks_for_date,
)
from stock_expert.models import LlmStrategyRunRecord, PickRow, PriceBar, Weights


FAMILY_TABLES = ("picks", "strategy_pilot_picks", "strategy_pilot_sessions")


class LlmStrategySchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"llm_schema_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.settings.db_path)

    def _columns(self, table: str) -> set[str]:
        with closing(self._connect()) as conn:
            return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    def _record(self, snapshot_id: int, **overrides: object) -> LlmStrategyRunRecord:
        record = LlmStrategyRunRecord(
            signal_snapshot_id=snapshot_id,
            signal_date=date(2026, 4, 20),
            target_trade_date=date(2026, 4, 21),
            model_id="test-model",
            prompt_version="v1",
            prompt_hash="abc123",
            request_params={"temperature": 0, "max_tokens": 1000},
            candidate_tickers=["AAA", "BBB"],
            status="ok",
            pilot_name="llm_shadow",
            raw_response='{"picks": []}',
            parsed_picks=[{"ticker": "AAA", "rank": 1, "rationale": "volume spike"}],
            reasoning_text="reasoning",
            prompt_tokens=100,
            completion_tokens=20,
            cost_usd=0.001,
            latency_ms=1500,
            created_at="2026-04-20T18:00:00+00:00",
        )
        return replace(record, **overrides)

    def test_constants_list_both_families(self) -> None:
        self.assertEqual(STRATEGY_FAMILIES, (STRATEGY_FAMILY_QUANT, STRATEGY_FAMILY_LLM))
        self.assertEqual(STRATEGY_FAMILY_QUANT, "quant")
        self.assertEqual(STRATEGY_FAMILY_LLM, "llm")

    def test_fresh_db_has_family_columns_llm_table_and_trigger(self) -> None:
        init_db(self.settings)

        for table in FAMILY_TABLES:
            self.assertIn("strategy_family", self._columns(table), table)
        columns = self._columns("llm_strategy_runs")
        self.assertTrue(
            {
                "signal_snapshot_id", "signal_date", "target_trade_date", "pilot_name",
                "model_id", "prompt_version", "prompt_hash", "request_params_json",
                "candidate_tickers_json", "raw_response", "parsed_picks_json",
                "reasoning_text", "status", "error_message", "prompt_tokens",
                "completion_tokens", "cost_usd", "latency_ms", "created_at",
            }.issubset(columns)
        )
        self.assertFalse(any("key" in column.lower() for column in columns))
        with closing(self._connect()) as conn:
            names = {
                (row[0], row[1])
                for row in conn.execute("SELECT type, name FROM sqlite_master")
            }
        self.assertIn(("trigger", "llm_strategy_runs_immutable"), names)
        self.assertIn(("trigger", "llm_strategy_runs_no_delete"), names)
        self.assertIn(("index", "idx_llm_strategy_runs_signal_date"), names)

    def test_migration_backfills_quant_and_keeps_rows(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE picks (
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
                    PRIMARY KEY (snapshot_id, ticker)
                );
                CREATE TABLE strategy_pilot_picks (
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
                    PRIMARY KEY (pilot_name, signal_snapshot_id, strategy, ticker)
                );
                CREATE TABLE strategy_pilot_sessions (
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
                    PRIMARY KEY (pilot_name, signal_snapshot_id, strategy)
                );
                INSERT INTO picks VALUES (7, '2026-04-20', 'AAA', 1.0, 0.0, 0.9, 0.8, 'high', 'intraday', 'score_ranked');
                INSERT INTO strategy_pilot_picks VALUES (
                    'p', 7, '2026-04-20', '2026-04-21', 'score_ranked', 'AAA', 1, 1, 1.0,
                    'score_ranked', NULL, NULL, NULL, NULL, NULL
                );
                INSERT INTO strategy_pilot_sessions VALUES (
                    'p', 7, '2026-04-20', '2026-04-21', 'score_ranked', 1, 1, 1, 0.05, 1
                );
                """
            )
            conn.commit()

        init_db(self.settings)
        init_db(self.settings)

        with closing(self._connect()) as conn:
            for table in FAMILY_TABLES:
                rows = conn.execute(f"SELECT strategy_family FROM {table}").fetchall()
                self.assertEqual(rows, [("quant",)], table)
            pick = conn.execute("SELECT ticker, score, selection_bucket FROM picks").fetchone()
        self.assertEqual(pick, ("AAA", 1.0, "score_ranked"))

    def test_check_constraint_rejects_unknown_family(self) -> None:
        init_db(self.settings)
        with closing(self._connect()) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO picks (
                        snapshot_id, date, ticker, score, kap, momentum, volume,
                        risk, horizon, strategy_family
                    )
                    VALUES (1, '2026-04-20', 'AAA', 1, 0, 0, 0, 'high', 'intraday', 'oracle')
                    """
                )
            conn.execute(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, strategy_family
                )
                VALUES (1, '2026-04-20', 'AAA', 1, 0, 0, 0, 'high', 'intraday', 'llm')
                """
            )

    def test_pick_publication_writes_quant_family(self) -> None:
        init_db(self.settings)
        replace_picks_for_date(
            self.settings,
            [
                PickRow(
                    date=date(2026, 4, 20),
                    ticker="AAA",
                    score=1.0,
                    momentum=0.9,
                    volume=0.8,
                    risk="high",
                )
            ],
            date(2026, 4, 20),
            snapshot_id=7,
        )

        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT ticker, strategy_family FROM picks").fetchall()
        self.assertEqual(rows, [("AAA", "quant")])

    def test_pilot_baskets_and_sessions_write_quant_family(self) -> None:
        init_db(self.settings)
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 20),
            weights=Weights(date=date(2026, 4, 20), momentum_weight=0.4, volume_weight=0.6),
        )
        replace_picks_and_strategy_pilot_baskets(
            self.settings,
            rows=[],
            target_date=date(2026, 4, 20),
            snapshot_id=7,
            signal_date=date(2026, 4, 20),
            target_trade_date=date(2026, 4, 21),
            basket_rows=[
                {
                    "strategy": "score_ranked",
                    "ticker": "AAA",
                    "selection_rank": 1,
                    "candidate_rank": 1,
                    "score": 1.0,
                    "selection_bucket": "score_ranked",
                }
            ],
        )
        persist_strategy_pilot_review(
            self.settings,
            signal_snapshot_id=7,
            review_date=date(2026, 4, 21),
            target_prices={
                "AAA": PriceBar(
                    ticker="AAA",
                    date=date(2026, 4, 21),
                    open_price=10.0,
                    close_price=10.5,
                    volume=1000,
                )
            },
        )

        with closing(self._connect()) as conn:
            basket = conn.execute("SELECT strategy_family FROM strategy_pilot_picks").fetchall()
            sessions = conn.execute("SELECT strategy_family FROM strategy_pilot_sessions").fetchall()
        self.assertEqual(basket, [("quant",)])
        self.assertEqual(sessions, [("quant",)])

    def test_insert_once_returns_same_id_and_keeps_first_row(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 20), "daily_csv", "data")
        first_id = insert_llm_strategy_run(self.settings, self._record(snapshot_id))
        second_id = insert_llm_strategy_run(
            self.settings,
            self._record(
                snapshot_id,
                status="error",
                raw_response=None,
                parsed_picks=None,
                error_message="timeout",
                prompt_hash="different",
            ),
        )

        self.assertEqual(first_id, second_id)
        stored = get_llm_strategy_run(self.settings, snapshot_id, "test-model", "v1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["id"], first_id)
        self.assertEqual(stored["status"], "ok")
        self.assertEqual(stored["prompt_hash"], "abc123")
        self.assertEqual(stored["parsed_picks"], [{"ticker": "AAA", "rank": 1, "rationale": "volume spike"}])
        self.assertEqual(stored["candidate_tickers"], ["AAA", "BBB"])
        self.assertEqual(stored["request_params"], {"temperature": 0, "max_tokens": 1000})
        self.assertIsNone(stored["error_message"])

        other_id = insert_llm_strategy_run(self.settings, self._record(snapshot_id, prompt_version="v2"))
        self.assertNotEqual(other_id, first_id)
        runs = list_llm_strategy_runs_for_date(self.settings, date(2026, 4, 20))
        self.assertEqual([run["id"] for run in runs], [first_id, other_id])
        self.assertEqual(list_llm_strategy_runs_for_date(self.settings, date(2026, 4, 21)), [])
        self.assertIsNone(get_llm_strategy_run(self.settings, snapshot_id, "other-model", "v1"))

    def test_error_run_stores_without_response(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 20), "daily_csv", "data")
        insert_llm_strategy_run(
            self.settings,
            self._record(
                snapshot_id,
                status="error",
                raw_response=None,
                parsed_picks=None,
                reasoning_text=None,
                error_message="network unreachable",
            ),
        )
        stored = get_llm_strategy_run(self.settings, snapshot_id, "test-model", "v1")
        assert stored is not None
        self.assertEqual(stored["status"], "error")
        self.assertIsNone(stored["raw_response"])
        self.assertIsNone(stored["parsed_picks"])

    def test_update_is_rejected_by_trigger(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 20), "daily_csv", "data")
        run_id = insert_llm_strategy_run(self.settings, self._record(snapshot_id))

        with closing(self._connect()) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                conn.execute("UPDATE llm_strategy_runs SET status = 'invalid' WHERE id = ?", (run_id,))

        stored = get_llm_strategy_run(self.settings, snapshot_id, "test-model", "v1")
        assert stored is not None
        self.assertEqual(stored["status"], "ok")

    def test_delete_is_rejected_by_trigger(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 20), "daily_csv", "data")
        run_id = insert_llm_strategy_run(self.settings, self._record(snapshot_id))
        before = get_llm_strategy_run(self.settings, snapshot_id, "test-model", "v1")

        with closing(self._connect()) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                conn.execute("DELETE FROM llm_strategy_runs WHERE id = ?", (run_id,))
            conn.commit()

        self.assertIsNotNone(before)
        self.assertEqual(get_llm_strategy_run(self.settings, snapshot_id, "test-model", "v1"), before)

    def test_existing_db_gets_the_delete_trigger_without_a_version_bump(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 20), "daily_csv", "data")
        insert_llm_strategy_run(self.settings, self._record(snapshot_id))
        before = get_llm_strategy_run(self.settings, snapshot_id, "test-model", "v1")
        with closing(self._connect()) as conn:
            conn.execute("DROP TRIGGER llm_strategy_runs_no_delete")
            conn.commit()
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)

        init_db(self.settings)

        with closing(self._connect()) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                conn.execute("DELETE FROM llm_strategy_runs")
            conn.commit()
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
        self.assertIsNotNone(before)
        self.assertEqual(get_llm_strategy_run(self.settings, snapshot_id, "test-model", "v1"), before)

    def test_invalid_status_and_shapes_are_rejected(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 20), "daily_csv", "data")
        with self.assertRaisesRegex(ValueError, "status"):
            insert_llm_strategy_run(self.settings, self._record(snapshot_id, status="maybe"))
        with self.assertRaisesRegex(ValueError, "parsed pick"):
            insert_llm_strategy_run(
                self.settings,
                self._record(snapshot_id, parsed_picks=[{"ticker": "AAA"}]),
            )
        with self.assertRaises(TypeError):
            insert_llm_strategy_run(
                self.settings,
                self._record(snapshot_id, request_params={"when": date(2026, 4, 20)}),
            )
        with closing(self._connect()) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO llm_strategy_runs (
                        signal_snapshot_id, signal_date, target_trade_date, model_id,
                        prompt_version, prompt_hash, request_params_json,
                        candidate_tickers_json, status, created_at
                    )
                    VALUES (?, '2026-04-20', '2026-04-21', 'm', 'v1', 'h', '{}', '[]', 'maybe', 'now')
                    """,
                    (snapshot_id,),
                )
        self.assertEqual(list_llm_strategy_runs_for_date(self.settings, date(2026, 4, 20)), [])


if __name__ == "__main__":
    unittest.main()
