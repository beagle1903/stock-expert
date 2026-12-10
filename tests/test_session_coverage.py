from __future__ import annotations

import io
import json
import shutil
import threading
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen
from unittest.mock import patch

from stock_expert import cli
from stock_expert.config import Settings
from stock_expert.database import connect, create_snapshot_run, init_db, load_session_coverage_inputs
from stock_expert.services import coverage_output, routine_session_coverage_warnings, session_coverage
from stock_expert.session_coverage import (
    REASON_NON_SESSION,
    REASON_PENDING,
    REASON_SUPERSEDED,
    REASON_UNREVIEWED,
    CoverageSnapshot,
    NonSessionSnapshot,
    UnreviewedBasket,
    assess_session_coverage,
    missing_sessions_in_span,
    routine_coverage_warnings,
    trading_sessions_between,
)
from stock_expert.web_api import RoutineApiServer, load_session_coverage


def snap(snapshot_id: int, day: str, has_picks: bool = True) -> CoverageSnapshot:
    return CoverageSnapshot(snapshot_id=snapshot_id, snapshot_date=date.fromisoformat(day), has_picks=has_picks)


class TradingSessionsBetweenTests(unittest.TestCase):
    def test_skips_weekend_and_kurban_bayrami_closures(self) -> None:
        # 2026-05-27..29 are Kurban Bayrami closures; 05-30/31 are a weekend.
        # 2026-05-26 is a half-day session and still counts.
        self.assertEqual(
            trading_sessions_between(date(2026, 5, 25), date(2026, 6, 2)),
            [date(2026, 5, 25), date(2026, 5, 26), date(2026, 6, 1), date(2026, 6, 2)],
        )

    def test_is_inclusive_and_empty_when_reversed(self) -> None:
        self.assertEqual(trading_sessions_between(date(2026, 6, 1), date(2026, 6, 1)), [date(2026, 6, 1)])
        self.assertEqual(trading_sessions_between(date(2026, 6, 2), date(2026, 6, 1)), [])


class MissingSessionsInSpanTests(unittest.TestCase):
    def test_reports_gap_in_middle_ascending(self) -> None:
        snapshots = [date(2026, 6, 5), date(2026, 6, 1), date(2026, 6, 3)]
        self.assertEqual(
            missing_sessions_in_span(date(2026, 6, 1), date(2026, 6, 5), snapshots),
            [date(2026, 6, 2), date(2026, 6, 4)],
        )

    def test_contiguous_span_has_no_missing_sessions(self) -> None:
        days = [date(2026, 6, day) for day in range(1, 6)]
        self.assertEqual(missing_sessions_in_span(date(2026, 6, 1), date(2026, 6, 5), days), [])

    def test_reversed_span_is_empty(self) -> None:
        self.assertEqual(missing_sessions_in_span(date(2026, 6, 5), date(2026, 6, 1), []), [])

    def test_weekends_and_holidays_are_not_counted(self) -> None:
        # 2026-05-27..29 are Kurban Bayrami closures; 05-30/31 are a weekend.
        self.assertEqual(
            missing_sessions_in_span(date(2026, 5, 25), date(2026, 6, 1), [date(2026, 5, 25), date(2026, 6, 1)]),
            [date(2026, 5, 26)],
        )

    def test_dates_outside_span_and_non_sessions_are_ignored(self) -> None:
        self.assertEqual(
            missing_sessions_in_span(
                date(2026, 6, 1), date(2026, 6, 2), [date(2026, 5, 30), date(2026, 6, 2), date(2026, 6, 9)]
            ),
            [date(2026, 6, 1)],
        )


