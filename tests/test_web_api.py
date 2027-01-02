from __future__ import annotations

import os
import json
import subprocess
import tempfile
import threading
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from stock_expert import database
from stock_expert.config import Settings
from stock_expert.database import (
    connect,
    create_snapshot_run,
    init_db,
    persist_daily_snapshot,
    replace_picks_for_date,
)
from stock_expert.models import PickRow
from stock_expert.signal_window import assess_signal_window
from stock_expert.web_api import (
    DEFAULT_PORT,
    REQUIRED_CSV_FILES,
    RoutineApiServer,
    RoutineRequestError,
    build_routine_preview,
    execute_routine,
    load_review_by_id,
    load_review_history,
    load_latest_picks,
    load_latest_review,
    load_snapshot_detail,
    load_snapshot_history,
    load_strategy_playback,
    load_strategy_evidence,
)


class RoutineWebApiTests(unittest.TestCase):
    def test_default_api_port_avoids_the_windows_reserved_development_range(self) -> None:
        self.assertEqual(DEFAULT_PORT, 18765)
        self.assertFalse(8760 <= DEFAULT_PORT <= 8859)

    def setUp(self) -> None:
        workspace_tmp = Path(".test_tmp")
        workspace_tmp.mkdir(exist_ok=True)
        self.temp_dir = tempfile.TemporaryDirectory(dir=workspace_tmp)
        self.base_dir = Path(self.temp_dir.name)
        self.data_dir = self.base_dir / "data"
        self.data_dir.mkdir()
        self.settings = Settings(
            base_dir=self.base_dir,
            data_dir=self.data_dir,
            db_path=self.data_dir / "test.db",
        )
        init_db(self.settings)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_inputs(self, modified: date = date(2026, 7, 14)) -> None:
        timestamp = datetime(modified.year, modified.month, modified.day, 18, 0).timestamp()
        for name in REQUIRED_CSV_FILES:
            path = self.data_dir / name
            path.write_text("header\nvalue\n", encoding="utf-8")
            os.utime(path, (timestamp, timestamp))

    def seed_strategy_evidence_session(
        self,
        *,
        signal_date: str,
        review_date: str,
        score_return: float,
        bucketed_return: float,
        advancer_count: int,
        complete: bool = True,
    ) -> tuple[int, int]:
        init_db(self.settings)
        with connect(self.settings) as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO strategy_pilot_state (
                    pilot_name, status, started_signal_date, momentum_weight,
                    volume_weight, decision_reason
                ) VALUES ('bucketed-default-v1', 'active', '2026-07-01', 0.6, 0.4, 'pilot_active')
                """
            )
            snapshot_id = int(
                connection.execute(
                    """
                    INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
                    VALUES (?, 'daily_csv', 'data')
                    """,
                    (signal_date,),
                ).lastrowid
            )
            connection.executemany(
                """
                INSERT INTO stocks (
                    snapshot_id, ticker, date, open_price, close_price, volume
                ) VALUES (?, ?, ?, 10, ?, 1000)
                """,
                [
                    (
                        snapshot_id,
                        f"S{snapshot_id}{index}",
                        signal_date,
                        11 if index <= advancer_count else 9,
                    )
                    for index in range(1, 5)
                ],
            )
            review_id = int(
                connection.execute(
                    """
                    INSERT INTO review_runs (
                        as_of_date, review_date, avg_return, win_rate, pick_count,
                        wins, momentum_weight, volume_weight, signal_snapshot_id
                    ) VALUES (?, ?, ?, 0.2, 5, 1, 0.6, 0.4, ?)
                    """,
                    (signal_date, review_date, score_return, snapshot_id),
                ).lastrowid
            )
            connection.executemany(
                """
                INSERT INTO candidate_outcomes (
                    review_run_id, signal_date, review_date, ticker,
                    candidate_rank, score, momentum, volume, technical,
                    fundamental, quality, setup_penalty, selected_score_ranked,
                    selected_bucketed, bucketed_bucket, return_pct, won
                ) VALUES (?, ?, ?, ?, ?, ?, 0.7, 0.6, 0.06, 0.01, 0.02, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        review_id,
                        signal_date,
                        review_date,
                        f"C{snapshot_id}{rank}",
                        rank,
                        1.0 - rank / 100,
                        0.0 if rank == 1 else 0.03,
                        1 if rank <= 3 else 0,
                        1 if rank in {2, 4} else 0,
                        "core_momentum" if rank in {2, 4} else None,
                        rank / 100,
                        1 if rank >= 4 else 0,
                    )
                    for rank in range(1, 6)
                ],
            )
            connection.executemany(
                """
                INSERT INTO strategy_pilot_sessions (
                    pilot_name, signal_snapshot_id, signal_date, review_date,
                    strategy, pick_count, evaluated_count, wins, avg_return,
                    is_complete
                ) VALUES ('bucketed-default-v1', ?, ?, ?, ?, 3, ?, ?, ?, ?)
                """,
                [
                    (
                        snapshot_id,
                        signal_date,
                        review_date,
                        "score_ranked",
                        3 if complete else 2,
                        1 if score_return >= 0.04 else 0,
                        score_return,
                        1 if complete else 0,
                    ),
                    (
                        snapshot_id,
                        signal_date,
                        review_date,
                        "bucketed",
                        3 if complete else 2,
                        1 if bucketed_return >= 0.04 else 0,
                        bucketed_return,
                        1 if complete else 0,
                    ),
                ],
            )
        return snapshot_id, review_id

    def test_latest_review_returns_none_for_empty_database(self) -> None:
        self.assertIsNone(load_latest_review(self.settings))

    def test_latest_picks_returns_none_for_empty_database(self) -> None:
        self.assertIsNone(load_latest_picks(self.settings))

    def test_strategy_evidence_returns_explicit_empty_state(self) -> None:
        evidence = load_strategy_evidence(self.settings)

        self.assertEqual(evidence["status"], "empty")
        self.assertEqual(evidence["window"]["includedReviewCount"], 0)
        self.assertEqual(evidence["comparison"]["status"], "unavailable")
        self.assertEqual(evidence["candidateEvidence"]["status"], "unavailable")
        self.assertEqual(evidence["factorEvidence"]["status"], "unavailable")
        self.assertEqual(evidence["factorEvidence"]["sessionCount"], 0)
        self.assertEqual(evidence["breadth"]["status"], "unavailable")
        self.assertIsNone(evidence["window"]["sessionSpan"])

    def seed_plain_snapshot(self, snapshot_date: str, source_label: str = "daily_csv") -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            connection.execute(
                "INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir) VALUES (?, ?, 'data')",
                (snapshot_date, source_label),
            )

    def test_strategy_evidence_reports_sessions_without_operational_snapshot(self) -> None:
        self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        self.seed_strategy_evidence_session(
            signal_date="2026-07-06",
            review_date="2026-07-07",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        self.seed_plain_snapshot("2026-07-02")
        self.seed_plain_snapshot("2026-07-07")
        # A non-operational repair source in the gap does not fill it.
        self.seed_plain_snapshot("2026-07-03", source_label="yahoo_ohlcv")
        # Snapshots outside the span do not matter.
        self.seed_plain_snapshot("2026-06-30")

        evidence = load_strategy_evidence(self.settings, window=5)

        # Span 07-01 (first signal) .. 07-07 (last review); 07-04/05 are a weekend.
        self.assertEqual(
            evidence["window"]["sessionSpan"],
            {
                "startDate": "2026-07-01",
                "endDate": "2026-07-07",
                "sessionCount": 5,
                "missingSessionCount": 1,
                "missingSessions": ["2026-07-03"],
            },
        )

    def test_strategy_evidence_counts_every_missing_session_in_span(self) -> None:
        self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        self.seed_strategy_evidence_session(
            signal_date="2026-07-08",
            review_date="2026-07-09",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )

        evidence = load_strategy_evidence(self.settings, window=5)

        span = evidence["window"]["sessionSpan"]
        self.assertEqual(span["sessionCount"], 7)
        self.assertEqual(span["missingSessionCount"], 5)
        self.assertEqual(
            span["missingSessions"],
            ["2026-07-02", "2026-07-03", "2026-07-06", "2026-07-07", "2026-07-09"],
        )

    def test_strategy_evidence_contiguous_window_has_no_missing_sessions(self) -> None:
        for signal_date, review_date in (
            ("2026-07-01", "2026-07-02"),
            ("2026-07-02", "2026-07-03"),
            ("2026-07-03", "2026-07-06"),
        ):
            self.seed_strategy_evidence_session(
                signal_date=signal_date,
                review_date=review_date,
                score_return=0.01,
                bucketed_return=0.02,
                advancer_count=2,
            )
        self.seed_plain_snapshot("2026-07-06")

        evidence = load_strategy_evidence(self.settings, window=5)

        self.assertEqual(
            evidence["window"]["sessionSpan"],
            {
                "startDate": "2026-07-01",
                "endDate": "2026-07-06",
                "sessionCount": 4,
                "missingSessionCount": 0,
                "missingSessions": [],
            },
        )

    def test_strategy_evidence_is_bounded_and_uses_exact_signal_snapshots(self) -> None:
        self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        self.seed_strategy_evidence_session(
            signal_date="2026-07-02",
            review_date="2026-07-03",
            score_return=-0.01,
            bucketed_return=0.03,
            advancer_count=1,
        )
        self.seed_strategy_evidence_session(
            signal_date="2026-07-03",
            review_date="2026-07-06",
            score_return=0.80,
            bucketed_return=-0.80,
            advancer_count=4,
        )
        with connect(self.settings) as connection:
            repair_snapshot_id = int(
                connection.execute(
                    """
                    INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
                    VALUES ('2026-07-02', 'repair', 'repair')
                    """
                ).lastrowid
            )
            connection.execute(
                """
                INSERT INTO stocks (
                    snapshot_id, ticker, date, open_price, close_price, volume
                ) VALUES (?, 'LATER', '2026-07-02', 10, 20, 1000)
                """,
                (repair_snapshot_id,),
            )

        evidence = load_strategy_evidence(
            self.settings,
            window=5,
            end_review_date=date(2026, 7, 3),
        )

        self.assertEqual(evidence["window"]["includedReviewCount"], 2)
        self.assertEqual(evidence["window"]["endReviewDate"], "2026-07-03")
        self.assertEqual(evidence["candidateEvidence"]["candidateCount"], 10)
        self.assertEqual(evidence["candidateEvidence"]["capturedReviewCount"], 2)
        self.assertEqual(evidence["candidateEvidence"]["setupPenalty"]["penalized"]["count"], 8)
        self.assertEqual(evidence["candidateEvidence"]["setupPenalty"]["unpenalized"]["count"], 2)
        self.assertEqual(evidence["comparison"]["completePairedSessions"], 2)
        self.assertEqual(evidence["comparison"]["bucketedSessionWins"], 2)
        self.assertEqual(evidence["pilot"]["completedSessions"], 2)
        self.assertEqual(evidence["breadth"]["averageAdvancerRatio"], 0.375)
        self.assertEqual(
            [row["advancerRatio"] for row in evidence["breadth"]["sessions"]],
            [0.5, 0.25],
        )

    def add_candidate_outcomes(self, review_id: int, signal_date: str, review_date: str, ranks: range) -> None:
        with connect(self.settings) as connection:
            connection.executemany(
                """
                INSERT INTO candidate_outcomes (
                    review_run_id, signal_date, review_date, ticker,
                    candidate_rank, score, momentum, volume, technical,
                    fundamental, quality, setup_penalty, selected_score_ranked,
                    selected_bucketed, bucketed_bucket, return_pct, won
                ) VALUES (?, ?, ?, ?, ?, ?, 0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0, 0, NULL, ?, 0)
                """,
                [
                    (review_id, signal_date, review_date, f"X{review_id}{rank}", rank, 1.0 - rank / 100, -rank / 100)
                    for rank in ranks
                ],
            )

    def test_strategy_evidence_factor_section_is_windowed_and_skips_thin_sessions(self) -> None:
        _, first_review = self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        self.add_candidate_outcomes(first_review, "2026-07-01", "2026-07-02", range(6, 12))
        _, second_review = self.seed_strategy_evidence_session(
            signal_date="2026-07-02",
            review_date="2026-07-03",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        self.seed_strategy_evidence_session(
            signal_date="2026-07-03",
            review_date="2026-07-06",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )

        with patch("stock_expert.web_api.rank_candidates", side_effect=AssertionError("ranking invoked")):
            evidence = load_strategy_evidence(self.settings, window=5, end_review_date=date(2026, 7, 3))
            everything = load_strategy_evidence(self.settings, window=None)

        factor = evidence["factorEvidence"]
        self.assertEqual(factor["status"], "available")
        self.assertEqual(factor["sessionCount"], 1)
        self.assertEqual(factor["skippedSessionCount"], 1)
        self.assertEqual(factor["candidateCount"], 11)
        self.assertEqual(everything["factorEvidence"]["skippedSessionCount"], 2)
        score = next(row for row in factor["fields"] if row["field"] == "score")
        self.assertEqual(score["icSessionCount"], 1)
        self.assertIsNotNone(score["meanRankIc"])
        self.assertIn("not a forecast", factor["note"])

    def test_strategy_evidence_keeps_incomplete_pairs_visible(self) -> None:
        self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
            complete=False,
        )

        evidence = load_strategy_evidence(self.settings, window=5)

        self.assertEqual(evidence["comparison"]["status"], "partial")
        self.assertEqual(evidence["comparison"]["completePairedSessions"], 0)
        self.assertEqual(evidence["comparison"]["incompletePairedSessions"], 1)
        self.assertEqual(evidence["pilot"]["completedSessions"], 0)

    def test_strategy_evidence_uses_signal_date_for_pilot_start_boundary(self) -> None:
        self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        with connect(self.settings) as connection:
            connection.execute(
                """
                UPDATE strategy_pilot_state
                SET started_signal_date = '2026-07-02'
                WHERE pilot_name = 'bucketed-default-v1'
                """
            )

        evidence = load_strategy_evidence(
            self.settings,
            window=5,
            end_review_date=date(2026, 7, 2),
        )

        self.assertEqual(evidence["window"]["endReviewDate"], "2026-07-02")
        self.assertEqual(evidence["pilot"]["status"], "not_started")
        self.assertEqual(evidence["pilot"]["selectedStrategy"], "score_ranked")
        self.assertEqual(evidence["pilot"]["decisionReason"], "pilot_not_started_as_of_window")

    def test_strategy_evidence_marks_missing_pilot_sessions_as_unpaired(self) -> None:
        self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        missing_snapshot_id, _ = self.seed_strategy_evidence_session(
            signal_date="2026-07-02",
            review_date="2026-07-03",
            score_return=0.02,
            bucketed_return=0.03,
            advancer_count=3,
        )
        with connect(self.settings) as connection:
            connection.execute(
                "DELETE FROM strategy_pilot_sessions WHERE signal_snapshot_id = ?",
                (missing_snapshot_id,),
            )

        evidence = load_strategy_evidence(self.settings, window=5)

        self.assertEqual(evidence["comparison"]["status"], "partial")
        self.assertEqual(evidence["comparison"]["completePairedSessions"], 1)
        self.assertEqual(evidence["comparison"]["unpairedSessions"], 1)
        self.assertEqual(len(evidence["comparison"]["sessions"]), 2)

    def test_strategy_evidence_rejects_unsupported_windows(self) -> None:
        with self.assertRaisesRegex(RoutineRequestError, "5, 10, 20, or all"):
            load_strategy_evidence(self.settings, window=7)

    def test_strategy_playback_uses_review_owned_rows_and_exact_snapshot(self) -> None:
        snapshot_id, review_id = self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.05,
            bucketed_return=0.02,
            advancer_count=2,
        )
        with connect(self.settings) as connection:
            connection.execute(
                """
                UPDATE review_runs
                SET strategy_version = 'bucketed-default-v1:bucketed',
                    momentum_weight = 0.2, volume_weight = 0.8,
                    weight_date = '2026-07-02'
                WHERE id = ?
                """,
                (review_id,),
            )
            connection.execute(
                """
                INSERT INTO weights (date, kap_weight, momentum_weight, volume_weight)
                VALUES ('2026-07-01', 0, 0.7, 0.3)
                """
            )
            connection.executemany(
                """
                INSERT INTO review_pick_results (
                    review_run_id, ticker, score, open_price, close_price, return_pct, won
                ) VALUES (?, ?, ?, 10, ?, ?, ?)
                """,
                [
                    (review_id, f"C{snapshot_id}2", 0.98, 10.5, 0.05, 1),
                    (review_id, f"C{snapshot_id}4", 0.96, 9.8, -0.02, 0),
                ],
            )
            connection.executemany(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, selection_bucket
                ) VALUES (?, '2026-07-01', ?, ?, 0, 0.7, 0.6, 'high', 'intraday', ?)
                """,
                [
                    (snapshot_id, f"C{snapshot_id}2", 0.98, "core_momentum"),
                    (snapshot_id, f"C{snapshot_id}4", 0.96, "core_momentum"),
                ],
            )
            later_snapshot_id = connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
                VALUES ('2026-07-01', 'repair', 'repair')
                """
            ).lastrowid
            connection.execute(
                """
                INSERT INTO stocks (snapshot_id, ticker, date, open_price, close_price, volume)
                VALUES (?, 'LATER', '2026-07-01', 10, 20, 1000)
                """,
                (later_snapshot_id,),
            )
            connection.execute(
                """
                INSERT INTO candidate_outcomes (
                    review_run_id, signal_date, review_date, ticker, candidate_rank,
                    score, momentum, volume, technical, fundamental, quality,
                    setup_penalty, selected_score_ranked, selected_bucketed,
                    bucketed_bucket, return_pct, won
                ) VALUES (?, '2026-07-01', '2026-07-02', 'UNRELATED', 99,
                    0.1, 0, 0, 0, 0, 0, 0, 0, 0, NULL, 0, 0)
                """,
                (review_id,),
            )

        playback = load_strategy_playback(self.settings, review_id)

        assert playback is not None
        self.assertEqual(playback["signal"]["snapshotId"], snapshot_id)
        self.assertEqual(playback["signal"]["source"], "daily_csv")
        self.assertEqual(playback["signal"]["universeCount"], 4)
        self.assertEqual(playback["signal"]["advancerRatio"], 0.5)
        self.assertEqual(playback["strategy"]["selectedStrategy"], "bucketed")
        self.assertEqual(playback["strategy"]["weightsStatus"], "available")
        self.assertEqual(playback["strategy"]["momentumWeight"], 0.7)
        self.assertEqual(playback["strategy"]["volumeWeight"], 0.3)
        self.assertEqual(playback["strategy"]["weightDate"], "2026-07-01")
        self.assertEqual(playback["basket"]["attributionStatus"], "available")
        self.assertEqual(
            [row["candidateRank"] for row in playback["basket"]["picks"]],
            [2, 4],
        )
        self.assertEqual(playback["basket"]["picks"][0]["selectionBucket"], "core_momentum")
        self.assertEqual(playback["pilotComparison"]["status"], "available")
        self.assertEqual(len(playback["pilotComparison"]["arms"]), 2)

    def test_strategy_playback_marks_incomplete_pilot_arms_partial(self) -> None:
        _, review_id = self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
            complete=False,
        )

        playback = load_strategy_playback(self.settings, review_id)

        assert playback is not None
        self.assertEqual(playback["pilotComparison"]["status"], "partial")
        self.assertEqual(len(playback["pilotComparison"]["arms"]), 2)

    def test_strategy_playback_marks_missing_pilot_arm_partial(self) -> None:
        snapshot_id, review_id = self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.01,
            bucketed_return=0.02,
            advancer_count=2,
        )
        with connect(self.settings) as connection:
            connection.execute(
                """
                DELETE FROM strategy_pilot_sessions
                WHERE signal_snapshot_id = ? AND strategy = 'bucketed'
                """,
                (snapshot_id,),
            )

        playback = load_strategy_playback(self.settings, review_id)

        assert playback is not None
        self.assertEqual(playback["pilotComparison"]["status"], "partial")
        self.assertEqual(len(playback["pilotComparison"]["arms"]), 1)

    def test_strategy_playback_preserves_legacy_unavailable_states(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            review_id = int(
                connection.execute(
                    """
                    INSERT INTO review_runs (
                        as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                        momentum_weight, volume_weight
                    ) VALUES ('2026-06-01', '2026-06-02', 0, 0, 1, 0, 0.6, 0.4)
                    """
                ).lastrowid
            )
            connection.execute(
                """
                INSERT INTO review_pick_results (
                    review_run_id, ticker, score, open_price, close_price, return_pct, won
                ) VALUES (?, 'LEGACY', 0.5, 10, 9, -0.1, 0)
                """,
                (review_id,),
            )

        playback = load_strategy_playback(self.settings, review_id)

        assert playback is not None
        self.assertEqual(playback["signal"]["status"], "unavailable")
        self.assertEqual(playback["basket"]["status"], "available")
        self.assertEqual(playback["basket"]["attributionStatus"], "unavailable")
        self.assertIsNone(playback["basket"]["picks"][0]["signals"])
        self.assertEqual(playback["strategy"]["weightsStatus"], "unavailable")
        self.assertIsNone(playback["strategy"]["momentumWeight"])
        self.assertIsNone(playback["strategy"]["volumeWeight"])
        self.assertIsNone(load_strategy_playback(self.settings, 999))

    def test_latest_picks_uses_newest_snapshot_and_persisted_portfolio(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            older_id = connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, imported_at, source_label, source_dir)
                VALUES ('2026-07-17', '2026-07-17 16:00:00', 'daily_csv', 'data')
                """
            ).lastrowid
            latest_id = connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, imported_at, source_label, source_dir)
                VALUES ('2026-07-22', '2026-07-22 16:10:04', 'daily_csv', 'data')
                """
            ).lastrowid
            connection.execute(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, selection_bucket
                ) VALUES (?, '2026-07-17', 'OLD', 1.1, 0, 1, 1, 'high', 'intraday', 'score_ranked')
                """,
                (older_id,),
            )
            connection.executemany(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, selection_bucket
                ) VALUES (?, '2026-07-22', ?, ?, 0, ?, ?, 'high', 'intraday', 'score_ranked')
                """,
                [
                    (latest_id, "NEW2", 0.9, 0.8, 0.7),
                    (latest_id, "NEW1", 1.0, 0.9, 0.8),
                ],
            )

        dashboard = load_latest_picks(self.settings)

        self.assertIsNotNone(dashboard)
        assert dashboard is not None
        self.assertEqual(dashboard["snapshot"]["id"], latest_id)
        self.assertEqual(dashboard["signalDate"], "2026-07-22")
        self.assertEqual(dashboard["tradeDate"], "2026-07-23")
        self.assertEqual([pick["ticker"] for pick in dashboard["picks"]], ["NEW1", "NEW2"])

    def test_latest_picks_ignores_newer_price_only_snapshot(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            picks_snapshot_id = connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, imported_at, source_label, source_dir)
                VALUES ('2026-07-22', '2026-07-22 16:10:04', 'daily_csv', 'data')
                """
            ).lastrowid
            connection.execute(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, selection_bucket
                ) VALUES (?, '2026-07-22', 'PICK', 1.0, 0, 0.9, 0.8,
                    'high', 'intraday', 'score_ranked')
                """,
                (picks_snapshot_id,),
            )
            repair_snapshot_id = connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, imported_at, source_label, source_dir)
                VALUES ('2026-07-21', '2026-07-23 10:00:00', 'yahoo_history_browser', 'repair.json')
                """
            ).lastrowid
            connection.execute(
                """
                INSERT INTO stocks (
                    snapshot_id, ticker, date, open_price, close_price, volume
                ) VALUES (?, 'PICK', '2026-07-21', 10, 11, 1000)
                """,
                (repair_snapshot_id,),
            )

        dashboard = load_latest_picks(self.settings)

        self.assertIsNotNone(dashboard)
        assert dashboard is not None
        self.assertEqual(dashboard["snapshot"]["id"], picks_snapshot_id)
        self.assertEqual([pick["ticker"] for pick in dashboard["picks"]], ["PICK"])

    NOT_CAPTURED_SIGNAL_WINDOW = {
        "status": "not_captured",
        "windowBars": None,
        "windowStart": None,
        "windowEnd": None,
        "missingSessions": [],
        "nonSessionDates": [],
        "affectedComponents": [],
    }

    def publish_signal_window_basket(self, signal_date: date, prior_dates: list[str]) -> int:
        """Publish one pick with coverage assessed from ``prior_dates``.

        Only the signal-date snapshot exists in snapshot_runs, so recomputing
        the window on read would describe a one-bar contiguous window, not the
        stored one.
        """
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, signal_date, "daily_csv", "data")
        coverage = assess_signal_window(
            signal_date,
            [signal_date, *(date.fromisoformat(day) for day in prior_dates)],
        )
        replace_picks_for_date(
            self.settings,
            [
                PickRow(
                    date=signal_date,
                    ticker="PICK",
                    score=1.0,
                    momentum=0.9,
                    volume=0.8,
                    risk="high",
                )
            ],
            signal_date,
            snapshot_id=snapshot_id,
            signal_window=coverage,
        )
        return snapshot_id

    def test_latest_picks_reads_the_stored_signal_window(self) -> None:
        snapshot_id = self.publish_signal_window_basket(
            date(2026, 11, 18),
            ["2026-11-17", "2026-11-13", "2026-11-12", "2026-11-11", "2026-11-10"],
        )

        dashboard = load_latest_picks(self.settings)

        assert dashboard is not None
        self.assertEqual(dashboard["snapshot"]["id"], snapshot_id)
        self.assertEqual(
            dashboard["signalWindow"],
            {
                "status": "gap",
                "windowBars": 6,
                "windowStart": "2026-11-10",
                "windowEnd": "2026-11-18",
                "missingSessions": ["2026-11-16"],
                "nonSessionDates": [],
                "affectedComponents": ["momentum", "volume", "fade_then_rechase"],
            },
        )

    def test_latest_picks_without_a_stored_signal_window_is_not_captured(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            snapshot_id = connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, imported_at, source_label, source_dir)
                VALUES ('2026-07-22', '2026-07-22 16:10:04', 'daily_csv', 'data')
                """
            ).lastrowid
            connection.execute(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, selection_bucket
                ) VALUES (?, '2026-07-22', 'PICK', 1.0, 0, 0.9, 0.8,
                    'high', 'intraday', 'score_ranked')
                """,
                (snapshot_id,),
            )

        dashboard = load_latest_picks(self.settings)

        assert dashboard is not None
        self.assertEqual(dashboard["signalWindow"], self.NOT_CAPTURED_SIGNAL_WINDOW)
        with connect(self.settings) as connection:
            stored = connection.execute("SELECT COUNT(*) FROM signal_window_coverage").fetchone()[0]
        self.assertEqual(stored, 0)

    def test_strategy_playback_reads_the_stored_signal_window(self) -> None:
        # Publication records the coverage first; the review then pins the
        # snapshot, after which the coverage can no longer be rewritten.
        snapshot_id = self.publish_signal_window_basket(
            date(2026, 11, 12),
            ["2026-11-11", "2026-11-10", "2026-11-07", "2026-11-06", "2026-11-02"],
        )
        with connect(self.settings) as connection:
            review_id = int(
                connection.execute(
                    """
                    INSERT INTO review_runs (
                        as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                        momentum_weight, volume_weight, signal_snapshot_id
                    ) VALUES ('2026-11-12', '2026-11-13', 0.05, 1, 1, 1, 0.6, 0.4, ?)
                    """,
                    (snapshot_id,),
                ).lastrowid
            )

        playback = load_strategy_playback(self.settings, review_id)

        assert playback is not None
        self.assertEqual(
            playback["signal"]["signalWindow"],
            {
                "status": "gap",
                "windowBars": 6,
                "windowStart": "2026-11-02",
                "windowEnd": "2026-11-12",
                "missingSessions": ["2026-11-03", "2026-11-04", "2026-11-05", "2026-11-09"],
                "nonSessionDates": ["2026-11-07"],
                "affectedComponents": ["momentum", "volume", "fade_then_rechase"],
            },
        )

    def test_strategy_playback_without_a_stored_signal_window_is_not_captured(self) -> None:
        _, review_id = self.seed_strategy_evidence_session(
            signal_date="2026-07-01",
            review_date="2026-07-02",
            score_return=0.05,
            bucketed_return=0.02,
            advancer_count=2,
        )
        with connect(self.settings) as connection:
            legacy_review_id = int(
                connection.execute(
                    """
                    INSERT INTO review_runs (
                        as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                        momentum_weight, volume_weight
                    ) VALUES ('2026-06-01', '2026-06-02', 0, 0, 1, 0, 0.6, 0.4)
                    """
                ).lastrowid
            )

        captured_absent = load_strategy_playback(self.settings, review_id)
        legacy = load_strategy_playback(self.settings, legacy_review_id)

        assert captured_absent is not None and legacy is not None
        self.assertEqual(captured_absent["signal"]["signalWindow"], self.NOT_CAPTURED_SIGNAL_WINDOW)
        self.assertIsNone(legacy["signal"]["snapshotId"])
        self.assertEqual(legacy["signal"]["signalWindow"], self.NOT_CAPTURED_SIGNAL_WINDOW)

    def test_http_routes_serve_the_stored_signal_window(self) -> None:
        snapshot_id = self.publish_signal_window_basket(
            date(2026, 11, 18),
            ["2026-11-17", "2026-11-13", "2026-11-12", "2026-11-11", "2026-11-10"],
        )
        with connect(self.settings) as connection:
            review_id = int(
                connection.execute(
                    """
                    INSERT INTO review_runs (
                        as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                        momentum_weight, volume_weight, signal_snapshot_id
                    ) VALUES ('2026-11-18', '2026-11-19', 0.05, 1, 1, 1, 0.6, 0.4, ?)
                    """,
                    (snapshot_id,),
                ).lastrowid
            )

        server = RoutineApiServer(("127.0.0.1", 0), self.settings, self.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_port)
            with urlopen(f"http://127.0.0.1:{port}/api/picks/latest", timeout=5) as response:
                picks = json.load(response)
            with urlopen(f"http://127.0.0.1:{port}/api/strategy-playback/{review_id}", timeout=5) as response:
                playback = json.load(response)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(picks["dashboard"]["signalWindow"]["status"], "gap")
        self.assertEqual(picks["dashboard"]["signalWindow"]["missingSessions"], ["2026-11-16"])
        self.assertEqual(playback["playback"]["signal"]["signalWindow"], picks["dashboard"]["signalWindow"])

    def test_server_initializes_once_and_read_endpoints_never_migrate(self) -> None:
        # init_db runs when the server starts, never per request (#53).
        paths = (
            "/api/health",
            "/api/picks/latest",
            "/api/reviews/latest",
            "/api/reviews/history",
            "/api/reviews/1",
            "/api/strategy-evidence?window=5",
            "/api/strategy-playback/1",
            "/api/snapshots/history",
            "/api/snapshots/1",
            "/api/coverage?date=2026-07-22",
            "/api/llm-pilot",
            "/api/llm-pilot/runs/1",
            "/api/routine/preview",
        )
        with (
            patch("stock_expert.web_api.init_db", wraps=init_db) as server_init,
            patch(
                "stock_expert.database._apply_versioned_migrations",
                wraps=database._apply_versioned_migrations,
            ) as migrations,
        ):
            server = RoutineApiServer(("127.0.0.1", 0), self.settings, self.data_dir)
            server_init.assert_called_once_with(self.settings)
            self.assertEqual(migrations.call_count, 1)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            statuses = {}
            try:
                port = int(server.server_port)
                for path in paths:
                    try:
                        with urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                            statuses[path] = response.status
                    except HTTPError as exc:
                        statuses[path] = exc.code
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
            self.assertEqual(server_init.call_count, 1)
            self.assertEqual(migrations.call_count, 1)
        self.assertEqual(statuses["/api/health"], 200)
        self.assertNotIn(500, statuses.values(), statuses)

    def test_http_health_and_latest_picks_use_real_sqlite_fixture(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            picks_snapshot_id = connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, imported_at, source_label, source_dir)
                VALUES ('2026-07-22', '2026-07-22 16:10:04', 'daily_csv', 'data')
                """
            ).lastrowid
            connection.execute(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, selection_bucket
                ) VALUES (?, '2026-07-22', 'PICK', 1.0, 0, 0.9, 0.8,
                    'high', 'intraday', 'score_ranked')
                """,
                (picks_snapshot_id,),
            )
            connection.execute(
                """
                INSERT INTO snapshot_runs (snapshot_date, imported_at, source_label, source_dir)
                VALUES ('2026-07-21', '2026-07-23 10:00:00',
                    'yahoo_history_browser', 'repair.json')
                """
            )
            playback_review_id = int(
                connection.execute(
                    """
                    INSERT INTO review_runs (
                        as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                        momentum_weight, volume_weight, signal_snapshot_id
                    ) VALUES ('2026-07-22', '2026-07-23', 0.05, 1, 1, 1, 0.6, 0.4, ?)
                    """,
                    (picks_snapshot_id,),
                ).lastrowid
            )
            connection.execute(
                """
                INSERT INTO review_pick_results (
                    review_run_id, ticker, score, open_price, close_price, return_pct, won
                ) VALUES (?, 'PICK', 1, 10, 10.5, 0.05, 1)
                """,
                (playback_review_id,),
            )

        server = RoutineApiServer(("127.0.0.1", 0), self.settings, self.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_port)
            with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as response:
                health = json.load(response)
            with urlopen(f"http://127.0.0.1:{port}/api/picks/latest", timeout=5) as response:
                picks = json.load(response)
            with urlopen(f"http://127.0.0.1:{port}/api/strategy-evidence?window=5", timeout=5) as response:
                strategy_evidence = json.load(response)
            with urlopen(f"http://127.0.0.1:{port}/api/strategy-playback/{playback_review_id}", timeout=5) as response:
                playback = json.load(response)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(health, {"ok": True, "apiPort": port})
        self.assertEqual(picks["dashboard"]["snapshot"]["id"], picks_snapshot_id)
        self.assertEqual([item["ticker"] for item in picks["dashboard"]["picks"]], ["PICK"])
        self.assertEqual(strategy_evidence["evidence"]["status"], "available")
        self.assertEqual(strategy_evidence["evidence"]["window"]["requested"], "5")
        self.assertEqual(playback["playback"]["review"]["id"], playback_review_id)
        self.assertEqual(playback["playback"]["basket"]["picks"][0]["ticker"], "PICK")

    def test_latest_review_returns_newest_persisted_run_and_outcomes(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            older_id = connection.execute(
                """
                INSERT INTO review_runs (
                    as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                    momentum_weight, volume_weight
                ) VALUES ('2026-07-17', '2026-07-20', 0.01, 0.2, 5, 1, 0.6, 0.4)
                """
            ).lastrowid
            latest_id = connection.execute(
                """
                INSERT INTO review_runs (
                    as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                    momentum_weight, volume_weight
                ) VALUES ('2026-07-14', '2026-07-16', -0.02, 0.0, 2, 0, 0.6, 0.4)
                """
            ).lastrowid
            connection.executemany(
                """
                INSERT INTO review_pick_results (
                    review_run_id, ticker, score, open_price, close_price, return_pct, won
                ) VALUES (?, ?, ?, 10.0, 9.8, ?, 0)
                """,
                [(latest_id, "LOW", 0.5, -0.02), (latest_id, "HIGH", 0.9, -0.01)],
            )

        review = load_latest_review(self.settings)

        self.assertIsNotNone(review)
        assert review is not None
        self.assertNotEqual(review["id"], older_id)
        self.assertEqual(review["id"], latest_id)
        self.assertEqual(review["signalDate"], "2026-07-14")
        self.assertEqual(review["reviewDate"], "2026-07-16")
        self.assertEqual(review["minimumWinReturn"], 0.04)
        self.assertEqual([outcome["ticker"] for outcome in review["outcomes"]], ["HIGH", "LOW"])
        self.assertEqual(review["missedMoversStatus"], "not_captured")
        self.assertEqual(review["missedMovers"], [])

        history = load_review_history(self.settings)
        self.assertEqual([item["id"] for item in history], [latest_id, older_id])
        self.assertEqual(history[0]["wins"], 0)
        self.assertEqual(history[0]["pickCount"], 2)
        self.assertNotIn("outcomes", history[0])

        selected = load_review_by_id(self.settings, int(older_id))
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected["signalDate"], "2026-07-17")
        self.assertEqual(selected["outcomes"], [])
        self.assertEqual(selected["missedMoversStatus"], "not_captured")
        self.assertIsNone(load_review_by_id(self.settings, 999))

    def test_review_detail_serializes_captured_missed_mover_evidence(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            review_id = connection.execute(
                """
                INSERT INTO review_runs (
                    as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                    momentum_weight, volume_weight, missed_movers_captured
                ) VALUES ('2026-07-22', '2026-07-23', 0.01, 0.2, 5, 1, 0.6, 0.4, 1)
                """
            ).lastrowid
            connection.execute(
                """
                INSERT INTO review_missed_mover_results (
                    review_run_id, mover_order, ticker, classification, reason,
                    close_change_return, data_status, candidate_rank, selection_note,
                    selection_bucket, momentum, volume, technical, fundamental,
                    quality, setup_penalty, ma_trend, liquidity, total_boost,
                    net_adjustment
                ) VALUES (
                    ?, 1, 'MISSED', 'actionable', 'not_selected_by_score', 0.08,
                    'ranked_candidate', 6, 'below_top_pick_cutoff', 'score_ranked',
                    0.7, 0.6, 0.04, 0.01, 0.02, 0.03, 1.0, 0.9, 0.07, 0.04
                )
                """,
                (review_id,),
            )

        review = load_review_by_id(self.settings, int(review_id))

        assert review is not None
        self.assertEqual(review["missedMoversStatus"], "captured")
        self.assertEqual(len(review["missedMovers"]), 1)
        mover = review["missedMovers"][0]
        self.assertEqual(mover["ticker"], "MISSED")
        self.assertEqual(mover["classification"], "actionable")
        self.assertEqual(mover["returnPct"], 0.08)
        self.assertEqual(mover["attribution"]["candidateRank"], 6)
        self.assertEqual(mover["attribution"]["signals"]["setupPenalty"], 0.03)
        self.assertEqual(mover["attribution"]["adjustments"]["netAdjustment"], 0.04)

    def test_review_detail_distinguishes_captured_empty_evidence(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as connection:
            review_id = connection.execute(
                """
                INSERT INTO review_runs (
                    as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                    momentum_weight, volume_weight, missed_movers_captured
                ) VALUES ('2026-07-22', '2026-07-23', 0.01, 0.2, 5, 1, 0.6, 0.4, 1)
                """
            ).lastrowid

        review = load_review_by_id(self.settings, int(review_id))

        assert review is not None
        self.assertEqual(review["missedMoversStatus"], "captured")
        self.assertEqual(review["missedMovers"], [])

    def test_preview_resolves_recurring_holiday_to_previous_session(self) -> None:
        self.write_inputs()

        preview = build_routine_preview(
            self.settings,
            "2026-07-15",
            today=date(2026, 7, 18),
        )

        self.assertEqual(preview["resolvedSignalDate"], "2026-07-14")
        self.assertEqual(preview["targetTradeDate"], "2026-07-16")
        self.assertFalse(preview["requestedWasTradingSession"])
        self.assertTrue(preview["ready"])
        self.assertIn("not an open trading session", preview["warnings"][0])

    def test_preview_resolves_republic_day_to_half_day_eve(self) -> None:
        self.write_inputs(modified=date(2026, 10, 28))

        preview = build_routine_preview(
            self.settings,
            "2026-10-29",
            today=date(2026, 10, 30),
        )

        self.assertEqual(preview["resolvedSignalDate"], "2026-10-28")
        self.assertEqual(preview["targetTradeDate"], "2026-10-30")
        self.assertFalse(preview["requestedWasTradingSession"])
        self.assertTrue(preview["ready"])
        self.assertEqual(preview["marketContext"]["selection_policy"], "reduced_liquidity")

    def test_preview_warns_when_calendar_year_is_not_confirmed(self) -> None:
        self.write_inputs(modified=date(2027, 12, 31))

        year_end = build_routine_preview(
            self.settings,
            "2027-12-31",
            today=date(2028, 1, 2),
        )
        unconfirmed = build_routine_preview(
            self.settings,
            "2028-03-03",
            today=date(2028, 3, 3),
        )
        confirmed = build_routine_preview(
            self.settings,
            "2026-07-14",
            today=date(2026, 7, 18),
        )

        self.assertEqual(year_end["targetTradeDate"], "2028-01-03")
        for preview in (year_end, unconfirmed):
            calendar_warnings = [
                warning for warning in preview["warnings"] if "No confirmed variable-date BIST holidays" in warning
            ]
            self.assertEqual(len(calendar_warnings), 1)
            self.assertIn("2028", calendar_warnings[0])
        self.assertFalse(
            any("No confirmed variable-date BIST holidays" in warning for warning in confirmed["warnings"])
        )

    def write_fiyat_zaman(self, values: list[str], modified: date = date(2026, 7, 14)) -> None:
        timestamp = datetime(modified.year, modified.month, modified.day, 18, 0).timestamp()
        path = self.data_dir / "fiyat.csv"
        lines = ['"İsim","Son","Zaman"'] + [f'"Co {index}","1,00","{value}"' for index, value in enumerate(values)]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        os.utime(path, (timestamp, timestamp))

    def test_preview_reports_matching_market_date_and_stale_rows(self) -> None:
        self.write_inputs()
        self.write_fiyat_zaman(["14/07", "14/07", "14/07", "10/07"])

        preview = build_routine_preview(self.settings, "2026-07-14", today=date(2026, 7, 14))

        self.assertTrue(preview["ready"])
        self.assertEqual(preview["marketDate"]["status"], "match")
        self.assertEqual(preview["marketDate"]["date"], "2026-07-14")
        self.assertEqual(preview["marketDate"]["staleRowCount"], 1)
        self.assertNotIn("blockingIssue", preview["marketDate"])
        self.assertTrue(any("1 fiyat.csv rows last traded before 2026-07-14" in w for w in preview["warnings"]))
        self.assertFalse(any("unverified" in w for w in preview["warnings"]))

    def test_preview_blocks_a_market_date_mismatch(self) -> None:
        self.write_inputs(modified=date(2026, 7, 15))
        self.write_fiyat_zaman(["15/07", "15/07", "14/07"], modified=date(2026, 7, 15))

        preview = build_routine_preview(self.settings, "2026-07-14", today=date(2026, 7, 15))

        self.assertFalse(preview["ready"])
        self.assertEqual(preview["marketDate"]["status"], "mismatch")
        self.assertEqual(preview["marketDate"]["date"], "2026-07-15")
        self.assertTrue(any("market date at 2026-07-15" in issue for issue in preview["blockingIssues"]))
        # Nothing is excluded when the run is blocked.
        self.assertFalse(any("last traded before" in w for w in preview["warnings"]))

    def test_preview_blocks_an_unreadable_fiyat_csv(self) -> None:
        self.write_inputs()
        (self.data_dir / "fiyat.csv").write_bytes(b"\xff\xfe\x00bad")

        preview = build_routine_preview(self.settings, "2026-07-14", today=date(2026, 7, 14))

        self.assertFalse(preview["ready"])
        self.assertEqual(preview["marketDate"]["status"], "unreadable")
        self.assertTrue(any("could not be read" in issue for issue in preview["blockingIssues"]))

    def test_preview_without_zaman_warns_that_the_market_date_is_unverified(self) -> None:
        self.write_inputs()

        preview = build_routine_preview(self.settings, "2026-07-14", today=date(2026, 7, 14))

        self.assertTrue(preview["ready"])
        self.assertEqual(preview["marketDate"]["status"], "unavailable")
        self.assertIsNone(preview["marketDate"]["date"])
        self.assertTrue(any("unverified" in w for w in preview["warnings"]))

    def test_preview_token_changes_with_the_market_date(self) -> None:
        self.write_inputs()
        self.write_fiyat_zaman(["14/07", "14/07"])
        first = build_routine_preview(self.settings, "2026-07-14", today=date(2026, 7, 14))
        self.write_fiyat_zaman(["14/07", "10/07"])
        second = build_routine_preview(self.settings, "2026-07-14", today=date(2026, 7, 14))

        self.assertNotEqual(first["confirmationToken"], second["confirmationToken"])

    def test_preview_blocks_missing_and_stale_inputs(self) -> None:
        self.write_inputs(modified=date(2026, 7, 13))
        (self.data_dir / "temel.csv").unlink()

        preview = build_routine_preview(
            self.settings,
            "2026-07-14",
            today=date(2026, 7, 18),
        )

        self.assertFalse(preview["ready"])
        self.assertEqual(
            {item["status"] for item in preview["files"]},
            {"stale", "missing"},
        )
        self.assertTrue(any("Missing required input" in issue for issue in preview["blockingIssues"]))

    def test_preview_blocks_future_signal_date(self) -> None:
        self.write_inputs(modified=date(2026, 7, 20))

        preview = build_routine_preview(
            self.settings,
            "2026-07-20",
            today=date(2026, 7, 18),
        )

        self.assertFalse(preview["ready"])
        self.assertIn("Future signal dates cannot be run.", preview["blockingIssues"])

    def seed_review_run(self, signal_date: str, review_date: str) -> int:
        init_db(self.settings)
        with connect(self.settings) as connection:
            return int(
                connection.execute(
                    """
                    INSERT INTO review_runs (
                        as_of_date, review_date, avg_return, win_rate, pick_count,
                        wins, momentum_weight, volume_weight
                    ) VALUES (?, ?, 0.01, 0.2, 5, 1, 0.6, 0.4)
                    """,
                    (signal_date, review_date),
                ).lastrowid
            )

    def test_preview_blocks_a_review_that_conflicts_with_persisted_evidence(self) -> None:
        self.write_inputs(modified=date(2026, 4, 24))
        review_id = self.seed_review_run("2026-04-23", "2026-04-24")

        preview = build_routine_preview(
            self.settings,
            "2026-04-24",
            today=date(2026, 4, 24),
        )

        self.assertFalse(preview["ready"])
        self.assertEqual(preview["resolvedSignalDate"], "2026-04-24")
        conflict_issues = [issue for issue in preview["blockingIssues"] if "Refusing to persist review" in issue]
        self.assertEqual(len(conflict_issues), 1)
        self.assertIn("2026-04-22 -> 2026-04-24", conflict_issues[0])
        self.assertIn(f"existing review {review_id} (2026-04-23 -> 2026-04-24)", conflict_issues[0])
        # The Data & Runs operator has no terminal: no CLI hint, a pointer to
        # the Reviews view instead.
        self.assertTrue(conflict_issues[0].isascii())
        self.assertNotIn("--dry-run", conflict_issues[0])
        self.assertNotIn("review --date", conflict_issues[0])
        self.assertTrue(
            conflict_issues[0].endswith(
                "This routine would persist the prior-session review whose review date is the resolved "
                "signal date 2026-04-24; inspect the existing review under Reviews."
            )
        )
        self.assertTrue(all(item["status"] == "ready" for item in preview["files"]))

        def unexpected_runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("a blocked preview must not start the routine")

        with self.assertRaisesRegex(RoutineRequestError, "not ready"):
            execute_routine(
                self.settings,
                "2026-04-24",
                preview["confirmationToken"],
                True,
                today=date(2026, 4, 24),
                runner=unexpected_runner,
            )

    def test_preview_without_conflicting_evidence_is_unchanged(self) -> None:
        self.write_inputs()
        baseline = build_routine_preview(
            self.settings,
            "2026-07-14",
            today=date(2026, 7, 18),
        )
        self.seed_review_run("2026-07-13", "2026-07-14")
        self.seed_review_run("2026-07-10", "2026-07-13")

        preview = build_routine_preview(
            self.settings,
            "2026-07-14",
            today=date(2026, 7, 18),
        )

        self.assertTrue(preview["ready"])
        self.assertEqual(preview["blockingIssues"], [])
        self.assertEqual(preview, baseline)

    def test_execute_requires_current_confirmation_token(self) -> None:
        self.write_inputs()
        preview = build_routine_preview(
            self.settings,
            "2026-07-14",
            today=date(2026, 7, 18),
        )
        (self.data_dir / "fiyat.csv").write_text("changed\ncontent\n", encoding="utf-8")

        with self.assertRaisesRegex(RoutineRequestError, "preview is stale"):
            execute_routine(
                self.settings,
                "2026-07-14",
                preview["confirmationToken"],
                True,
                today=date(2026, 7, 18),
            )

    def test_execute_reports_persisted_snapshot_and_pick_count(self) -> None:
        self.write_inputs()
        preview = build_routine_preview(
            self.settings,
            "2026-07-14",
            today=date(2026, 7, 18),
        )

        def fake_runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            init_db(self.settings)
            with connect(self.settings) as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir)
                    VALUES ('2026-07-14', 'daily_csv', 'data')
                    """
                )
                snapshot_id = int(cursor.lastrowid)
                connection.execute(
                    """
                    INSERT INTO picks (
                        snapshot_id, date, ticker, score, kap, momentum, volume,
                        risk, horizon, selection_bucket
                    ) VALUES (?, '2026-07-14', 'TEST', 1.0, 0.0, 0.6, 0.4, 'low', 'intraday', 'score_ranked')
                    """,
                    (snapshot_id,),
                )
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="routine ok", stderr="")

        result = execute_routine(
            self.settings,
            "2026-07-14",
            preview["confirmationToken"],
            True,
            today=date(2026, 7, 18),
            runner=fake_runner,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshotId"], 1)
        self.assertEqual(result["pickCount"], 1)
        self.assertIsNone(result["reviewRunId"])
        self.assertEqual(result["targetTradeDate"], "2026-07-16")

    def test_execute_reports_process_start_failure(self) -> None:
        self.write_inputs()
        preview = build_routine_preview(
            self.settings,
            "2026-07-14",
            today=date(2026, 7, 18),
        )

        def failing_runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise OSError("python unavailable")

        with self.assertRaisesRegex(RoutineRequestError, "could not be started"):
            execute_routine(
                self.settings,
                "2026-07-14",
                preview["confirmationToken"],
                True,
                today=date(2026, 7, 18),
                runner=failing_runner,
            )

    def _insert_captured_snapshot(
        self,
        *,
        snapshot_date: str,
        imported_at: str,
        rows_read: int,
        distinct_tickers: int,
        skipped_unmapped_count: int,
        skipped_malformed_count: int,
        ticker_coverage: float,
        unmapped_names: list[str],
        source_files: list[str] | None = None,
    ) -> int:
        init_db(self.settings)
        files = source_files or ["fiyat.csv", "performans.csv"]
        with connect(self.settings) as connection:
            snapshot_id = int(
                connection.execute(
                    """
                    INSERT INTO snapshot_runs (
                        snapshot_date, imported_at, source_label, source_dir,
                        provenance_captured, rows_read, distinct_tickers, mapped_count,
                        skipped_non_equity_count, skipped_unmapped_count,
                        skipped_malformed_count, ticker_coverage, decimal_separator,
                        price_basis, source_files_json
                    ) VALUES (?, ?, 'daily_csv', 'data', 1, ?, ?, ?, 0, ?, ?, ?,
                        'comma', 'previous_close_to_latest', ?)
                    """,
                    (
                        snapshot_date,
                        imported_at,
                        rows_read,
                        distinct_tickers,
                        distinct_tickers,
                        skipped_unmapped_count,
                        skipped_malformed_count,
                        ticker_coverage,
                        json.dumps(files),
                    ),
                ).lastrowid
            )
            for failure_order, company_name in enumerate(unmapped_names):
                connection.execute(
                    """
                    INSERT INTO snapshot_mapping_failures
                        (snapshot_id, failure_order, company_name)
                    VALUES (?, ?, ?)
                    """,
                    (snapshot_id, failure_order, company_name),
                )
        return snapshot_id

    def test_snapshot_detail_compares_captured_metrics_and_labels_regressions(self) -> None:
        prior_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-20",
            imported_at="2026-04-20 18:00:00",
            rows_read=652,
            distinct_tickers=652,
            skipped_unmapped_count=1,
            skipped_malformed_count=0,
            ticker_coverage=0.95,
            unmapped_names=["Old Unmapped"],
        )
        current_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-21",
            imported_at="2026-04-21 18:00:00",
            rows_read=640,
            distinct_tickers=640,
            skipped_unmapped_count=3,
            skipped_malformed_count=0,
            ticker_coverage=0.91,
            unmapped_names=["Alpha", "Beta", "Gamma"],
        )

        detail = load_snapshot_detail(self.settings, current_id)

        self.assertEqual(detail["id"], current_id)
        self.assertEqual(detail["provenanceStatus"], "captured")
        self.assertEqual(detail["mappingFailures"], ["Alpha", "Beta", "Gamma"])
        self.assertEqual(detail["decimalSeparator"], "comma")
        self.assertEqual(detail["priceBasis"], "previous_close_to_latest")
        self.assertEqual(detail["sourceFiles"], ["fiyat.csv", "performans.csv"])
        self.assertFalse(detail["unmappedTruncated"])
        comparison = detail["comparison"]
        self.assertEqual(comparison["status"], "available")
        self.assertEqual(comparison["priorSnapshotId"], prior_id)
        self.assertTrue(comparison["coverageRegression"])
        self.assertTrue(comparison["mappingFailureIncrease"])
        self.assertEqual(
            comparison["deltas"],
            {
                "tickerCoverage": -0.04,
                "rowsRead": -12,
                "distinctTickers": -12,
                "skippedUnmappedCount": 2,
                "skippedMalformedCount": 0,
            },
        )

    def test_snapshot_comparison_skips_opening_price_runs(self) -> None:
        captured = {
            "rows_read": 652,
            "distinct_tickers": 652,
            "skipped_unmapped_count": 0,
            "skipped_malformed_count": 0,
            "unmapped_names": [],
        }
        prior_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-20", imported_at="2026-04-20 18:00:00", ticker_coverage=0.95, **captured
        )
        yahoo_id = create_snapshot_run(self.settings, date(2026, 4, 20), "yahoo_ohlcv", "yahoo")
        current_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-21", imported_at="2026-04-21 18:00:00", ticker_coverage=0.40, **captured
        )

        comparison = load_snapshot_detail(self.settings, current_id)["comparison"]

        self.assertEqual(comparison["priorSnapshotId"], prior_id)
        self.assertTrue(comparison["coverageRegression"])
        # The Yahoo run stays listed.
        self.assertIn(yahoo_id, [item["id"] for item in load_snapshot_history(self.settings)])

    def test_create_snapshot_run_serializes_not_captured_null_metrics(self) -> None:
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 21), "test", "data")

        detail = load_snapshot_detail(self.settings, snapshot_id)
        history = load_snapshot_history(self.settings)

        self.assertEqual(detail["provenanceStatus"], "not_captured")
        self.assertIsNone(detail["rowsRead"])
        self.assertIsNone(detail["distinctTickers"])
        self.assertIsNone(detail["skippedUnmappedCount"])
        self.assertIsNone(detail["skippedMalformedCount"])
        self.assertIsNone(detail["tickerCoverage"])
        self.assertIsNone(detail["mappingFailures"])
        self.assertIsNone(detail["decimalSeparator"])
        self.assertIsNone(detail["priceBasis"])
        self.assertIsNone(detail["sourceFiles"])
        self.assertEqual(history[0]["id"], snapshot_id)
        self.assertEqual(history[0]["provenanceStatus"], "not_captured")
        self.assertIsNone(history[0]["rowsRead"])

    def _persist_market_date_snapshot(self, *, skipped_stale_count: int, market_date_override: bool) -> int:
        init_db(self.settings)
        return persist_daily_snapshot(
            self.settings,
            date(2026, 12, 11),
            "daily_csv",
            "data",
            [],
            [],
            quality={
                "rows_read": 10,
                "distinct_tickers": 10,
                "mapped_count": 10,
                "skipped_non_equity_count": 0,
                "skipped_unmapped_count": 0,
                "skipped_malformed_count": 0,
                "ticker_coverage": 1.0,
                "decimal_separator": "comma",
                "price_basis": "previous_close_to_latest",
                "source_files": ["fiyat.csv"],
                "unmapped_names": [],
                "market_date": "2026-12-10",
                "skipped_stale_count": skipped_stale_count,
                "market_date_override": market_date_override,
            },
        )

    def _assert_market_date_fields(
        self, snapshot_id: int, market_date: str | None, stale_count: int | None, override: bool | None
    ) -> None:
        history = {item["id"]: item for item in load_snapshot_history(self.settings)}
        for payload in (load_snapshot_detail(self.settings, snapshot_id), history[snapshot_id]):
            self.assertEqual(payload["marketDate"], market_date)
            self.assertEqual(payload["skippedStaleCount"], stale_count)
            self.assertIs(payload["marketDateOverride"], override)

    def test_snapshot_serializes_recorded_market_date_fields(self) -> None:
        snapshot_id = self._persist_market_date_snapshot(skipped_stale_count=3, market_date_override=True)

        self._assert_market_date_fields(snapshot_id, "2026-12-10", 3, True)

    def test_snapshot_keeps_recorded_zero_stale_count_and_false_override(self) -> None:
        snapshot_id = self._persist_market_date_snapshot(skipped_stale_count=0, market_date_override=False)

        self._assert_market_date_fields(snapshot_id, "2026-12-10", 0, False)

    def test_snapshot_without_market_date_fields_serializes_null(self) -> None:
        captured_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-21",
            imported_at="2026-04-21 18:00:00",
            rows_read=10,
            distinct_tickers=10,
            skipped_unmapped_count=0,
            skipped_malformed_count=0,
            ticker_coverage=1.0,
            unmapped_names=[],
        )
        not_captured_id = create_snapshot_run(self.settings, date(2026, 4, 22), "test", "data")

        for snapshot_id in (captured_id, not_captured_id):
            with self.subTest(snapshot_id=snapshot_id):
                self._assert_market_date_fields(snapshot_id, None, None, None)

    def test_first_snapshot_comparison_is_unavailable(self) -> None:
        snapshot_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-21",
            imported_at="2026-04-21 18:00:00",
            rows_read=640,
            distinct_tickers=640,
            skipped_unmapped_count=0,
            skipped_malformed_count=0,
            ticker_coverage=0.91,
            unmapped_names=[],
        )

        detail = load_snapshot_detail(self.settings, snapshot_id)

        self.assertEqual(detail["comparison"]["status"], "unavailable")
        self.assertIsNone(detail["comparison"]["priorSnapshotId"])
        self.assertIsNone(detail["comparison"]["deltas"])

    def test_snapshot_history_includes_pickless_imports_newest_first(self) -> None:
        older_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-20",
            imported_at="2026-04-20 18:00:00",
            rows_read=10,
            distinct_tickers=10,
            skipped_unmapped_count=0,
            skipped_malformed_count=0,
            ticker_coverage=1.0,
            unmapped_names=[],
        )
        newer_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-21",
            imported_at="2026-04-21 18:00:00",
            rows_read=11,
            distinct_tickers=11,
            skipped_unmapped_count=51,
            skipped_malformed_count=1,
            ticker_coverage=0.8,
            unmapped_names=[f"U{i}" for i in range(50)],
        )
        with connect(self.settings) as connection:
            connection.execute(
                """
                INSERT INTO picks (
                    snapshot_id, date, ticker, score, kap, momentum, volume,
                    risk, horizon, selection_bucket
                ) VALUES (?, '2026-04-20', 'PICK', 1.0, 0, 0.9, 0.8,
                    'high', 'intraday', 'score_ranked')
                """,
                (older_id,),
            )

        history = load_snapshot_history(self.settings)

        self.assertEqual([item["id"] for item in history], [newer_id, older_id])
        self.assertEqual(history[0]["publicationResult"], "published")
        self.assertTrue(history[0]["unmappedTruncated"])
        self.assertFalse(history[1]["unmappedTruncated"])

    def test_unknown_snapshot_id_returns_none_and_http_404(self) -> None:
        init_db(self.settings)
        self.assertIsNone(load_snapshot_detail(self.settings, 999))

        server = RoutineApiServer(("127.0.0.1", 0), self.settings, self.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_port)
            with self.assertRaises(HTTPError) as raised:
                urlopen(f"http://127.0.0.1:{port}/api/snapshots/999", timeout=5)
            self.assertEqual(raised.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_snapshot_history_and_detail_routes(self) -> None:
        snapshot_id = self._insert_captured_snapshot(
            snapshot_date="2026-04-21",
            imported_at="2026-04-21 18:00:00",
            rows_read=640,
            distinct_tickers=640,
            skipped_unmapped_count=0,
            skipped_malformed_count=0,
            ticker_coverage=0.91,
            unmapped_names=[],
        )
        server = RoutineApiServer(("127.0.0.1", 0), self.settings, self.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_port)
            with urlopen(f"http://127.0.0.1:{port}/api/snapshots/history", timeout=5) as response:
                history_payload = json.load(response)
            with urlopen(f"http://127.0.0.1:{port}/api/snapshots/{snapshot_id}", timeout=5) as response:
                detail_payload = json.load(response)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual([item["id"] for item in history_payload["snapshots"]], [snapshot_id])
        self.assertEqual(detail_payload["snapshot"]["id"], snapshot_id)
        self.assertEqual(detail_payload["snapshot"]["comparison"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
