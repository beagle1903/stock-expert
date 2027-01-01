from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sqlite3
import unittest
import uuid
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import ANY, patch

from stock_expert import cli, database, services
from stock_expert.config import Settings
from stock_expert.daily_csv import DailyCsvError
from stock_expert.database import (
    connect,
    create_snapshot_run,
    init_db,
    persist_daily_snapshot,
    persist_review_bundle,
    replace_picks_for_date,
)
from stock_expert.investing_csv import InvestingCsvError
from stock_expert.models import PickRow, Weights
from stock_expert.services import ReviewEvidenceConflict
from stock_expert.yahoo import YahooRefusedError


class CliRoutineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(base_dir=".", data_dir="data", db_path="data/test.db")
        # These routing tests mock every service, so the CLI's one-time schema
        # initialization (#53) must not create the relative test database either.
        initialize = patch("stock_expert.cli.init_db")
        self.init_db = initialize.start()
        self.addCleanup(initialize.stop)
        # Keep the evidence guard off the relative test database path. The guard has its own tests below.
        evidence_check = patch("stock_expert.cli.check_review_evidence")
        self.check_review_evidence = evidence_check.start()
        self.addCleanup(evidence_check.stop)
        # Same for the signal-window read; CliSignalWindowWarningTests covers it.
        window_check = patch("stock_expert.cli.published_signal_window", return_value=None)
        window_check.start()
        self.addCleanup(window_check.stop)
        # And for the LLM shadow report; CliLlmShadowRoutineTests covers it.
        llm_report = patch("stock_expert.cli.llm_shadow_pilot_output", return_value="llm shadow")
        self.llm_shadow_pilot_output = llm_report.start()
        self.addCleanup(llm_report.stop)
        # And for the session-coverage read; CliSessionCoverageTests covers it.
        coverage_check = patch("stock_expert.cli.routine_session_coverage_warnings", return_value=[])
        coverage_check.start()
        self.addCleanup(coverage_check.stop)
        # And for the universe guardrail read; CliUniverseGuardrailTests covers it.
        guardrail_report = patch("stock_expert.cli.universe_guardrail_output", return_value="universe guardrail")
        self.universe_guardrail_output = guardrail_report.start()
        self.addCleanup(guardrail_report.stop)

    def test_only_database_commands_initialize_the_schema(self) -> None:
        parser = cli.build_parser()
        cases = {
            ("routine", "--date", "2026-04-21"): True,
            ("picks", "--date", "2026-04-21", "--dry-run"): True,
            ("refresh-investing-csvs",): False,
            ("download-ohlcv", "--tickers", "ADEL"): False,
            ("download-ohlcv", "--tickers", "ADEL", "--import-db"): True,
            ("import-datastore-prices", "--input", "x.csv", "--dry-run"): True,
        }
        for argv, expected in cases.items():
            with self.subTest(argv=argv):
                self.assertIs(cli._uses_database(parser.parse_args(list(argv))), expected)

    def test_parser_rejects_midday_routine(self) -> None:
        parser = cli.build_parser()
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["midday-routine", "--date", "2026-04-21"])

    def test_direct_daily_picks_and_review_commands_route_arguments(self) -> None:
        cases = [
            (
                ["stocks", "daily", "--date", "2026-04-21"],
                "daily_summary",
                {"args": (self.settings, cli.date(2026, 4, 21)), "kwargs": {}},
            ),
            (
                ["stocks", "picks", "--date", "2026-04-21", "--dry-run"],
                "picks_output",
                {"args": (self.settings, cli.date(2026, 4, 21)), "kwargs": {"dry_run": True}},
            ),
            (
                ["stocks", "review", "--date", "2026-04-21", "--dry-run"],
                "review_output",
                {"args": (self.settings, cli.date(2026, 4, 21)), "kwargs": {"dry_run": True}},
            ),
        ]
        for argv, target, expected in cases:
            with self.subTest(command=argv[1]):
                with (
                    patch("stock_expert.cli.get_settings", return_value=self.settings),
                    patch(f"stock_expert.cli.{target}", return_value="output") as command,
                    patch("sys.argv", argv),
                    redirect_stdout(io.StringIO()) as stdout,
                ):
                    self.assertEqual(cli.main(), 0)

                command.assert_called_once_with(*expected["args"], **expected["kwargs"])
                self.assertIn("output", stdout.getvalue())

    def test_a_refused_yahoo_source_exits_non_zero_with_the_message_on_stderr(self) -> None:
        excel = ["import-ohlcv-excel", "--start-date", "2026-04-01", "--end-date", "2026-04-21"]
        for target, argv in (
            ("download_ohlcv_command", ["download-ohlcv", "--tickers", "ADEL"]),
            ("import_ohlcv_excel_command", excel),
        ):
            with (
                self.subTest(command=argv[0]),
                patch("stock_expert.cli.get_settings", return_value=self.settings),
                patch(f"stock_expert.cli.{target}", side_effect=YahooRefusedError("Yahoo refused")),
                patch("sys.argv", ["stocks", *argv]),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(cli.main(), 1)
                self.assertIn(f"{argv[0]}: Yahoo refused", stderr.getvalue())

    def test_download_and_excel_import_commands_route_all_options(self) -> None:
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.download_ohlcv_command", return_value="downloaded") as download,
            patch(
                "sys.argv",
                [
                    "stocks",
                    "download-ohlcv",
                    "--tickers",
                    "ADEL",
                    "THYAO.IS",
                    "--days",
                    "10",
                    "--output",
                    "data/out.csv",
                    "--import-db",
                    "--pause-seconds",
                    "0.2",
                    "--max-retries",
                    "2",
                ],
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        download.assert_called_once_with(
            settings=self.settings,
            tickers=["ADEL", "THYAO.IS"],
            days=10,
            output_path="data/out.csv",
            import_db=True,
            pause_seconds=0.2,
            max_retries=2,
        )

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.import_ohlcv_excel_command", return_value="imported") as bulk_import,
            patch(
                "sys.argv",
                [
                    "stocks",
                    "import-ohlcv-excel",
                    "--input",
                    "data/tickers.xlsx",
                    "--start-date",
                    "2026-04-01",
                    "--end-date",
                    "2026-04-21",
                    "--pause-seconds",
                    "0.3",
                    "--max-retries",
                    "3",
                    "--batch-size",
                    "10",
                    "--batch-pause-seconds",
                    "4",
                ],
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        bulk_import.assert_called_once_with(
            settings=self.settings,
            input_path="data/tickers.xlsx",
            start_date="2026-04-01",
            end_date="2026-04-21",
            pause_seconds=0.3,
            max_retries=3,
            batch_size=10,
            batch_pause_seconds=4.0,
        )

    def test_daily_csv_and_folder_import_commands_route_arguments(self) -> None:
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.import_daily_csv_command", return_value="csv") as csv_import,
            patch(
                "sys.argv",
                ["stocks", "import-daily-csv", "--date", "2026-04-21", "--data-dir", "data/live"],
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        csv_import.assert_called_once_with(
            settings=self.settings,
            snapshot_date="2026-04-21",
            data_dir="data/live",
            allow_market_date_mismatch=False,
        )

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.refresh_investing_csvs_command", return_value="refreshed") as refresh,
            patch(
                "sys.argv",
                [
                    "stocks",
                    "refresh-investing-csvs",
                    "--data-dir",
                    "data/live",
                    "--min-rows",
                    "600",
                    "--max-more-clicks",
                    "9",
                    "--timeout-seconds",
                    "240",
                    "--browser",
                    "C:/browser.exe",
                    "--headless",
                ],
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        refresh.assert_called_once_with(
            settings=self.settings,
            data_dir="data/live",
            min_rows=600,
            max_more_clicks=9,
            timeout_seconds=240,
            browser_path="C:/browser.exe",
            headless=True,
        )

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch(
                "stock_expert.cli.refresh_investing_csvs_command",
                side_effect=InvestingCsvError("access challenge"),
            ),
            patch("sys.argv", ["stocks", "refresh-investing-csvs"]),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(cli.main(), 1)

        self.assertIn("access challenge", stderr.getvalue())

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.import_daily_csv_folder_command", return_value="folder") as folder_import,
            patch("sys.argv", ["stocks", "import-daily-folder", "--folder", "data/20260421"]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        folder_import.assert_called_once_with(
            settings=self.settings, folder="data/20260421", allow_market_date_mismatch=False
        )

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.import_daily_csv_folder_command", return_value="folder") as folder_import,
            patch(
                "sys.argv",
                ["stocks", "import-daily-folder", "--folder", "data/20260421", "--allow-market-date-mismatch"],
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        folder_import.assert_called_once_with(
            settings=self.settings, folder="data/20260421", allow_market_date_mismatch=True
        )

    def test_routine_reports_unsafe_daily_csv_without_running_strategy(self) -> None:
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch(
                "stock_expert.cli.import_daily_csv_command",
                side_effect=DailyCsvError("ticker coverage is too low"),
            ),
            patch("stock_expert.cli.daily_summary") as daily_summary,
            patch("sys.argv", ["stocks", "routine", "--date", "2026-08-18"]),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 1)
        self.assertIn("ticker coverage is too low", stderr.getvalue())
        daily_summary.assert_not_called()

    def test_routine_reviews_before_persisting_current_picks(self) -> None:
        calls: list[str] = []

        def record(name: str, result: str):
            def side_effect(*args, **kwargs):
                calls.append(name)
                return result

            return side_effect

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch(
                "stock_expert.cli.ensure_bucketed_default_pilot",
                side_effect=record("initialize", {"status": "active"}),
                create=True,
            ),
            patch(
                "stock_expert.cli.import_daily_csv_command",
                return_value=json.dumps({"ok": True}),
            ),
            patch(
                "stock_expert.cli.daily_summary",
                side_effect=record("daily", "daily"),
            ),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch(
                "stock_expert.cli.review_output",
                side_effect=record("review", "review"),
            ),
            patch(
                "stock_expert.cli.picks_output",
                side_effect=record("picks", "picks"),
            ),
            patch(
                "stock_expert.cli.bucketed_strategy_comparison_output",
                return_value="comparison",
            ),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("sys.argv", ["stocks", "routine", "--date", "2026-04-21"]),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            exit_code = cli.main()

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertLess(calls.index("initialize"), calls.index("review"))
        self.assertLess(calls.index("review"), calls.index("picks"))
        self.assertLess(output.index("Pick List:"), output.index("Review:"))
        self.assertIn("Universe Guardrail:\nuniverse guardrail", output)
        self.assertLess(output.index("Review:"), output.index("Universe Guardrail:"))
        self.universe_guardrail_output.assert_called_once_with(self.settings)

    def test_routine_uses_persisted_review(self) -> None:
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch(
                "stock_expert.cli.ensure_bucketed_default_pilot",
                return_value={"status": "active"},
            ) as ensure_bucketed_default_pilot,
            patch("stock_expert.cli.import_daily_csv_command", return_value=json.dumps({"ok": True})),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market") as market_context_output,
            patch("stock_expert.cli.picks_output", return_value="picks") as picks_output,
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed") as bucketed_strategy_comparison_output,
            patch("stock_expert.cli.downside_risk_output", return_value="downside") as downside_risk_output,
            patch("stock_expert.cli.review_output", return_value="review") as review_output,
            patch("sys.argv", ["stocks", "routine", "--date", "2026-04-21"]),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 0)
        ensure_bucketed_default_pilot.assert_called_once_with(
            self.settings,
            cli.date(2026, 4, 21),
        )
        market_context_output.assert_called_once_with(cli.date(2026, 4, 21))
        bucketed_strategy_comparison_output.assert_called_once_with(
            self.settings,
            cli.date(2026, 4, 21),
            ranking_context=ANY,
        )
        downside_risk_output.assert_called_once_with(
            self.settings,
            cli.date(2026, 4, 21),
            ranking_context=ANY,
        )
        self.assertEqual(
            picks_output.call_args_list,
            [
                unittest.mock.call(
                    self.settings,
                    cli.date(2026, 4, 21),
                    ranking_context=ANY,
                    llm_shadow=ANY,
                ),
            ],
        )
        review_output.assert_called_once_with(
            self.settings,
            cli.date(2026, 4, 21),
            ranking_context=ANY,
        )
        output = stdout.getvalue()
        self.assertIn('"routine": "routine"', output)
        self.assertIn("Pick List:", output)
        self.assertIn("Review:", output)
        self.assertIn("Score-Ranked vs Bucketed Review Comparison:", output)
        self.assertIn("LLM Shadow Pilot:", output)
        self.assertLess(
            output.index("Score-Ranked vs Bucketed Review Comparison:"),
            output.index("LLM Shadow Pilot:"),
        )
        self.assertLess(output.index("LLM Shadow Pilot:"), output.index("Downside Risk Diagnostic:"))
        llm_shadow = picks_output.call_args.kwargs["llm_shadow"]
        self.assertIsInstance(llm_shadow, services.LlmShadowRun)
        self.llm_shadow_pilot_output.assert_called_once_with(
            self.settings,
            cli.date(2026, 4, 21),
            llm_shadow=llm_shadow,
        )
        self.assertIn("Downside Risk Diagnostic:", output)
        self.assertNotIn("No-Chase", output)
        self.assertNotIn("requested_date", output)

    def test_routine_resolves_non_session_date_to_previous_session(self) -> None:
        # 2026-11-07 is a Saturday; its data is Friday 2026-11-06's close.
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.ensure_bucketed_default_pilot") as ensure_bucketed_default_pilot,
            patch(
                "stock_expert.cli.import_daily_csv_command",
                return_value=json.dumps({"ok": True}),
            ) as csv_import,
            patch("stock_expert.cli.daily_summary", return_value="daily") as daily_summary,
            patch("stock_expert.cli.market_context_output", return_value="market") as market_context_output,
            patch("stock_expert.cli.picks_output", return_value="picks") as picks_output,
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("stock_expert.cli.review_output", return_value="review") as review_output,
            patch("sys.argv", ["stocks", "routine", "--date", "2026-11-07"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()

        friday = cli.date(2026, 11, 6)
        self.assertEqual(exit_code, 0)
        csv_import.assert_called_once_with(
            settings=self.settings,
            snapshot_date="2026-11-06",
            data_dir="data",
            allow_market_date_mismatch=False,
        )
        ensure_bucketed_default_pilot.assert_called_once_with(self.settings, friday)
        market_context_output.assert_called_once_with(friday)
        daily_summary.assert_called_once_with(self.settings, friday, ranking_context=ANY)
        review_output.assert_called_once_with(self.settings, friday, ranking_context=ANY)
        picks_output.assert_called_once_with(self.settings, friday, ranking_context=ANY, llm_shadow=ANY)
        header = json.loads(stdout.getvalue().split("\n\n", 1)[0])
        self.assertEqual(header["routine_date"], "2026-11-06")
        self.assertEqual(header["requested_date"], "2026-11-07")
        self.assertIn("2026-11-07 is not an open trading session", stderr.getvalue())
        self.assertIn("resolves to 2026-11-06", stderr.getvalue())
        self.assertNotIn("calendar_warnings", header)

    def run_routine_header(self, requested: str) -> tuple[dict[str, object], str]:
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.ensure_bucketed_default_pilot"),
            patch("stock_expert.cli.import_daily_csv_command", return_value=json.dumps({"ok": True})),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.picks_output", return_value="picks"),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("stock_expert.cli.review_output", return_value="review"),
            patch("sys.argv", ["stocks", "routine", "--date", requested]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(cli.main(), 0)
        return json.loads(stdout.getvalue().split("\n\n", 1)[0]), stderr.getvalue()

    def test_routine_header_warns_when_calendar_year_is_not_confirmed(self) -> None:
        for requested in ("2028-03-03", "2027-12-31"):
            with self.subTest(requested=requested):
                header, stderr = self.run_routine_header(requested)

                self.assertEqual(len(header["calendar_warnings"]), 1)
                self.assertIn("2028", header["calendar_warnings"][0])
                self.assertIn("routine: No confirmed variable-date BIST holidays are recorded for 2028", stderr)

    def test_routine_header_has_no_calendar_warning_for_confirmed_year(self) -> None:
        header, stderr = self.run_routine_header("2026-04-21")

        self.assertEqual(header, {"routine": "routine", "routine_date": "2026-04-21", "import": {"ok": True}})
        self.assertEqual(stderr, "")

    def test_routine_checks_review_evidence_for_the_resolved_date_before_importing(self) -> None:
        calls: list[str] = []
        self.check_review_evidence.side_effect = lambda *args, **kwargs: calls.append("check")

        def record_import(*args, **kwargs):
            calls.append("import")
            return json.dumps({"ok": True})

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.ensure_bucketed_default_pilot"),
            patch("stock_expert.cli.import_daily_csv_command", side_effect=record_import),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.picks_output", return_value="picks"),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("stock_expert.cli.review_output", return_value="review"),
            patch("sys.argv", ["stocks", "routine", "--date", "2026-11-07"]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        self.check_review_evidence.assert_called_once_with(self.settings, cli.date(2026, 11, 6))
        self.assertEqual(calls, ["check", "import"])

    def test_routine_reports_review_conflict_raised_during_review(self) -> None:
        conflict = ReviewEvidenceConflict(
            cli.date(2026, 4, 20),
            cli.date(2026, 4, 21),
            [{"id": 9, "as_of_date": "2026-04-17", "review_date": "2026-04-21"}],
        )
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.ensure_bucketed_default_pilot"),
            patch("stock_expert.cli.import_daily_csv_command", return_value=json.dumps({"ok": True})),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.picks_output", return_value="picks") as picks_output,
            patch("stock_expert.cli.review_output", side_effect=conflict),
            patch("sys.argv", ["stocks", "routine", "--date", "2026-04-21"]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(cli.main(), 1)

        picks_output.assert_not_called()
        self.assertIn("routine: Refusing to persist review 2026-04-20 -> 2026-04-21", stderr.getvalue())


class CliSignalWindowWarningTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"cli_window_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.settings)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def run_routine(
        self,
        snapshot_days: list[str],
        publish: bool = True,
    ) -> tuple[dict[str, object], str, list[str]]:
        # The import is mocked; these runs stand in for the stored snapshots.
        for day in snapshot_days:
            create_snapshot_run(self.settings, cli.date.fromisoformat(day), "daily_csv", "data")
        calls: list[str] = []

        def record_picks(settings, as_of, **kwargs):
            calls.append("picks")
            if publish:
                # Real publication: no prices, so the empty basket is
                # published with its signal-window coverage.
                services.generate_picks(settings, as_of)
            return "picks"

        def record_window(settings, as_of):
            calls.append("signal_window")
            return services.published_signal_window(settings, as_of)

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.cli.check_review_evidence"),
            patch("stock_expert.cli.ensure_bucketed_default_pilot"),
            patch("stock_expert.cli.import_daily_csv_command", return_value=json.dumps({"ok": True})),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.review_output", return_value="review"),
            patch("stock_expert.cli.picks_output", side_effect=record_picks),
            patch("stock_expert.cli.published_signal_window", side_effect=record_window),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("sys.argv", ["stocks", "routine", "--date", "2026-11-18"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(cli.main(), 0)
        return json.loads(stdout.getvalue().split("\n\n", 1)[0]), stderr.getvalue(), calls

    def test_gapped_window_warns_on_stderr_after_publication(self) -> None:
        header, stderr, calls = self.run_routine(
            ["2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-17", "2026-11-18"]
        )

        self.assertEqual(
            stderr,
            "routine: Signal window 2026-11-10 to 2026-11-18 spans missing trading session(s) 2026-11-16; "
            "momentum, volume, fade_then_rechase read non-contiguous bars. Scores are unchanged.\n",
        )
        self.assertEqual(calls, ["picks", "signal_window"])
        self.assertEqual(header, {"routine": "routine", "routine_date": "2026-11-18", "import": {"ok": True}})

    def test_contiguous_window_prints_no_warning(self) -> None:
        header, stderr, calls = self.run_routine(
            ["2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]
        )

        self.assertEqual(stderr, "")
        self.assertEqual(calls, ["picks", "signal_window"])
        self.assertEqual(header, {"routine": "routine", "routine_date": "2026-11-18", "import": {"ok": True}})

    def test_warning_comes_from_the_stored_row_not_a_recomputation(self) -> None:
        # The snapshot dates have a gap, but nothing published a coverage
        # row for 2026-11-18, so there is nothing to warn from.
        header, stderr, calls = self.run_routine(
            ["2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-17", "2026-11-18"],
            publish=False,
        )

        self.assertEqual(stderr, "")
        self.assertEqual(calls, ["picks", "signal_window"])
        self.assertEqual(header, {"routine": "routine", "routine_date": "2026-11-18", "import": {"ok": True}})


class CliReviewEvidenceGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"cli_guard_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.settings)
        self.addCleanup(shutil.rmtree, base_dir, ignore_errors=True)

    def _seed_review(self, signal_date: cli.date, review_date: cli.date) -> int:
        review_id, _ = persist_review_bundle(
            self.settings,
            as_of=signal_date,
            review_date=review_date,
            avg_return=0.02,
            win_rate=0.0,
            picks=[{"ticker": "CCC", "score": 1.0, "open_price": 100.0, "close_price": 102.0}],
            weights=Weights(date=review_date, momentum_weight=0.55, volume_weight=0.45),
            candidate_outcomes=[],
            signal_snapshot_id=None,
        )
        return review_id

    def _seed_signal_picks(self, signal_date: cli.date, review_date: cli.date) -> None:
        # Signal and review snapshots plus a persisted signal-date pick: enough
        # for a persisted review of the pair to write pick results.
        signal_snapshot_id = persist_daily_snapshot(
            self.settings,
            snapshot_date=signal_date,
            source_label="daily_csv",
            source_dir="data",
            market_rows=[],
            price_rows=[
                ("AAA", signal_date, 100.0, 101.0, 1_000_000),
                ("BBB", signal_date, 50.0, 51.0, 1_000_000),
            ],
        )
        persist_daily_snapshot(
            self.settings,
            snapshot_date=review_date,
            source_label="daily_csv",
            source_dir="data",
            market_rows=[],
            price_rows=[
                ("AAA", review_date, 101.0, 106.0, 1_000_000),
                ("BBB", review_date, 51.0, 50.0, 1_000_000),
            ],
        )
        replace_picks_for_date(
            self.settings,
            [PickRow(date=signal_date, ticker="AAA", score=1.0, momentum=0.9, volume=0.8, risk="high")],
            signal_date,
            snapshot_id=signal_snapshot_id,
        )

    def _row_counts(self) -> dict[str, int]:
        with connect(self.settings) as conn:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in (
                    "snapshot_runs",
                    "picks",
                    "weights",
                    "review_runs",
                    "review_pick_results",
                    "candidate_outcomes",
                    "deep_candidate_outcomes",
                    "strategy_pilot_state",
                    "strategy_pilot_sessions",
                )
            }

    def test_review_command_refuses_conflicting_persisted_review(self) -> None:
        review_id = self._seed_review(cli.date(2026, 4, 23), cli.date(2026, 4, 24))
        before = self._row_counts()

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("sys.argv", ["stocks", "review", "--date", "2026-04-24"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn(
            f"review: Refusing to persist review 2026-04-22 -> 2026-04-24: existing review {review_id} "
            "(2026-04-23 -> 2026-04-24) already covers review date 2026-04-24",
            stderr.getvalue(),
        )
        self.assertIn("Use review --date 2026-04-24 --dry-run to inspect.", stderr.getvalue())
        self.assertEqual(self._row_counts(), before)

    def test_review_command_dry_run_ignores_the_guard(self) -> None:
        self._seed_review(cli.date(2026, 4, 23), cli.date(2026, 4, 24))
        before = self._row_counts()

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("sys.argv", ["stocks", "review", "--date", "2026-04-24", "--dry-run"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()),
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 0)
        self.assertTrue(json.loads(stdout.getvalue())["dry_run"])
        self.assertEqual(self._row_counts(), before)

    def test_review_command_refuses_a_non_session_review_date(self) -> None:
        # 2026-11-14 is a Saturday. A snapshot stored under it would let an
        # unguarded review write a review row for the weekend.
        self._seed_signal_picks(cli.date(2026, 11, 13), cli.date(2026, 11, 14))
        before = self._row_counts()

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("sys.argv", ["stocks", "review", "--date", "2026-11-14"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue(),
            "review: Refusing to persist a review for review date 2026-11-14: it is not an open trading session. "
            "Reviews are recorded only on trading sessions.\n",
        )
        self.assertEqual(self._row_counts(), before)

    def test_review_command_dry_run_runs_on_a_non_session_date(self) -> None:
        self._seed_signal_picks(cli.date(2026, 11, 13), cli.date(2026, 11, 14))
        before = self._row_counts()

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("sys.argv", ["stocks", "review", "--date", "2026-11-14", "--dry-run"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()),
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["signal_date"], "2026-11-13")
        self.assertEqual(payload["review_date"], "2026-11-14")
        self.assertEqual(self._row_counts(), before)

    def test_saturday_routine_passes_the_guard_for_the_resolved_friday(self) -> None:
        # The routine resolves 2026-11-07 (Saturday) to Friday 2026-11-06
        # before the guard runs, so the non-session refusal never applies.
        friday = cli.date(2026, 11, 6)
        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch(
                "stock_expert.cli.check_review_evidence",
                wraps=services.check_review_evidence,
            ) as check_review_evidence,
            patch("stock_expert.cli.ensure_bucketed_default_pilot"),
            patch(
                "stock_expert.cli.import_daily_csv_command",
                return_value=json.dumps({"ok": True}),
            ) as csv_import,
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.picks_output", return_value="picks"),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("stock_expert.cli.review_output", return_value="review") as review_output,
            patch("sys.argv", ["stocks", "routine", "--date", "2026-11-07"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 0)
        check_review_evidence.assert_called_once_with(self.settings, friday)
        csv_import.assert_called_once_with(
            settings=self.settings, snapshot_date="2026-11-06", data_dir="data", allow_market_date_mismatch=False
        )
        review_output.assert_called_once_with(self.settings, friday, ranking_context=ANY)
        self.assertNotIn("Refusing", stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue().split("\n\n", 1)[0])["routine_date"], "2026-11-06")

    def test_routine_refuses_conflicting_review_before_importing(self) -> None:
        # Review 136 (2026-11-06 -> 2026-11-07, a Saturday) is stored. The
        # Friday picks and the Monday snapshot are stored as well, so a routine
        # for 2026-11-09 that got past the guard would persist a second review
        # of the Friday basket through the real review_output.
        self._seed_signal_picks(cli.date(2026, 11, 6), cli.date(2026, 11, 9))
        self._seed_review(cli.date(2026, 11, 6), cli.date(2026, 11, 7))
        before = self._row_counts()

        with (
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch(
                "stock_expert.cli.import_daily_csv_command",
                return_value=json.dumps({"ok": True}),
            ) as csv_import,
            patch(
                "stock_expert.cli.ensure_bucketed_default_pilot",
                wraps=services.ensure_bucketed_default_pilot,
            ) as ensure_pilot,
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.picks_output", return_value="picks"),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("stock_expert.cli.review_output", wraps=services.review_output) as review_output,
            patch("sys.argv", ["stocks", "routine", "--date", "2026-11-09"]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()

        self.assertEqual(exit_code, 1)
        csv_import.assert_not_called()
        ensure_pilot.assert_not_called()
        review_output.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("routine: Refusing to persist review 2026-11-06 -> 2026-11-09", stderr.getvalue())
        self.assertEqual(self._row_counts(), before)



class CliRoutineEndToEndTests(unittest.TestCase):
    """The real `routine` over two consecutive sessions, against a temp database.

    Nothing is mocked between the CLI and SQLite: CSV import, ranking, pilot
    publication and the next session's review all run for real. Settings,
    the database and the four CSVs live under `.test_tmp/` and are removed
    afterwards, so `data/stock_expert.db` and the live root CSVs are never
    read or written. The LLM shadow arm has no key and historical dates, and
    the network entry points raise if anything reaches them anyway (#52).
    """

    DAY_ONE = "2026-06-09"
    DAY_TWO = "2026-06-10"
    TICKERS = ("AAAA", "BBBB", "CCCC", "DDDD", "EEEE", "FFFF", "GGGG", "HHHH", "IIII", "JJJJ", "KKKK", "LLLL")
    # Review evidence of the day-one basket (weights is also seeded at the first
    # run); a rerun must leave every row as it is.
    REVIEW_TABLES = (
        "review_runs",
        "review_pick_results",
        "review_missed_mover_results",
        "review_universe_benchmarks",
        "candidate_outcomes",
        "deep_candidate_outcomes",
        "strategy_pilot_sessions",
        "weights",
    )

    def setUp(self) -> None:
        self.base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"cli_e2e_{uuid.uuid4().hex}"
        self.addCleanup(shutil.rmtree, self.base_dir, ignore_errors=True)
        self.settings = Settings(
            base_dir=self.base_dir,
            data_dir=self.base_dir / "data",
            db_path=self.base_dir / "data" / "e2e.db",
            openrouter_api_key=None,
        )
        self.settings.data_dir.mkdir(parents=True)
        self._write_session_csvs("day1", day_index=0)
        self._write_session_csvs("day2", day_index=1)
        # A later same-day refresh of day two with different prices.
        self._write_session_csvs("day2b", day_index=2)
        for patcher in (
            # Belt and braces: if anything bypasses the patched settings, the
            # environment still points at the temp database and carries no key.
            patch.dict(os.environ, {"STOCK_EXPERT_DB_PATH": str(self.settings.db_path), "OPENROUTER_API_KEY": ""}),
            patch("stock_expert.cli.get_settings", return_value=self.settings),
            patch("stock_expert.services.run_rerank", side_effect=AssertionError("LLM rerank must not run")),
            patch("urllib.request.urlopen", side_effect=AssertionError("no network in tests")),
            patch("stock_expert.yahoo.urlopen", side_effect=AssertionError("no network in tests")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write_session_csvs(self, folder: str, day_index: int) -> None:
        # Source symbols (Kod) in every table, so the import never needs a
        # ticker map. Day two shifts prices so the review has real returns.
        target = self.base_dir / folder
        target.mkdir(parents=True)
        tables: dict[str, tuple[list[str], list[list[str]]]] = {
            "fiyat.csv": (["İsim", "Kod", "Son", "Yüksek", "Düşük", "Fark %", "Hac.", "Zaman"], []),
            "performans.csv": (["İsim", "Kod", "Günlük", "Haftalık", "1 Aylık", "YTD", "1 Yıllık"], []),
            "teknik.csv": (["İsim", "Kod", "Saatlik", "Günlük", "Haftalık", "Aylık"], []),
            "temel.csv": (
                ["İsim", "Kod", "Ortalama Hacim (3Ay)", "Piyasa değeri", "Gelir", "Fiyat / Kazanç Oranı", "Beta"],
                [],
            ),
        }

        def tr(value: float) -> str:
            return f"{value:.2f}".replace(".", ",")

        # After-close Zaman: the session the folder holds (day two and its refresh share it).
        zaman = "09/06" if day_index == 0 else "10/06"

        for index, ticker in enumerate(self.TICKERS):
            name = f"Company {ticker}"
            change = (index - 4) * 1.1 + (2.0 if day_index and index % 3 == 0 else 0.0)
            last = self._last_price(ticker, day_index)
            tables["fiyat.csv"][1].append(
                [name, ticker, tr(last), tr(last * 1.03), tr(last * 0.97), f"{tr(change)}%", f"{20 + index},5M", zaman]
            )
            tables["performans.csv"][1].append([name, ticker, tr(change), tr(change * 1.5), tr(change * 3), "10,00", "20,00"])
            tables["teknik.csv"][1].append([name, ticker, "Al", "Güçlü Al" if index % 2 else "Al", "Nötr", "Al"])
            tables["temel.csv"][1].append([name, ticker, "15,5M", "12,02Mlr", "2,10B", "12,77", "0,90"])
        for filename, (headers, rows) in tables.items():
            with (target / filename).open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(headers)
                writer.writerows(rows)

    def _last_price(self, ticker: str, day_index: int) -> float:
        return 50 + self.TICKERS.index(ticker) * 3 + day_index

    def _run(self, *argv: str) -> tuple[int, str, str]:
        with (
            patch("sys.argv", ["stocks", *argv]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            exit_code = cli.main()
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def _routine(self, day: str, folder: str) -> tuple[int, str, str]:
        return self._run("routine", "--date", day, "--data-dir", folder)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            return conn.execute(sql, params).fetchall()

    def _pilot_evidence(self) -> tuple[list[tuple], list[tuple]]:
        # updated_at is a write timestamp, not evidence; the rest must not move.
        return (
            self._rows("SELECT * FROM strategy_pilot_picks WHERE signal_snapshot_id = 1 ORDER BY strategy, ticker"),
            self._rows(
                "SELECT pilot_name, status, started_signal_date, completed_sessions, bucketed_session_wins, "
                "score_compounded_return, bucketed_compounded_return, compounded_edge, momentum_weight, "
                "volume_weight, decision_reason FROM strategy_pilot_state"
            ),
        )

    def _dump(self) -> dict[str, list[tuple]]:
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            return {table: sorted(conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr) for table in tables}

    def _set_zaman(self, folder: str, value: str) -> None:
        path = self.base_dir / folder / "fiyat.csv"
        text = path.read_text(encoding="utf-8-sig").replace(",09/06", f",{value}")
        path.write_text(text, encoding="utf-8-sig")

    def test_routine_refuses_a_bundle_from_another_market_date_until_overridden(self) -> None:
        # Day-one CSVs whose Zaman says the next session: the snapshot would be misdated.
        self._set_zaman("day1", "10/06")

        exit_code, _, stderr = self._routine(self.DAY_ONE, "day1")

        self.assertEqual(exit_code, 1)
        self.assertIn("market date at 2026-06-10", stderr)
        self.assertIn("--allow-market-date-mismatch", stderr)
        self.assertEqual(self._rows("SELECT COUNT(*) FROM snapshot_runs"), [(0,)])

        exit_code, _, stderr = self._run(
            "routine", "--date", self.DAY_ONE, "--data-dir", "day1", "--allow-market-date-mismatch"
        )

        self.assertEqual(exit_code, 0, stderr)
        self.assertEqual(
            self._rows("SELECT snapshot_date, market_date, market_date_override, skipped_stale_count FROM snapshot_runs"),
            [("2026-06-09", "2026-06-10", 1, 0)],
        )

    def test_each_routine_initializes_the_schema_exactly_once(self) -> None:
        # init_db runs once per process at the CLI entry point, never inside a
        # getter or writer (#53). _apply_versioned_migrations is only reached
        # through init_db, so it counts real initializations whatever name a
        # module imported init_db under.
        for day, folder in ((self.DAY_ONE, "day1"), (self.DAY_TWO, "day2")):
            with self.subTest(day=day):
                with (
                    patch("stock_expert.cli.init_db", wraps=database.init_db) as cli_init,
                    patch(
                        "stock_expert.database._apply_versioned_migrations",
                        wraps=database._apply_versioned_migrations,
                    ) as migrations,
                ):
                    exit_code, _, stderr = self._routine(day, folder)
                self.assertEqual(exit_code, 0, stderr)
                cli_init.assert_called_once_with(self.settings)
                self.assertEqual(migrations.call_count, 1)
        self.assertEqual(self._rows("SELECT COUNT(*) FROM review_runs"), [(1,)])

    def test_two_sessions_publish_review_and_rerun_without_rewriting_evidence(self) -> None:
        # Day one: import, publish the operational basket and both pilot arms.
        exit_code, stdout, stderr = self._routine(self.DAY_ONE, "day1")
        self.assertEqual(exit_code, 0, stderr)
        self.assertIn('"routine_date": "2026-06-09"', stdout)
        self.assertIn('"target_trade_date": "2026-06-10"', stdout)
        self.assertIn("no operational snapshot is stored for the previous trading session 2026-06-08", stderr)

        self.assertEqual(
            self._rows("SELECT id, snapshot_date, source_label, rows_read FROM snapshot_runs"),
            [(1, self.DAY_ONE, "daily_csv", len(self.TICKERS))],
        )
        day_one_picks = self._rows("SELECT ticker, snapshot_id FROM picks WHERE date = ? ORDER BY ticker", (self.DAY_ONE,))
        self.assertEqual(len(day_one_picks), 5)
        self.assertEqual({snapshot_id for _, snapshot_id in day_one_picks}, {1})
        self.assertEqual(
            self._rows(
                "SELECT strategy, COUNT(*), MIN(target_trade_date) FROM strategy_pilot_picks "
                "WHERE signal_snapshot_id = 1 GROUP BY strategy ORDER BY strategy"
            ),
            [("bucketed", 5, self.DAY_TWO), ("score_ranked", 5, self.DAY_TWO)],
        )
        self.assertEqual(self._rows("SELECT status FROM signal_window_coverage"), [("contiguous",)])
        self.assertEqual(self._rows("SELECT COUNT(*) FROM review_runs"), [(0,)])
        self.assertEqual(self._rows("SELECT COUNT(*) FROM llm_strategy_runs"), [(0,)])
        day_one_basket = self._rows("SELECT * FROM picks WHERE date = ? ORDER BY ticker", (self.DAY_ONE,))

        # Day two: the prior basket is reviewed and persisted before the new
        # basket is published. Record the review rows the moment picks run.
        real_picks_output = cli.picks_output
        reviews_seen_at_publication: list[list[tuple]] = []

        def picks_after_review(*args, **kwargs):
            reviews_seen_at_publication.append(self._rows("SELECT as_of_date, review_date FROM review_runs"))
            self.assertEqual(self._rows("SELECT COUNT(*) FROM picks WHERE date = ?", (self.DAY_TWO,)), [(0,)])
            return real_picks_output(*args, **kwargs)

        with patch("stock_expert.cli.picks_output", side_effect=picks_after_review):
            exit_code, stdout, stderr = self._routine(self.DAY_TWO, "day2")
        self.assertEqual(exit_code, 0, stderr)
        self.assertEqual(reviews_seen_at_publication, [[(self.DAY_ONE, self.DAY_TWO)]])
        # The reporting-only variant (#65) prints with the existing comparison.
        self.assertLess(
            stdout.index("Score-Ranked vs Bucketed Review Comparison:"),
            stdout.index('"name": "no_stretched_penalty_no_technical_boost"'),
        )
        # So do the alternative bucket slot allocations (#91).
        for name in ("bucket_slots_current", "bucket_slots_1_2_2", "bucket_slots_0_3_2"):
            self.assertIn(f'"name": "{name}"', stdout)
        # So does the capped vs full-size basket comparison (#93).
        self.assertLess(
            stdout.index("Score-Ranked vs Bucketed Review Comparison:"),
            stdout.index('"cap_comparison": {'),
        )

        review = self._rows("SELECT id, as_of_date, review_date, signal_snapshot_id, pick_count FROM review_runs")
        self.assertEqual(review, [(1, self.DAY_ONE, self.DAY_TWO, 1, 5)])
        reviewed = self._rows("SELECT ticker, open_price, close_price FROM review_pick_results ORDER BY ticker")
        self.assertEqual([ticker for ticker, _, _ in reviewed], [ticker for ticker, _ in day_one_picks])
        # Point in time: each close is the day-two CSV price, never day one's.
        for ticker, _, close_price in reviewed:
            self.assertAlmostEqual(close_price, self._last_price(ticker, day_index=1))
        pilot_outcomes = self._rows(
            "SELECT ticker, review_date, close_price FROM strategy_pilot_picks WHERE signal_snapshot_id = 1"
        )
        self.assertEqual(len(pilot_outcomes), 10)
        for ticker, review_date, close_price in pilot_outcomes:
            self.assertEqual(review_date, self.DAY_TWO)
            self.assertAlmostEqual(close_price, self._last_price(ticker, day_index=1))
        self.assertEqual(self._rows("SELECT review_snapshot_id FROM review_universe_benchmarks"), [(2,)])
        self.assertEqual(
            self._rows(
                "SELECT strategy, is_complete, evaluated_count FROM strategy_pilot_sessions "
                "WHERE signal_snapshot_id = 1 ORDER BY strategy"
            ),
            [("bucketed", 1, 5), ("score_ranked", 1, 5)],
        )
        self.assertEqual(self._rows("SELECT COUNT(*) FROM review_universe_benchmarks"), [(1,)])
        self.assertEqual(
            self._rows("SELECT COUNT(*), MIN(snapshot_id) FROM picks WHERE date = ?", (self.DAY_TWO,)),
            [(5, 2)],
        )
        # The reviewed basket itself is untouched.
        self.assertEqual(self._rows("SELECT * FROM picks WHERE date = ? ORDER BY ticker", (self.DAY_ONE,)), day_one_basket)
        self.assertEqual(self._rows("SELECT COUNT(*) FROM llm_strategy_runs"), [(0,)])

        # A same-day rerun from refreshed CSVs with different prices records a
        # new snapshot (imports are never overwritten) and republishes the
        # unreviewed day-two basket, but leaves every review row, the pilot
        # outcomes and the reviewed basket as they were.
        before_rerun = self._dump()
        pilot_rows_before = self._pilot_evidence()
        exit_code, _, stderr = self._routine(self.DAY_TWO, "day2b")
        self.assertEqual(exit_code, 0, stderr)
        after_rerun = self._dump()
        for table in self.REVIEW_TABLES:
            with self.subTest(table=table):
                self.assertEqual(after_rerun[table], before_rerun[table])
        self.assertEqual(self._pilot_evidence(), pilot_rows_before)
        for ticker, _, close_price in self._rows(
            "SELECT ticker, open_price, close_price FROM review_pick_results"
        ):
            self.assertAlmostEqual(close_price, self._last_price(ticker, day_index=1))
        # Picks are kept per snapshot: snapshot 2's basket stays as published
        # and snapshot 3 gets its own.
        self.assertEqual(
            self._rows("SELECT snapshot_id, COUNT(*) FROM picks WHERE date = ? GROUP BY snapshot_id", (self.DAY_TWO,)),
            [(2, 5), (3, 5)],
        )
        self.assertEqual(
            [row for row in after_rerun["picks"] if row[0] == 2],
            [row for row in before_rerun["picks"] if row[0] == 2],
        )
        self.assertEqual(self._rows("SELECT * FROM picks WHERE date = ? ORDER BY ticker", (self.DAY_ONE,)), day_one_basket)
        self.assertEqual(
            self._rows("SELECT id, snapshot_date FROM snapshot_runs ORDER BY id"),
            [(1, self.DAY_ONE), (2, self.DAY_TWO), (3, self.DAY_TWO)],
        )

        # review --dry-run writes nothing at all.
        before_dry_run = self._dump()
        exit_code, stdout, stderr = self._run("review", "--date", self.DAY_TWO, "--dry-run")
        self.assertEqual(exit_code, 0, stderr)
        self.assertIn('"dry_run": true', stdout)
        self.assertIn('"name": "no_stretched_penalty_no_technical_boost"', stdout)
        self.assertEqual(self._dump(), before_dry_run)


if __name__ == "__main__":
    unittest.main()