class AssessSessionCoverageTests(unittest.TestCase):
    def test_missing_sessions_skip_weekends_and_holidays(self) -> None:
        coverage = assess_session_coverage(
            date(2026, 6, 3),
            None,
            [snap(1, "2026-05-22"), snap(2, "2026-05-26"), snap(3, "2026-06-02")],
            [1, 2, 3],
        )

        self.assertEqual(coverage.start, date(2026, 5, 22))
        # The as-of day 2026-06-03 is excluded: its routine has not run yet.
        self.assertEqual(coverage.missing_sessions, (date(2026, 5, 25), date(2026, 6, 1)))
        self.assertEqual(coverage.unreviewed_baskets, ())
        self.assertEqual(coverage.calendar_warnings, ())

    def test_explicit_start_bounds_the_window(self) -> None:
        coverage = assess_session_coverage(
            date(2026, 6, 2),
            date(2026, 6, 1),
            [snap(1, "2026-05-22"), snap(2, "2026-06-02")],
            [],
        )

        self.assertEqual(coverage.start, date(2026, 6, 1))
        self.assertEqual(coverage.missing_sessions, (date(2026, 6, 1),))
        same_day = assess_session_coverage(date(2026, 6, 2), date(2026, 6, 2), [], [])
        self.assertEqual(same_day.missing_sessions, ())
        # Snapshot 1 is before the window, so it is not listed.
        self.assertEqual([basket.snapshot_id for basket in coverage.unreviewed_baskets], [2])

    def test_basket_reasons(self) -> None:
        coverage = assess_session_coverage(
            date(2026, 6, 3),
            None,
            [
                snap(10, "2026-05-22"),  # target 05-25, no review -> unreviewed
                snap(11, "2026-05-25"),  # older same-date basket -> superseded
                snap(12, "2026-05-25"),  # reviewed
                snap(13, "2026-05-26"),  # target 06-01 (holidays skipped), no review
                snap(14, "2026-06-01", has_picks=False),  # no picks -> not a basket
                snap(15, "2026-06-02"),  # target 06-03 == as_of -> pending
                snap(16, "2026-06-03"),  # target 06-04 > as_of -> pending
            ],
            [12],
        )

        self.assertEqual(
            coverage.unreviewed_baskets,
            (
                UnreviewedBasket(10, date(2026, 5, 22), date(2026, 5, 25), REASON_UNREVIEWED),
                UnreviewedBasket(
                    11, date(2026, 5, 25), date(2026, 5, 26), REASON_SUPERSEDED, signal_date_already_reviewed=True
                ),
                UnreviewedBasket(13, date(2026, 5, 26), date(2026, 6, 1), REASON_UNREVIEWED),
                UnreviewedBasket(15, date(2026, 6, 2), date(2026, 6, 3), REASON_PENDING),
                UnreviewedBasket(16, date(2026, 6, 3), date(2026, 6, 4), REASON_PENDING),
            ),
        )
        self.assertEqual(
            coverage.summary,
            {
                "missing_sessions": 0,
                "unreviewed_baskets": 2,
                "pending_baskets": 2,
                "superseded_baskets": 1,
                "non_session_baskets": 0,
                "non_session_snapshots": 0,
            },
        )

    def test_newest_snapshot_without_picks_supersedes_the_older_basket(self) -> None:
        # Review reads the newest operational snapshot of the signal date
        # (get_latest_snapshot_id), picks or not, so basket 1 is never reviewed.
        coverage = assess_session_coverage(
            date(2026, 6, 4),
            None,
            [snap(1, "2026-06-01"), snap(2, "2026-06-01", has_picks=False), snap(3, "2026-06-02"), snap(4, "2026-06-02")],
            [4],
        )

        self.assertEqual(
            coverage.unreviewed_baskets,
            (
                UnreviewedBasket(1, date(2026, 6, 1), date(2026, 6, 2), REASON_SUPERSEDED, newest_snapshot_has_no_picks=True),
                UnreviewedBasket(
                    3, date(2026, 6, 2), date(2026, 6, 3), REASON_SUPERSEDED, signal_date_already_reviewed=True
                ),
            ),
        )
        self.assertEqual(coverage.summary["unreviewed_baskets"], 0)
        self.assertIn(
            "superseded (newest snapshot for the signal date has no picks)",
            coverage_output(coverage),
        )

    def test_non_session_basket_is_never_reviewable(self) -> None:
        coverage = assess_session_coverage(
            date(2026, 11, 12),
            None,
            [snap(175, "2026-11-06"), snap(176, "2026-11-07"), snap(177, "2026-11-09")],
            [175, 177],
        )

        self.assertEqual(
            coverage.unreviewed_baskets,
            (UnreviewedBasket(176, date(2026, 11, 7), date(2026, 11, 9), REASON_NON_SESSION),),
        )
        self.assertEqual(coverage.summary["non_session_baskets"], 1)
        self.assertEqual(coverage.summary["unreviewed_baskets"], 0)
        self.assertEqual(coverage.non_session_snapshots, (NonSessionSnapshot(176, date(2026, 11, 7)),))

    def test_legacy_review_without_snapshot_id_covers_newest_basket_of_its_date(self) -> None:
        coverage = assess_session_coverage(
            date(2026, 6, 3),
            None,
            [snap(1, "2026-06-01"), snap(2, "2026-06-01")],
            [],
            legacy_reviewed_signal_dates=[date(2026, 6, 1)],
        )

        self.assertEqual(
            coverage.unreviewed_baskets,
            (
                UnreviewedBasket(
                    1, date(2026, 6, 1), date(2026, 6, 2), REASON_SUPERSEDED, signal_date_already_reviewed=True
                ),
            ),
        )

    def test_newer_snapshot_after_a_reviewed_signal_date_is_superseded(self) -> None:
        # Snapshot 1 was reviewed; a later import published snapshot 2 for the
        # same signal date. Review identity is unique on signal and review
        # dates and reviewed evidence is immutable, so 2 is never reviewed.
        coverage = assess_session_coverage(
            date(2026, 6, 1),
            None,
            [snap(1, "2026-06-01"), snap(2, "2026-06-01")],
            [1],
            reviewed_signal_dates=[date(2026, 6, 1)],
        )

        self.assertEqual(
            coverage.unreviewed_baskets,
            (
                UnreviewedBasket(
                    2, date(2026, 6, 1), date(2026, 6, 2), REASON_SUPERSEDED, signal_date_already_reviewed=True
                ),
            ),
        )
        self.assertEqual(coverage.summary["pending_baskets"], 0)
        self.assertIn(
            "superseded (signal date already reviewed from another snapshot)",
            coverage_output(coverage),
        )

    def test_legacy_review_date_supersedes_a_newer_snapshot(self) -> None:
        # The legacy row covered snapshot 2, the newest at review time; a
        # later snapshot 3 for the same date can no longer be reviewed.
        coverage = assess_session_coverage(
            date(2026, 6, 3),
            None,
            [snap(2, "2026-06-01"), snap(3, "2026-06-01", has_picks=True)],
            [],
            legacy_reviewed_signal_dates=[date(2026, 6, 1)],
            reviewed_signal_dates=[date(2026, 6, 1)],
        )

        # The legacy fallback maps the row to the newest snapshot (3); the
        # older 2 is superseded and its date already reviewed.
        self.assertEqual(
            coverage.unreviewed_baskets,
            (
                UnreviewedBasket(
                    2, date(2026, 6, 1), date(2026, 6, 2), REASON_SUPERSEDED, signal_date_already_reviewed=True
                ),
            ),
        )

    def test_non_session_snapshot_is_listed(self) -> None:
        coverage = assess_session_coverage(
            date(2026, 6, 1),
            None,
            [snap(1, "2026-05-29", has_picks=False), snap(2, "2026-05-30", has_picks=False), snap(3, "2026-06-01")],
            [3],
        )

        self.assertEqual(
            coverage.non_session_snapshots,
            (
                NonSessionSnapshot(1, date(2026, 5, 29)),
                NonSessionSnapshot(2, date(2026, 5, 30)),
            ),
        )
        self.assertEqual(coverage.missing_sessions, ())

    def test_future_snapshots_are_ignored(self) -> None:
        coverage = assess_session_coverage(
            date(2026, 6, 2),
            None,
            [snap(1, "2026-06-02"), snap(2, "2026-06-03")],
            [],
        )

        self.assertEqual([basket.snapshot_id for basket in coverage.unreviewed_baskets], [1])

    def test_calendar_warnings_cover_every_year_spanned(self) -> None:
        coverage = assess_session_coverage(date(2028, 1, 4), None, [snap(1, "2026-12-30")], [1])

        self.assertEqual(len(coverage.calendar_warnings), 2)
        self.assertIn("2027", coverage.calendar_warnings[0])
        self.assertIn("2028", coverage.calendar_warnings[1])

    def test_no_snapshots_is_an_empty_report(self) -> None:
        coverage = assess_session_coverage(date(2026, 6, 2), None, [], [])

        self.assertIsNone(coverage.start)
        self.assertEqual(coverage.missing_sessions, ())
        self.assertEqual(coverage.unreviewed_baskets, ())

    def test_start_after_as_of_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            assess_session_coverage(date(2026, 6, 1), date(2026, 6, 2), [], [])


