"""Universe benchmark, excess return, and guardrail (GitHub issue #42)."""

from __future__ import annotations

import shutil
import sqlite3
import unittest
import uuid
from datetime import date, timedelta
from pathlib import Path

from stock_expert.benchmark import (
    GUARDRAIL_SESSION_TARGET,
    UniverseBenchmark,
    benchmark_session,
    benchmark_window_summary,
    evaluate_universe_guardrail,
    guardrail_text,
    universe_benchmark,
)
from stock_expert.config import Settings
from stock_expert.database import connect, init_db, persist_review_bundle, review_benchmark_rows_conn
from stock_expert.models import PriceBar, Weights
from stock_expert.pilot import PILOT_NAME
from stock_expert.services import universe_guardrail_output
from stock_expert.web_api import load_strategy_evidence

BUCKETED = f"{PILOT_NAME}:bucketed"


def _bar(ticker: str, open_price: float, close_price: float) -> PriceBar:
    return PriceBar(ticker=ticker, date=date(2026, 12, 1), open_price=open_price, close_price=close_price, volume=1.0)


class UniverseBenchmarkCalculationTests(unittest.TestCase):
    def test_equal_weight_mean_median_and_size_over_priced_rows(self) -> None:
        result = universe_benchmark(
            [
                _bar("A", 10.0, 11.0),  # +10%
                _bar("B", 10.0, 9.0),  # -10%
                _bar("C", 10.0, 10.2),  # +2%
                _bar("D", 0.0, 5.0),  # no open: skipped
                {"ticker": "E", "open_price": 10.0, "close_price": None},  # no close: skipped
            ]
        )
        self.assertEqual(result, UniverseBenchmark(universe_size=3, mean_return=0.006667, median_return=0.02))

    def test_empty_universe_has_no_benchmark(self) -> None:
        self.assertIsNone(universe_benchmark([]))
        self.assertIsNone(universe_benchmark([_bar("A", 0.0, 1.0)]))


def _session(review_date: date, excess: float | None, version: str = BUCKETED) -> dict[str, object]:
    return {"reviewDate": review_date.isoformat(), "strategyVersion": version, "excessReturn": excess}


class UniverseGuardrailTests(unittest.TestCase):
    def _sessions(self, count: int, excess: float) -> list[dict[str, object]]:
        start = date(2026, 9, 1)
        return [_session(start + timedelta(days=index), excess) for index in range(count)]

    def test_not_applicable_unless_promoted(self) -> None:
        guardrail = evaluate_universe_guardrail(self._sessions(25, -0.01), "active")
        self.assertEqual(guardrail["status"], "not_applicable")
        self.assertIn("never switches strategy", guardrail_text(guardrail))

    def test_insufficient_data_below_session_target(self) -> None:
        sessions = self._sessions(GUARDRAIL_SESSION_TARGET - 1, -0.05)
        sessions.append(_session(date(2026, 12, 1), None))  # not captured: ignored
        sessions.append(_session(date(2026, 12, 2), -0.05, version="score-v1"))  # not bucketed: ignored
        guardrail = evaluate_universe_guardrail(sessions, "promoted")
        self.assertEqual(guardrail["status"], "insufficient_data")
        self.assertEqual(guardrail["sessionCount"], GUARDRAIL_SESSION_TARGET - 1)
        self.assertTrue(guardrail_text(guardrail).startswith("insufficient_data: 19/20"))

    def test_pass_and_flag_use_latest_sessions_only(self) -> None:
        old_losses = self._sessions(10, -0.5)
        recent = [_session(date(2026, 11, 1) + timedelta(days=index), 0.002) for index in range(20)]
        passed = evaluate_universe_guardrail(old_losses + recent, "promoted")
        self.assertEqual(passed["status"], "pass")
        self.assertEqual(passed["meanExcessReturn"], 0.002)
        self.assertEqual(passed["sessionsBeatingUniverse"], 20)
        self.assertEqual(passed["startReviewDate"], "2026-11-01")

        flagged = evaluate_universe_guardrail(self._sessions(20, -0.001), "promoted")
        self.assertEqual(flagged["status"], "flag")
        self.assertTrue(guardrail_text(flagged).startswith("FLAG"))


class UniverseBenchmarkPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"universe_benchmark_{uuid.uuid4().hex}"
        self.settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(self.settings)

    def _review(
        self,
        signal_date: date,
        review_date: date,
        avg_return: float,
        benchmark: UniverseBenchmark | None,
        strategy_version: str = BUCKETED,
    ) -> tuple[int, bool]:
        return persist_review_bundle(
            self.settings,
            as_of=signal_date,
            review_date=review_date,
            avg_return=avg_return,
            win_rate=0.0,
            picks=[{"ticker": "AAA", "score": 1.0, "open_price": 100.0, "close_price": 100.0 * (1 + avg_return)}],
            weights=Weights(date=review_date, momentum_weight=0.6, volume_weight=0.4),
            candidate_outcomes=[],
            signal_snapshot_id=None,
            strategy_version=strategy_version,
            universe_benchmark=benchmark,
            review_snapshot_id=None,
        )

    def _benchmarks(self) -> list[dict[str, object]]:
        with connect(self.settings) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM review_universe_benchmarks ORDER BY review_run_id")]

    def test_benchmark_is_stored_once_and_immutable(self) -> None:
        review_id, created = self._review(
            date(2026, 12, 1), date(2026, 12, 2), 0.02, UniverseBenchmark(500, -0.01, -0.005)
        )
        self.assertTrue(created)
        stored = self._benchmarks()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["review_run_id"], review_id)
        self.assertEqual(stored[0]["universe_size"], 500)

        # Rerun with other numbers (later data) keeps the first benchmark.
        rerun_id, created = self._review(
            date(2026, 12, 1), date(2026, 12, 2), 0.02, UniverseBenchmark(501, 0.5, 0.5)
        )
        self.assertFalse(created)
        self.assertEqual(rerun_id, review_id)
        self.assertEqual(self._benchmarks(), stored)

        with connect(self.settings) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable evidence"):
                conn.execute("UPDATE review_universe_benchmarks SET mean_return = 0.5")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable evidence"):
                conn.execute("DELETE FROM review_universe_benchmarks")
        self.assertEqual(self._benchmarks(), stored)

    def test_legacy_review_reports_not_captured_without_backfill(self) -> None:
        self._review(date(2026, 12, 1), date(2026, 12, 2), 0.02, None)
        init_db(self.settings)  # migrations never backfill
        self.assertEqual(self._benchmarks(), [])
        with connect(self.settings) as conn:
            sessions = [benchmark_session(row) for row in review_benchmark_rows_conn(conn)]
        self.assertEqual(sessions[0]["status"], "not_captured")
        self.assertIsNone(sessions[0]["excessReturn"])
        summary = benchmark_window_summary(sessions)
        self.assertEqual(summary["status"], "not_captured")
        self.assertIsNone(summary["picksCompoundedReturn"])

    def test_window_summary_compounds_captured_sessions_only(self) -> None:
        self._review(date(2026, 12, 1), date(2026, 12, 2), 0.05, None)
        self._review(date(2026, 12, 2), date(2026, 12, 3), 0.02, UniverseBenchmark(10, -0.01, 0.0))
        self._review(date(2026, 12, 3), date(2026, 12, 4), -0.01, UniverseBenchmark(10, 0.01, 0.0))
        with connect(self.settings) as conn:
            summary = benchmark_window_summary([benchmark_session(row) for row in review_benchmark_rows_conn(conn)])
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["capturedSessionCount"], 2)
        self.assertEqual(summary["notCapturedSessionCount"], 1)
        self.assertAlmostEqual(summary["picksCompoundedReturn"], 1.02 * 0.99 - 1, places=6)
        self.assertAlmostEqual(summary["universeCompoundedReturn"], 0.99 * 1.01 - 1, places=6)
        self.assertAlmostEqual(summary["meanExcessReturn"], (0.03 - 0.02) / 2, places=6)
        self.assertEqual(summary["sessionsBeatingUniverse"], 1)
        self.assertEqual([item["excessReturn"] for item in summary["sessions"]], [None, 0.03, -0.02])

    def _promote_pilot(self) -> None:
        """Ten complete paired pilot sessions where bucketed wins (promotion)."""
        with connect(self.settings) as conn:
            conn.execute(
                """
                INSERT INTO strategy_pilot_state (
                    pilot_name, status, started_signal_date, momentum_weight, volume_weight, decision_reason
                ) VALUES (?, 'promoted', '2026-07-01', 0.6, 0.4, 'promotion_thresholds_met')
                """,
                (PILOT_NAME,),
            )
            for index in range(10):
                day = (date(2026, 7, 1) + timedelta(days=index)).isoformat()
                for strategy, value in (("score_ranked", 0.0), ("bucketed", 0.01)):
                    conn.execute(
                        """
                        INSERT INTO strategy_pilot_sessions (
                            pilot_name, signal_snapshot_id, signal_date, review_date, strategy,
                            pick_count, evaluated_count, wins, avg_return, is_complete
                        ) VALUES (?, ?, ?, ?, ?, 5, 5, 0, ?, 1)
                        """,
                        (PILOT_NAME, 1000 + index, day, day, strategy, value),
                    )

    def test_strategy_evidence_exposes_excess_and_guardrail(self) -> None:
        self._promote_pilot()
        start = date(2026, 9, 1)
        for index in range(GUARDRAIL_SESSION_TARGET + 1):
            signal = start + timedelta(days=index)
            benchmark = None if index == 0 else UniverseBenchmark(400, 0.01, 0.005)
            self._review(signal, signal + timedelta(days=1), 0.005, benchmark)

        evidence = load_strategy_evidence(self.settings, window=5)
        window = evidence["universeBenchmark"]
        self.assertEqual(window["status"], "captured")
        self.assertEqual(len(window["sessions"]), 5)
        self.assertEqual({item["excessReturn"] for item in window["sessions"]}, {-0.005})
        self.assertEqual(window["meanExcessReturn"], -0.005)
        guardrail = evidence["universeGuardrail"]
        self.assertEqual(guardrail["pilotStatus"], "promoted")
        self.assertEqual(guardrail["status"], "flag")
        self.assertEqual(guardrail["sessionCount"], GUARDRAIL_SESSION_TARGET)

        all_window = load_strategy_evidence(self.settings, window=None)["universeBenchmark"]
        self.assertEqual(all_window["status"], "partial")
        self.assertEqual(all_window["notCapturedSessionCount"], 1)

        # The CLI reads the same stored rows and the stored pilot status.
        self.assertTrue(universe_guardrail_output(self.settings).startswith("FLAG"))

        # Bounded to the selected end review date: too few sessions then.
        bounded = load_strategy_evidence(self.settings, window=5, end_review_date=start + timedelta(days=6))
        self.assertEqual(bounded["universeGuardrail"]["status"], "insufficient_data")

    def test_empty_strategy_evidence_has_benchmark_fields(self) -> None:
        evidence = load_strategy_evidence(self.settings, window=10)
        self.assertEqual(evidence["status"], "empty")
        self.assertEqual(evidence["universeBenchmark"]["status"], "not_captured")
        self.assertEqual(evidence["universeGuardrail"]["status"], "not_applicable")
        self.assertIn("not_applicable", universe_guardrail_output(self.settings))


if __name__ == "__main__":
    unittest.main()
