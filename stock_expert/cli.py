from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from stock_expert.config import get_settings
from stock_expert.daily_csv import DailyCsvError, import_daily_csv_command, import_daily_csv_folder_command
from stock_expert.database import init_db
from stock_expert.datastore import DatastoreFileError, import_datastore_command
from stock_expert.investing_csv import InvestingCsvError, refresh_investing_csvs_command
from stock_expert.services import (
    LlmShadowRun,
    RankingContext,
    ReviewEvidenceConflict,
    bucketed_strategy_comparison_output,
    check_review_evidence,
    coverage_output,
    daily_summary,
    downside_risk_output,
    ensure_bucketed_default_pilot,
    llm_shadow_pilot_output,
    market_context_output,
    picks_output,
    published_signal_window,
    review_output,
    routine_session_coverage_warnings,
    session_coverage,
    universe_guardrail_output,
)
from stock_expert.signal_window import signal_window_warning
from stock_expert.trading_calendar import (
    calendar_coverage_warnings,
    is_trading_session,
    next_trading_session,
    previous_trading_session,
)
from stock_expert.yahoo import YahooRefusedError, download_ohlcv_command, import_ohlcv_excel_command


def _add_market_date_override(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-market-date-mismatch",
        action="store_true",
        help=(
            "Store the bundle even when the fiyat.csv Zaman market date differs from the signal date "
            "or cannot be read; use only after checking the date by hand (recorded in provenance)"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stocks", description="BIST intraday stock advisor MVP")
    subparsers = parser.add_subparsers(dest="command", required=True)

    for command_name in ("daily", "picks", "review"):
        command_parser = subparsers.add_parser(command_name)
        command_parser.add_argument(
            "--date",
            dest="as_of",
            default=date.today().isoformat(),
            help="As-of date in YYYY-MM-DD format",
        )
        if command_name in {"picks", "review"}:
            command_parser.add_argument(
                "--dry-run",
                action="store_true",
                help="Compute output without writing picks, signals, weights, or review rows",
            )

    download_parser = subparsers.add_parser("download-ohlcv", help="Download OHLCV history from Yahoo Finance")
    download_parser.add_argument(
        "--tickers",
        nargs="+",
        required=True,
        help="One or more BIST tickers, with or without the .IS suffix",
    )
    download_parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Number of calendar days to download, default is 30",
    )
    download_parser.add_argument(
        "--output",
        default="data/yahoo_ohlcv.csv",
        help="CSV output path under data/, not a live Investing.com CSV",
    )
    download_parser.add_argument(
        "--import-db",
        action="store_true",
        help="Also import ticker, date, open_price, close_price, volume into SQLite",
    )
    download_parser.add_argument(
        "--pause-seconds",
        type=float,
        default=1.0,
        help="Pause between ticker requests, default is 1.0 second",
    )
    download_parser.add_argument(
        "--max-retries",
        type=int,
        default=4,
        help="Maximum retry attempts per ticker on rate limiting or transient errors",
    )
    bulk_parser = subparsers.add_parser("import-ohlcv-excel", help="Bulk import Yahoo OHLCV using ticker codes from an Excel workbook")
    bulk_parser.add_argument("--input", default="data/sirketler.xlsx", help="Excel input path relative to the project root")
    bulk_parser.add_argument("--start-date", required=True, help="Start date in YYYY-MM-DD format")
    bulk_parser.add_argument("--end-date", required=True, help="End date in YYYY-MM-DD format")
    bulk_parser.add_argument("--pause-seconds", type=float, default=1.5, help="Pause between ticker requests")
    bulk_parser.add_argument("--max-retries", type=int, default=5, help="Max retries per ticker")
    bulk_parser.add_argument("--batch-size", type=int, default=25, help="Pause after each batch of tickers")
    bulk_parser.add_argument("--batch-pause-seconds", type=float, default=20.0, help="Pause between batches")
    datastore_parser = subparsers.add_parser(
        "import-datastore-prices",
        help="Capture open-to-close returns from Borsa Istanbul DataStore end-of-day files you downloaded",
    )
    datastore_parser.add_argument(
        "--input", nargs="+", required=True, help="PP_GUNSONUFIYATHACIM CSV files, or folders holding them"
    )
    datastore_parser.add_argument("--dry-run", action="store_true", help="Report what would be captured without writing")
    csv_parser = subparsers.add_parser("import-daily-csv", help="Import daily snapshot CSV files from the data folder")
    csv_parser.add_argument("--date", dest="as_of", required=True, help="Snapshot date in YYYY-MM-DD format")
    csv_parser.add_argument("--data-dir", default="data", help="Directory containing fiyat/performans/teknik/temel csv files")
    _add_market_date_override(csv_parser)
    refresh_parser = subparsers.add_parser(
        "refresh-investing-csvs",
        help="Refresh the four live CSV files from the rendered Investing.com Türkiye stock tables",
    )
    refresh_parser.add_argument("--data-dir", default="data", help="Destination directory for the four CSV files")
    refresh_parser.add_argument("--min-rows", type=int, default=500, help="Minimum rows required in every table")
    refresh_parser.add_argument(
        "--max-more-clicks",
        type=int,
        default=12,
        help="Safety limit for Daha Fazla clicks on each tab",
    )
    refresh_parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=180,
        help="Maximum browser wait, including time for a user-completed access challenge",
    )
    refresh_parser.add_argument("--browser", help="Optional Edge or Chrome executable path")
    refresh_parser.add_argument(
        "--headless",
        action="store_true",
        help="Run without a visible browser; visible mode is more reliable for access challenges",
    )
    folder_parser = subparsers.add_parser("import-daily-folder", help="Import a dated folder containing the four daily CSV files")
    folder_parser.add_argument("--folder", required=True, help="Folder path relative to the project root, e.g. data/20260408")
    _add_market_date_override(folder_parser)
    routine_parser = subparsers.add_parser(
        "routine",
        help="Import live CSV files, summarize market, run persisted picks/review, and report diagnostics",
    )
    routine_parser.add_argument(
        "--date",
        dest="as_of",
        default=date.today().isoformat(),
        help=(
            "Snapshot date in YYYY-MM-DD format, default is today; "
            "a weekend or holiday resolves to the previous trading session"
        ),
    )
    routine_parser.add_argument("--data-dir", default="data", help="Directory containing the four live csv files")
    _add_market_date_override(routine_parser)
    coverage_parser = subparsers.add_parser(
        "coverage",
        help="Read-only report of missing sessions, unreviewed baskets, and non-session snapshots",
    )
    coverage_parser.add_argument(
        "--date",
        dest="as_of",
        default=date.today().isoformat(),
        help="As-of date in YYYY-MM-DD format, default is today",
    )
    coverage_parser.add_argument(
        "--from",
        dest="start",
        default=None,
        help="Start date in YYYY-MM-DD format, default is the earliest operational snapshot",
    )
    return parser