class RoutineCoverageWarningTests(unittest.TestCase):
    def test_no_warning_when_previous_session_present_and_reviewed(self) -> None:
        warnings = routine_coverage_warnings(
            date(2026, 6, 3),
            [snap(1, "2026-06-01"), snap(2, "2026-06-02"), snap(3, "2026-06-03")],
            [1],
        )

        self.assertEqual(warnings, [])

    def test_warns_when_previous_session_has_no_snapshot(self) -> None:
        warnings = routine_coverage_warnings(date(2026, 6, 3), [snap(1, "2026-06-01"), snap(3, "2026-06-03")], [1])

        self.assertEqual(len(warnings), 1)
        self.assertIn("previous trading session 2026-06-02", warnings[0])
        self.assertIn("no basket targets 2026-06-03", warnings[0])

    def test_previous_session_skips_holidays(self) -> None:
        # The session before 2026-06-01 is 2026-05-26 (Kurban Bayrami, weekend).
        warnings = routine_coverage_warnings(date(2026, 6, 1), [snap(1, "2026-05-26", has_picks=False)], [])

        self.assertEqual(warnings, [])

    def test_warns_for_latest_unreviewed_non_superseded_basket(self) -> None:
        warnings = routine_coverage_warnings(
            date(2026, 6, 3),
            [snap(1, "2026-05-29"), snap(2, "2026-06-01"), snap(3, "2026-06-01"), snap(4, "2026-06-02")],
            [1],
        )

        self.assertEqual(len(warnings), 1)
        self.assertIn("snapshot 3, signal date 2026-06-01, target trade date 2026-06-02", warnings[0])

    def test_newest_snapshot_without_picks_is_not_a_reviewable_basket(self) -> None:
        # 06-01's newest snapshot has no picks, so the latest reviewable basket
        # is 05-26's, which is reviewed.
        warnings = routine_coverage_warnings(
            date(2026, 6, 3),
            [snap(1, "2026-05-26"), snap(2, "2026-06-01"), snap(3, "2026-06-01", has_picks=False), snap(4, "2026-06-02")],
            [1],
        )

        self.assertEqual(warnings, [])

    def test_non_session_basket_is_skipped(self) -> None:
        warnings = routine_coverage_warnings(
            date(2026, 11, 11),
            [snap(175, "2026-11-06"), snap(176, "2026-11-07"), snap(177, "2026-11-10")],
            [175],
        )

        # Without the skip, the 2026-11-07 basket (target 2026-11-09) would be
        # the latest reviewable one and warn; the 2026-11-06 basket is reviewed.
        self.assertEqual(warnings, [])

    def test_newer_snapshot_on_a_reviewed_signal_date_is_skipped(self) -> None:
        # 06-01 was reviewed from snapshot 2; snapshot 3 arrived later for the
        # same date and can never be reviewed, so it does not warn, and the
        # check does not fall back to the older unreviewed 05-29 basket.
        warnings = routine_coverage_warnings(
            date(2026, 6, 3),
            [snap(1, "2026-05-29"), snap(2, "2026-06-01"), snap(3, "2026-06-01"), snap(4, "2026-06-02")],
            [2],
            reviewed_signal_dates=[date(2026, 6, 1)],
        )

        self.assertEqual(warnings, [])

    def test_only_the_latest_reviewable_basket_is_checked(self) -> None:
        # An older unreviewed basket is the coverage report's job, not the routine's.
        warnings = routine_coverage_warnings(
            date(2026, 6, 3),
            [snap(1, "2026-05-26"), snap(2, "2026-06-01"), snap(4, "2026-06-02")],
            [2],
        )

        self.assertEqual(warnings, [])


class SessionCoverageDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"coverage_{uuid.uuid4().hex}"
        self.settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, ignore_errors=True)
        init_db(self.settings)

    def add_snapshot(self, day: str, source_label: str = "daily_csv", picks: bool = True) -> int:
        snapshot_id = create_snapshot_run(self.settings, date.fromisoformat(day), source_label, "data")
        if picks:
            with connect(self.settings) as conn:
                conn.execute(
                    """
                    INSERT INTO picks (snapshot_id, date, ticker, score, kap, momentum, volume, risk, horizon)
                    VALUES (?, ?, 'AAA', 1.0, 0.0, 0.1, 0.1, 'low', 'intraday')
                    """,
                    (snapshot_id, day),
                )
        return snapshot_id

    def add_review(self, signal_date: str, review_date: str, snapshot_id: int | None) -> None:
        with connect(self.settings) as conn:
            conn.execute(
                """
                INSERT INTO review_runs (
                    as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                    momentum_weight, volume_weight, signal_snapshot_id
                )
                VALUES (?, ?, 0.0, 0.0, 1, 0, 0.55, 0.45, ?)
                """,
                (signal_date, review_date, snapshot_id),
            )

    def seed(self) -> dict[str, int]:
        ids = {
            "reviewed": self.add_snapshot("2026-05-22"),
            "yahoo": self.add_snapshot("2026-05-25", source_label="yahoo_ohlcv"),
            "unreviewed": self.add_snapshot("2026-05-26"),
            "weekend": self.add_snapshot("2026-05-30", picks=False),
            "legacy": self.add_snapshot("2026-06-01"),
            "pending": self.add_snapshot("2026-06-02"),
        }
        self.add_review("2026-05-22", "2026-05-25", ids["reviewed"])
        self.add_review("2026-06-01", "2026-06-02", None)
        return ids

    def test_read_returns_only_operational_snapshots_and_review_links(self) -> None:
        ids = self.seed()

        inputs = load_session_coverage_inputs(self.settings, None, date(2026, 6, 2))

        self.assertEqual(
            [snapshot.snapshot_id for snapshot in inputs["snapshots"]],
            [ids["reviewed"], ids["unreviewed"], ids["weekend"], ids["legacy"], ids["pending"]],
        )
        self.assertFalse(inputs["snapshots"][2].has_picks)
        self.assertEqual(inputs["reviewed_snapshot_ids"], {ids["reviewed"]})
        self.assertEqual(inputs["legacy_reviewed_signal_dates"], {date(2026, 6, 1)})
        bounded = load_session_coverage_inputs(self.settings, date(2026, 6, 1), date(2026, 6, 1))
        self.assertEqual([snapshot.snapshot_id for snapshot in bounded["snapshots"]], [ids["legacy"]])

    def test_service_report_ignores_yahoo_and_reads_without_writing(self) -> None:
        ids = self.seed()
        with connect(self.settings) as conn:
            counts_before = [
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("snapshot_runs", "picks", "review_runs")
            ]

        coverage = session_coverage(self.settings, date(2026, 6, 2))

        # 2026-05-25 only has a Yahoo snapshot, so it is still a missing session.
        self.assertEqual(coverage.missing_sessions, (date(2026, 5, 25),))
        self.assertEqual(
            coverage.unreviewed_baskets,
            (
                UnreviewedBasket(ids["unreviewed"], date(2026, 5, 26), date(2026, 6, 1), REASON_UNREVIEWED),
                UnreviewedBasket(ids["pending"], date(2026, 6, 2), date(2026, 6, 3), REASON_PENDING),
            ),
        )
        self.assertEqual(coverage.non_session_snapshots, (NonSessionSnapshot(ids["weekend"], date(2026, 5, 30)),))
        with connect(self.settings) as conn:
            counts_after = [
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("snapshot_runs", "picks", "review_runs")
            ]
        self.assertEqual(counts_before, counts_after)

        text = coverage_output(coverage)
        self.assertIn("Session coverage as of 2026-06-02 from 2026-05-22", text)
        self.assertIn("  2026-05-25", text)
        self.assertIn(
            f"  snapshot {ids['unreviewed']}: signal date 2026-05-26, target trade date 2026-06-01, unreviewed",
            text,
        )
        self.assertIn(f"  snapshot {ids['weekend']}: 2026-05-30", text)

    def test_review_recorded_after_the_as_of_date_is_ignored(self) -> None:
        snapshot_id = self.add_snapshot("2026-06-01")
        self.add_review("2026-06-01", "2026-06-02", snapshot_id)

        inputs = load_session_coverage_inputs(self.settings, None, date(2026, 6, 1))
        self.assertEqual(inputs["reviewed_snapshot_ids"], set())
        self.assertEqual(inputs["reviewed_signal_dates"], set())
        historical = session_coverage(self.settings, date(2026, 6, 1))
        self.assertEqual(
            historical.unreviewed_baskets,
            (UnreviewedBasket(snapshot_id, date(2026, 6, 1), date(2026, 6, 2), REASON_PENDING),),
        )
        self.assertEqual(session_coverage(self.settings, date(2026, 6, 2)).unreviewed_baskets, ())

    def test_newer_snapshot_after_review_is_superseded_in_the_database(self) -> None:
        reviewed_id = self.add_snapshot("2026-06-01")
        self.add_review("2026-06-01", "2026-06-02", reviewed_id)
        newer_id = self.add_snapshot("2026-06-01")

        coverage = session_coverage(self.settings, date(2026, 6, 2))
        self.assertEqual(
            coverage.unreviewed_baskets,
            (
                UnreviewedBasket(
                    newer_id, date(2026, 6, 1), date(2026, 6, 2), REASON_SUPERSEDED, signal_date_already_reviewed=True
                ),
            ),
        )
        payload = load_session_coverage(self.settings, date(2026, 6, 2))
        self.assertTrue(payload["unreviewedBaskets"][0]["signalDateAlreadyReviewed"])
        # Routine on 06-03: 06-02 has no snapshot (warning 1), but the 06-01
        # basket is not reported as an unreviewed reviewable basket.
        warnings = routine_session_coverage_warnings(self.settings, date(2026, 6, 3))
        self.assertEqual(len(warnings), 1)
        self.assertIn("previous trading session 2026-06-02", warnings[0])

    def test_routine_warnings_read_the_database(self) -> None:
        self.seed()

        # Routine on 2026-06-03: 06-02 exists; the latest reviewable basket
        # (06-01, target 06-02) is covered by its legacy review row.
        self.assertEqual(routine_session_coverage_warnings(self.settings, date(2026, 6, 3)), [])
        # Routine on 2026-06-04: no 06-03 snapshot, and the 06-02 basket is unreviewed.
        warnings = routine_session_coverage_warnings(self.settings, date(2026, 6, 4))
        self.assertEqual(len(warnings), 2)

    def test_web_payload_and_http_route(self) -> None:
        ids = self.seed()

        payload = load_session_coverage(self.settings, date(2026, 6, 2))
        self.assertEqual(payload["asOf"], "2026-06-02")
        self.assertEqual(payload["start"], "2026-05-22")
        self.assertEqual(
            payload["summary"],
            {
                "missingSessions": 1,
                "unreviewedBaskets": 1,
                "pendingBaskets": 1,
                "supersededBaskets": 0,
                "nonSessionBaskets": 0,
                "nonSessionSnapshots": 1,
            },
        )
        self.assertEqual(payload["missingSessions"], ["2026-05-25"])
        self.assertEqual(
            payload["unreviewedBaskets"][0],
            {
                "snapshotId": ids["unreviewed"],
                "signalDate": "2026-05-26",
                "targetTradeDate": "2026-06-01",
                "reason": "unreviewed",
                "newestSnapshotHasNoPicks": False,
                "signalDateAlreadyReviewed": False,
            },
        )
        self.assertEqual(payload["nonSessionSnapshots"], [{"snapshotId": ids["weekend"], "snapshotDate": "2026-05-30"}])
        self.assertEqual(payload["calendarWarnings"], [])

        server = RoutineApiServer(("127.0.0.1", 0), self.settings, self.settings.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_port)
            with (
                patch("stock_expert.web_api.rank_candidates") as rank_candidates,
                urlopen(f"http://127.0.0.1:{port}/api/coverage?date=2026-06-02&from=2026-05-26", timeout=5) as response,
            ):
                body = json.load(response)
            rank_candidates.assert_not_called()
            for query in ("date=2026-13-01", "from=nope", "date=2026-06-01&from=2026-06-02"):
                with self.assertRaises(HTTPError) as raised:
                    urlopen(f"http://127.0.0.1:{port}/api/coverage?{query}", timeout=5)
                self.assertEqual(raised.exception.code, 400)
                self.assertIn("error", json.loads(raised.exception.read()))
                raised.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(body["coverage"]["start"], "2026-05-26")
        self.assertEqual(body["coverage"]["missingSessions"], [])


class CliSessionCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"cli_coverage_{uuid.uuid4().hex}"
        self.settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, ignore_errors=True)
        init_db(self.settings)

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("sys.argv", ["stocks", *argv]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def test_coverage_command_prints_report(self) -> None:
        create_snapshot_run(self.settings, date(2026, 6, 1), "daily_csv", "data")

        exit_code, stdout, stderr = self.run_cli(["coverage", "--date", "2026-06-03"])

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("Session coverage as of 2026-06-03 from 2026-06-01", stdout)
        # 2026-06-02 is missing; the as-of day 2026-06-03 is not counted.
        self.assertIn("  missing sessions: 1", stdout)
        self.assertIn("  2026-06-02", stdout)
        self.assertNotIn("  2026-06-03", stdout)

    def test_coverage_command_routes_from_and_rejects_bad_dates(self) -> None:
        with patch("stock_expert.cli.session_coverage", wraps=session_coverage) as service:
            exit_code, _, _ = self.run_cli(["coverage", "--date", "2026-06-03", "--from", "2026-06-02"])
        self.assertEqual(exit_code, 0)
        service.assert_called_once_with(self.settings, date(2026, 6, 3), date(2026, 6, 2))

        exit_code, stdout, stderr = self.run_cli(["coverage", "--date", "2026-06-01", "--from", "2026-06-02"])
        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("coverage: coverage start 2026-06-02 is after", stderr)
        exit_code, _, stderr = self.run_cli(["coverage", "--date", "bad"])
        self.assertEqual(exit_code, 1)
        self.assertTrue(stderr.startswith("coverage: "))

    def run_routine(self, routine_date: str) -> tuple[dict[str, object], str, list[str]]:
        calls: list[str] = []

        def record_review(*args, **kwargs):
            calls.append("review")
            return "review"

        def record_picks(*args, **kwargs):
            calls.append("picks")
            return "picks"

        def record_coverage(settings, as_of):
            calls.append("coverage")
            return routine_session_coverage_warnings(settings, as_of)

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.check_review_evidence"),
            patch("stock_expert.cli.ensure_bucketed_default_pilot"),
            patch("stock_expert.cli.import_daily_csv_command", return_value=json.dumps({"ok": True})),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.review_output", side_effect=record_review),
            patch("stock_expert.cli.routine_session_coverage_warnings", side_effect=record_coverage),
            patch("stock_expert.cli.picks_output", side_effect=record_picks),
            patch("stock_expert.cli.published_signal_window", return_value=None),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.llm_shadow_pilot_output", return_value="llm"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("sys.argv", ["stocks", "routine", "--date", routine_date]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(cli.main(), 0)
        return json.loads(stdout.getvalue().split("\n\n", 1)[0]), stderr.getvalue(), calls

    def add_basket(self, day: str) -> int:
        snapshot_id = create_snapshot_run(self.settings, date.fromisoformat(day), "daily_csv", "data")
        with connect(self.settings) as conn:
            conn.execute(
                """
                INSERT INTO picks (snapshot_id, date, ticker, score, kap, momentum, volume, risk, horizon)
                VALUES (?, ?, 'AAA', 1.0, 0.0, 0.1, 0.1, 'low', 'intraday')
                """,
                (snapshot_id, day),
            )
        return snapshot_id

    def test_routine_warns_after_review_for_missing_session_and_unreviewed_basket(self) -> None:
        # 2026-06-02 has no snapshot, and the 2026-05-26 basket targets
        # 2026-06-01 and was never reviewed.
        self.add_basket("2026-05-26")
        self.add_basket("2026-06-03")

        header, stderr, calls = self.run_routine("2026-06-03")

        self.assertEqual(calls, ["review", "coverage", "picks"])
        lines = stderr.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("routine: no operational snapshot is stored for the previous trading session 2026-06-02"))
        self.assertTrue(
            lines[1].startswith(
                "routine: the latest reviewable basket (snapshot 1, signal date 2026-05-26, "
                "target trade date 2026-06-01) has no review"
            )
        )
        self.assertEqual(header, {"routine": "routine", "routine_date": "2026-06-03", "import": {"ok": True}})

    def test_routine_continues_when_the_coverage_check_fails(self) -> None:
        calls: list[str] = []
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.check_review_evidence"),
            patch("stock_expert.cli.ensure_bucketed_default_pilot"),
            patch("stock_expert.cli.import_daily_csv_command", return_value=json.dumps({"ok": True})),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.review_output", return_value="review"),
            patch(
                "stock_expert.cli.routine_session_coverage_warnings",
                side_effect=RuntimeError("database is locked"),
            ),
            patch("stock_expert.cli.picks_output", side_effect=lambda *a, **k: calls.append("picks") or "picks"),
            patch("stock_expert.cli.published_signal_window", return_value=None),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.llm_shadow_pilot_output", return_value="llm"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("sys.argv", ["stocks", "routine", "--date", "2026-06-03"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(cli.main(), 0)

        self.assertEqual(calls, ["picks"])
        self.assertEqual(
            stderr.getvalue(),
            "routine: session coverage check failed (RuntimeError: database is locked); continuing.\n",
        )
        self.assertIn("Downside Risk Diagnostic:", stdout.getvalue())

    def test_routine_prints_no_coverage_warning_when_evidence_is_complete(self) -> None:
        self.add_basket("2026-06-01")
        self.add_basket("2026-06-02")
        self.add_basket("2026-06-03")
        with connect(self.settings) as conn:
            conn.execute(
                """
                INSERT INTO review_runs (
                    as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                    momentum_weight, volume_weight, signal_snapshot_id
                )
                VALUES ('2026-06-01', '2026-06-02', 0.0, 0.0, 1, 0, 0.55, 0.45, 1)
                """
            )

        _, stderr, calls = self.run_routine("2026-06-03")

        self.assertEqual(stderr, "")
        self.assertEqual(calls, ["review", "coverage", "picks"])


if __name__ == "__main__":
    unittest.main()
