"""The /bist miss-analysis helper reads stored review evidence read-only (issue #118)."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import sqlite3
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from stock_expert.config import Settings
from stock_expert.database import connect, init_db

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER = REPO_ROOT / ".claude" / "skills" / "bist" / "miss_analysis.py"

NOT_RANKED = "No recomputed candidate in the signal-date top ranks."


def load_helper():
    spec = importlib.util.spec_from_file_location("bist_miss_analysis", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MissAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.helper = load_helper()
        # The '#' would end a naive "file:" URI early.
        self.base_dir = REPO_ROOT / ".test_tmp" / f"miss #{uuid.uuid4().hex}"
        self.base_dir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base_dir, ignore_errors=True)
        self.settings = Settings(
            base_dir=self.base_dir, data_dir=self.base_dir, db_path=self.base_dir / "test.db"
        )
        init_db(self.settings)

    def add_review(
        self,
        review_id: int,
        signal_date: str,
        review_date: str,
        movers: list[tuple] | None,
        picks: tuple[tuple[str, float, int], ...] = (("PICK1", 0.05, 1), ("PICK2", -0.01, 0)),
        basket: tuple[str, ...] = ("PICK1", "PICK2"),
    ) -> None:
        """`movers` are (order, ticker, classification, reason, return, rank, note); None = not captured."""
        with connect(self.settings) as conn:
            conn.execute(
                "INSERT INTO review_runs (id, as_of_date, review_date, avg_return, win_rate, pick_count, wins,"
                " momentum_weight, volume_weight, signal_snapshot_id, strategy_version, missed_movers_captured)"
                " VALUES (?, ?, ?, 0.02, 0.5, ?, 1, 0.6, 0.4, ?, 'bucketed-default-v1:bucketed', ?)",
                (review_id, signal_date, review_date, len(picks), review_id, 0 if movers is None else 1),
            )
            conn.executemany(
                "INSERT INTO review_pick_results VALUES (?, ?, 1.0, 10.0, 10.0, ?, ?)",
                [(review_id, *pick) for pick in picks],
            )
            conn.executemany(
                "INSERT INTO picks (snapshot_id, date, ticker, score, kap, momentum, volume, risk, horizon)"
                " VALUES (?, ?, ?, 1.0, 0, 0, 0, 'low', 'intraday')",
                [(review_id, signal_date, ticker) for ticker in basket],
            )
            conn.executemany(
                "INSERT INTO review_missed_mover_results (review_run_id, mover_order, ticker, classification,"
                " reason, close_change_return, data_status, candidate_rank, selection_note, setup_penalty)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        review_id, order, ticker, classification, reason, value,
                        "ranked_candidate" if rank else "not_in_current_ranked_candidates",
                        rank, note, 0.03 if rank else None,
                    )
                    for order, ticker, classification, reason, value, rank, note in movers or []
                ],
            )

    def analyse(self, review_id: int) -> dict:
        return self.helper.miss_analysis(self.settings, review_id)

    def test_figures_match_the_stored_rows(self) -> None:
        self.add_review(5, "2026-12-29", "2026-12-30", [
            (1, "LIMIT", "non_actionable", "setup_penalized_limit_up", 0.1, 227, "setup_penalized_limit_up"),
            (2, "TINY", "non_actionable", "low_liquidity", 0.0999, None, NOT_RANKED),
            (3, "NEAR", "actionable", "not_selected_by_score", 0.0616, 19, "near_cutoff"),
            (13, "TOP", "actionable", "not_selected_by_score", 0.0495, 2, "penalized_by_setup_context"),
        ])
        report = self.analyse(5)

        self.assertEqual(report["status"], "captured")
        self.assertEqual(report["database"], str(self.settings.db_path))
        self.assertEqual(
            {key: report["review"][key] for key in ("review_run_id", "signal_date", "review_date", "basket_size")},
            {"review_run_id": 5, "signal_date": "2026-12-29", "review_date": "2026-12-30", "basket_size": 2},
        )
        self.assertEqual(
            [(row["ticker"], row["return_pct"], row["won"]) for row in report["reviewed_picks"]],
            [("PICK1", 0.05, True), ("PICK2", -0.01, False)],
        )
        actionable, non_actionable = report["missed"]["actionable"], report["missed"]["non_actionable"]
        self.assertEqual([row["ticker"] for row in non_actionable], ["LIMIT", "TINY"])
        self.assertEqual(
            {key: non_actionable[0][key] for key in ("reason", "return_pct", "candidate_rank", "selection_note")},
            {
                "reason": "setup_penalized_limit_up", "return_pct": 0.1, "candidate_rank": 227,
                "selection_note": "setup_penalized_limit_up",
            },
        )
        self.assertIsNone(non_actionable[1]["candidate_rank"])
        self.assertFalse(non_actionable[1]["inside_basket_size"])
        self.assertEqual([(row["ticker"], row["inside_basket_size"]) for row in actionable], [("NEAR", False), ("TOP", True)])
        self.assertEqual([row["reserved_slot"] for row in actionable], [False, True])

    def test_bucketed_misses_show_which_active_bucket_gates_they_pass(self) -> None:
        near = ("actionable", "not_selected_by_score", 0.06)
        self.add_review(5, "2026-12-29", "2026-12-30", [
            (1, "ALLGATES", *near, 17, "near_cutoff"),
            (2, "PENALTY", *near, 3, "penalized_by_setup_context"),
            (3, "UNRANKED", *near, None, NOT_RANKED),
        ])
        with connect(self.settings) as conn:
            conn.executemany(
                "UPDATE review_missed_mover_results SET momentum = 1.0, volume = 0.94, liquidity = 1.0,"
                " technical = ?, setup_penalty = ? WHERE ticker = ?",
                [(0.06, 0.03, "ALLGATES"), (0.02, 0.035, "PENALTY")],
            )
            conn.execute("UPDATE picks SET selection_bucket = 'core_momentum' WHERE ticker = 'PICK1'")
            conn.execute("UPDATE picks SET strategy_family = 'llm' WHERE ticker = 'PICK2'")

        report = self.analyse(5)
        rows = {row["ticker"]: row for row in report["missed"]["actionable"]}
        self.assertEqual(
            rows["ALLGATES"]["qualified_buckets"], ["core_momentum", "breakout_technical", "coverage_recovery"]
        )
        self.assertEqual(rows["PENALTY"]["qualified_buckets"], [])
        self.assertEqual((rows["PENALTY"]["technical"], rows["PENALTY"]["setup_penalty"]), (0.02, 0.035))
        self.assertIsNone(rows["UNRANKED"]["qualified_buckets"])
        # An LLM shadow pick is never part of the quant basket.
        self.assertEqual([row["selection_bucket"] for row in report["reviewed_picks"]], ["core_momentum", None])
        self.assertEqual(report["review"]["basket_size"], 1)

        with connect(self.settings) as conn:
            conn.execute("UPDATE review_runs SET strategy_version = 'score-v1'")
        self.assertIsNone(self.analyse(5)["missed"]["actionable"][0]["qualified_buckets"])

    def test_thresholds_are_the_active_settings_without_secrets(self) -> None:
        self.add_review(5, "2026-12-29", "2026-12-30", [])
        thresholds = self.analyse(5)["thresholds"]
        self.assertEqual(thresholds["near_cutoff_max_rank"], self.settings.near_cutoff_max_rank)
        self.assertEqual(thresholds["min_daily_win_return"], 0.04)
        self.assertNotIn("openrouter_api_key", thresholds)

    def test_repeated_pattern_uses_only_earlier_captured_session_reviews(self) -> None:
        near = ("actionable", "not_selected_by_score")
        self.add_review(1, "2026-12-22", "2026-12-23", None)
        self.add_review(2, "2026-12-23", "2026-12-24", [(1, "NEAR", *near, 0.07, 9, "near_cutoff")])
        self.add_review(3, "2026-12-25", "2026-12-26", [(1, "NEAR", *near, 0.07, 9, "near_cutoff")])  # Saturday
        self.add_review(4, "2026-12-28", "2026-12-29", [
            (1, "OTHER", *near, 0.08, 7, "near_cutoff"),
            (13, "NEAR", *near, 0.05, 11, "near_cutoff"),
        ])
        self.add_review(5, "2026-12-29", "2026-12-30", [
            (1, "NEAR", *near, 0.06, 19, "near_cutoff"),
            (2, "NEW", *near, 0.05, 60, "below_top_pick_cutoff"),
            (13, "RESERVED", *near, 0.04, 12, "near_cutoff"),
        ])
        self.add_review(6, "2026-12-30", "2026-12-31", [(1, "NEW", *near, 0.05, 60, "below_top_pick_cutoff")])
        recent = self.analyse(5)["recent"]

        self.assertEqual([row["review_run_id"] for row in recent["reviews"]], [4, 2, 1])
        self.assertEqual([row["status"] for row in recent["reviews"]], ["captured", "captured", "not_captured"])
        self.assertEqual([row["reserved_rows"] for row in recent["reviews"]], [1, 0, None])
        self.assertEqual(recent["captured_reviews"], 2)
        self.assertEqual(recent["skipped_non_session_review_dates"], ["2026-12-26"])
        patterns = {(row["selection_note"], row["reserved_slot"]): row for row in recent["patterns"]}
        self.assertEqual(
            {key: patterns[("near_cutoff", False)][key] for key in ("this_review_rows", "recent_rows", "recent_reviews")},
            {"this_review_rows": 1, "recent_rows": 2, "recent_reviews": 2},
        )
        self.assertEqual(patterns[("near_cutoff", True)]["recent_rows"], 1)
        self.assertEqual(patterns[("below_top_pick_cutoff", False)]["recent_reviews"], 0)
        self.assertEqual(recent["repeated_tickers"], [{"ticker": "NEAR", "review_dates": ["2026-12-29", "2026-12-24"]}])

    def test_recent_window_is_bounded(self) -> None:
        with patch.object(self.helper, "RECENT_REVIEWS", 2):
            for review_id, (signal, review) in enumerate(
                [("2026-12-21", "2026-12-22"), ("2026-12-22", "2026-12-23"), ("2026-12-23", "2026-12-24"),
                 ("2026-12-28", "2026-12-29")], start=1
            ):
                self.add_review(review_id, signal, review, [])
            self.assertEqual([row["review_run_id"] for row in self.analyse(4)["recent"]["reviews"]], [3, 2])

    def test_nothing_to_analyse_statuses(self) -> None:
        self.add_review(1, "2026-12-28", "2026-12-29", None)
        self.add_review(2, "2026-12-29", "2026-12-30", [])
        self.assertEqual(self.analyse(1)["status"], "not_captured")
        self.assertEqual(self.analyse(2)["status"], "no_missed_movers")

    def test_basket_picks_without_a_stored_result_are_listed(self) -> None:
        self.add_review(5, "2026-12-29", "2026-12-30", [], basket=("PICK1", "PICK2", "UNPRICED"))
        report = self.analyse(5)
        self.assertEqual(report["picks_without_result"], ["UNPRICED"])
        self.assertEqual(report["review"]["basket_size"], 3)

    def test_the_database_is_opened_read_only(self) -> None:
        self.add_review(5, "2026-12-29", "2026-12-30", [])
        before = hashlib.sha256(self.settings.db_path.read_bytes()).hexdigest()
        self.analyse(5)
        self.assertEqual(hashlib.sha256(self.settings.db_path.read_bytes()).hexdigest(), before)
        with contextlib.closing(self.helper.open_read_only(self.settings.db_path)) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM review_runs")

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(self.helper, "get_settings", return_value=self.settings),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = self.helper.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_command_prints_json_and_fails_cleanly(self) -> None:
        self.add_review(5, "2026-12-29", "2026-12-30", [])
        code, out, _ = self.run_main("5")
        self.assertEqual((code, json.loads(out)["review"]["review_run_id"]), (0, 5))

        code, out, err = self.run_main("99")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("review_run_id 99", err)

    def test_a_missing_database_is_an_error_and_is_not_created(self) -> None:
        self.settings.db_path.unlink()
        code, _, err = self.run_main("5")
        self.assertEqual(code, 1)
        self.assertIn("failed:", err)
        self.assertFalse(self.settings.db_path.exists())


if __name__ == "__main__":
    unittest.main()