def _uses_database(args: argparse.Namespace) -> bool:
    if args.command == "refresh-investing-csvs":
        return False
    if args.command == "download-ohlcv":
        return bool(args.import_db)
    return True


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args()
    settings = get_settings()
    if _uses_database(args):
        # The only schema creation and migration point for a CLI process (#53);
        # every getter and writer below assumes the schema is current.
        init_db(settings)

    if args.command == "daily":
        as_of = date.fromisoformat(args.as_of)
        print(daily_summary(settings, as_of))
        return 0
    if args.command == "picks":
        as_of = date.fromisoformat(args.as_of)
        print(
            picks_output(
                settings,
                as_of,
                dry_run=args.dry_run,
            )
        )
        return 0
    if args.command == "review":
        as_of = date.fromisoformat(args.as_of)
        try:
            review = review_output(
                settings,
                as_of,
                dry_run=args.dry_run,
            )
        except ReviewEvidenceConflict as exc:
            print(f"review: {exc}", file=sys.stderr)
            return 1
        print(review)
        return 0
    if args.command == "download-ohlcv":
        try:
            print(
                download_ohlcv_command(
                    settings=settings,
                    tickers=args.tickers,
                    days=args.days,
                    output_path=args.output,
                    import_db=args.import_db,
                    pause_seconds=args.pause_seconds,
                    max_retries=args.max_retries,
                )
            )
        except YahooRefusedError as exc:
            print(f"download-ohlcv: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "import-ohlcv-excel":
        try:
            print(
                import_ohlcv_excel_command(
                    settings=settings,
                    input_path=args.input,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    pause_seconds=args.pause_seconds,
                    max_retries=args.max_retries,
                    batch_size=args.batch_size,
                    batch_pause_seconds=args.batch_pause_seconds,
                )
            )
        except YahooRefusedError as exc:
            print(f"import-ohlcv-excel: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "import-datastore-prices":
        try:
            print(import_datastore_command(settings, args.input, dry_run=args.dry_run))
        except DatastoreFileError as exc:
            print(f"import-datastore-prices: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "import-daily-csv":
        try:
            print(
                import_daily_csv_command(
                    settings=settings,
                    snapshot_date=args.as_of,
                    data_dir=args.data_dir,
                    allow_market_date_mismatch=args.allow_market_date_mismatch,
                )
            )
        except DailyCsvError as exc:
            print(f"import-daily-csv: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "refresh-investing-csvs":
        try:
            print(
                refresh_investing_csvs_command(
                    settings=settings,
                    data_dir=args.data_dir,
                    min_rows=args.min_rows,
                    max_more_clicks=args.max_more_clicks,
                    timeout_seconds=args.timeout_seconds,
                    browser_path=args.browser,
                    headless=args.headless,
                )
            )
        except (InvestingCsvError, ValueError) as exc:
            print(f"refresh-investing-csvs: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "import-daily-folder":
        try:
            print(
                import_daily_csv_folder_command(
                    settings=settings,
                    folder=args.folder,
                    allow_market_date_mismatch=args.allow_market_date_mismatch,
                )
            )
        except DailyCsvError as exc:
            print(f"import-daily-folder: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "coverage":
        try:
            as_of = date.fromisoformat(args.as_of)
            start = date.fromisoformat(args.start) if args.start else None
            report = session_coverage(settings, as_of, start)
        except ValueError as exc:
            print(f"coverage: {exc}", file=sys.stderr)
            return 1
        print(coverage_output(report))
        return 0
    if args.command == "routine":
        requested = date.fromisoformat(args.as_of)
        # A weekend or holiday run holds the previous session's close, so it
        # must not be stored as a signal date of its own.
        as_of = requested if is_trading_session(requested) else previous_trading_session(requested)
        routine_header = {"routine": args.command, "routine_date": as_of.isoformat()}
        if as_of != requested:
            routine_header["requested_date"] = requested.isoformat()
            print(
                f"{args.command}: {requested.isoformat()} is not an open trading session; "
                f"the signal date resolves to {as_of.isoformat()}.",
                file=sys.stderr,
            )
        calendar_warnings = calendar_coverage_warnings(as_of, next_trading_session(as_of))
        if calendar_warnings:
            routine_header["calendar_warnings"] = calendar_warnings
            for warning in calendar_warnings:
                print(f"{args.command}: {warning}", file=sys.stderr)
        # The routine persists the review for as_of. Refuse before importing
        # a snapshot when that review would contradict stored evidence.
        try:
            check_review_evidence(settings, as_of)
        except ReviewEvidenceConflict as exc:
            print(f"{args.command}: {exc}", file=sys.stderr)
            return 1
        ranking_context = RankingContext()
        try:
            import_result = json.loads(
                import_daily_csv_command(
                    settings=settings,
                    snapshot_date=as_of.isoformat(),
                    data_dir=args.data_dir,
                    allow_market_date_mismatch=args.allow_market_date_mismatch,
                )
            )
        except DailyCsvError as exc:
            print(f"{args.command}: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({**routine_header, "import": import_result}, indent=2))
        print()
        print("Market Context:")
        print(market_context_output(as_of))
        print()
        ensure_bucketed_default_pilot(settings, as_of)
        daily_output = daily_summary(
            settings,
            as_of,
            ranking_context=ranking_context,
        )
        try:
            persisted_review_output = review_output(
                settings,
                as_of,
                ranking_context=ranking_context,
            )
        except ReviewEvidenceConflict as exc:
            print(f"{args.command}: {exc}", file=sys.stderr)
            return 1
        # Read-only gap warnings (issue #44): a missing previous session or an
        # unreviewed older basket. They never change the review or the picks.
        try:
            coverage_warnings = routine_session_coverage_warnings(settings, as_of)
        except Exception as exc:  # evidence only; never stop the routine
            coverage_warnings = [f"session coverage check failed ({type(exc).__name__}: {exc}); continuing."]
        for coverage_warning in coverage_warnings:
            print(f"{args.command}: {coverage_warning}", file=sys.stderr)
        # Opt-in LLM shadow arm (issue #66): only the routine passes this, so
        # `picks`, `daily`, and dry runs never call the model.
        llm_shadow = LlmShadowRun()
        pick_list_output = picks_output(
            settings,
            as_of,
            ranking_context=ranking_context,
            llm_shadow=llm_shadow,
        )
        # Evidence only: the basket above was published unchanged. Warn from
        # the coverage row stored with it; no row means no warning.
        window_warning = signal_window_warning(published_signal_window(settings, as_of))
        if window_warning:
            print(f"{args.command}: {window_warning}", file=sys.stderr)
        print(daily_output)
        print()
        print("Pick List:")
        print(pick_list_output)
        print()
        print("Review:")
        print(persisted_review_output)
        print()
        print("Universe Guardrail:")
        print(universe_guardrail_output(settings))
        print()
        print("Score-Ranked vs Bucketed Review Comparison:")
        print(
            bucketed_strategy_comparison_output(
                settings,
                as_of,
                ranking_context=ranking_context,
            )
        )
        print()
        print("LLM Shadow Pilot:")
        print(llm_shadow_pilot_output(settings, as_of, llm_shadow=llm_shadow))
        print()
        print("Downside Risk Diagnostic:")
        print(downside_risk_output(settings, as_of, ranking_context=ranking_context))
        return 0

    parser.error(f"Unsupported command: {args.command}")
    return 2
