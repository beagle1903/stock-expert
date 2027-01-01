"""Secondary Yahoo open-to-close return for reviews and pilot arms (GitHub issue #50).

Real temporary SQLite databases under .test_tmp, seeded with daily_csv
snapshots like the LLM shadow pilot tests. No network.
"""

from __future__ import annotations

import shutil
import sqlite3
import unittest
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from stock_expert.config import Settings
from stock_expert.database import (
    SCHEMA_VERSION,
    YAHOO_OHLCV_SOURCE,
    capture_open_close_returns,
    connect,
    create_snapshot_run,
    init_db,
    open_close_capture_status,
    persist_daily_snapshot,
    persist_yahoo_prices,
    upsert_prices,
)
from stock_expert.open_close import (
    check_open_close_bar,
    gap_contribution,
    open_close_return,
    open_close_summary,
    pick_open_close,
)
from stock_expert.pilot import PILOT_NAME
from stock_expert.services import generate_picks, rank_candidates, review_output
from stock_expert.web_api import load_review_by_id, load_strategy_evidence, load_strategy_playback

SEED_DAYS = [date(2026, 11, day) for day in (11, 12, 13, 16, 17, 18)]
SIGNAL_DATE = date(2026, 11, 18)
TRADE_DATE = date(2026, 11, 19)
TICKERS = [f"T{index}" for index in range(8)]


def _captured(otc_return: float, snapshot_id: int = 7, source: str = YAHOO_OHLCV_SOURCE) -> dict[str, object]:
    return {
        "otc_return_pct": otc_return,
        "otc_open_price": 10.0,
        "otc_close_price": 10.0 * (1 + otc_return),
        "otc_source_label": source,
        "otc_source_snapshot_id": snapshot_id,
    }


class OpenCloseMathTests(unittest.TestCase):
    def test_open_to_close_and_gap(self) -> None:
        self.assertEqual(open_close_return(10.0, 10.5), 0.05)
        self.assertEqual(open_close_return(20.0, 19.0), -0.05)
        # Primary +6% (previous close to close) with a +5% session: 1 point of gap.
        self.assertEqual(gap_contribution(0.06, 0.05), 0.01)
        self.assertEqual(gap_contribution(-0.02, 0.01), -0.03)
        with self.assertRaises(ValueError):
            open_close_return(0.0, 1.0)

    def test_pick_reports_not_captured_without_a_row(self) -> None:
        for row in (None, {"otc_return_pct": None}):
            item = pick_open_close(0.04, row)
            self.assertEqual(item["status"], "not_captured")
            self.assertIsNone(item["returnPct"])
            self.assertIsNone(item["gapContribution"])
            self.assertIsNone(item["source"])

    def test_pick_carries_source_label_and_gap(self) -> None:
        item = pick_open_close(0.07, _captured(0.03, snapshot_id=42))
        self.assertEqual(item["status"], "captured")
        self.assertEqual(item["source"], "yahoo_ohlcv")
        self.assertEqual(item["sourceSnapshotId"], 42)
        self.assertEqual(item["returnPct"], 0.03)
        self.assertEqual(item["gapContribution"], 0.04)

    def test_summary_statuses_average_captured_picks_only(self) -> None:
        self.assertEqual(open_close_summary([])["status"], "not_captured")
        missing = pick_open_close(0.10, None)
        none = open_close_summary([(0.10, missing)])
        self.assertEqual(none["status"], "not_captured")
        self.assertIsNone(none["averageReturn"])
        self.assertIsNone(none["gapContribution"])

        partial = open_close_summary(
            [(0.06, pick_open_close(0.06, _captured(0.02))), (0.10, missing)]
        )
        self.assertEqual(partial["status"], "partial")
        self.assertEqual((partial["capturedCount"], partial["pickCount"]), (1, 2))
        # The primary average is over the same captured pick, not the whole basket.
        self.assertEqual(partial["primaryAverageReturn"], 0.06)
        self.assertEqual(partial["averageReturn"], 0.02)
        self.assertEqual(partial["gapContribution"], 0.04)

        full = open_close_summary(
            [(0.06, pick_open_close(0.06, _captured(0.02))), (0.00, pick_open_close(0.0, _captured(-0.02)))]
        )
        self.assertEqual(full["status"], "captured")
        self.assertEqual((none["source"], full["source"]), (None, "yahoo_ohlcv"))
        mixed = open_close_summary(
            [
                (0.06, pick_open_close(0.06, _captured(0.02))),
                (0.00, pick_open_close(0.0, _captured(-0.02, source="bist_datastore"))),
            ]
        )
        self.assertEqual(mixed["source"], "bist_datastore+yahoo_ohlcv")
        self.assertEqual(full["averageReturn"], 0.0)
        self.assertEqual(full["primaryAverageReturn"], 0.03)
        self.assertEqual(full["gapContribution"], 0.03)


class BarCheckTests(unittest.TestCase):
    """check_open_close_bar: stored previous close 10.00, stored close 10.50 (+5%) (#121)."""

    def _check(self, close: float, previous: float | None = None) -> str:
        return check_open_close_bar(10.0, 10.5, close, previous).status

    def test_a_matching_close_agrees_within_half_a_percent(self) -> None:
        for close in (10.5, 10.5 * 1.0049, 10.5 * 0.9951):
            self.assertEqual(self._check(close), "close_match")
        for close in (10.5 * 1.0051, 10.5 * 0.9949):
            self.assertEqual(self._check(close), "disagrees")

    def test_an_adjusted_bar_agrees_through_its_daily_return(self) -> None:
        # Split 5:1 and a 3% dividend adjustment both scale the two closes alike.
        for factor in (5.0, 1.03):
            self.assertEqual(self._check(10.5 / factor, 10.0 / factor), "return_match")
        self.assertAlmostEqual(check_open_close_bar(10.0, 10.5, 2.1, 2.0).price_ratio, 0.2)
        # Splits and dividends lower old prices; a reverse split is refused too.
        self.assertEqual(self._check(21.0, 20.0), "disagrees")
        # Without an earlier bar the scale cannot be checked.
        self.assertEqual(self._check(2.1), "disagrees")

    def test_a_different_return_disagrees_within_a_quarter_percent(self) -> None:
        self.assertEqual(self._check(2.1 * 1.002, 2.0), "return_match")
        self.assertEqual(self._check(2.1 * 1.003, 2.0), "disagrees")
        # A pre-close stored price is off in level and in return alike.
        self.assertEqual(self._check(10.7, 10.0), "disagrees")

    def test_missing_stored_prices_cannot_be_checked(self) -> None:
        self.assertEqual(check_open_close_bar(None, None, 10.5, 10.0).status, "no_stored_price")


class OpenCloseReviewTestCase(unittest.TestCase):
    def _settings(self, name: str) -> Settings:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"otc_{name}_{uuid.uuid4().hex}"
        settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(settings)
        return settings

    def _seed(self, settings: Settings) -> None:
        for position, day in enumerate(SEED_DAYS):
            rows = []
            for index in range(8):
                close = 10.0 + position * (0.15 + 0.05 * index) + (0.4 if index % 3 == 0 and position == 5 else 0.0)
                rows.append(
                    (f"T{index}", day, close - 0.05 * (index % 4), close, 1_000_000.0 * (1 + (position * index) % 5))
                )
            persist_daily_snapshot(settings, day, "daily_csv", "data", [], rows)

    def _seed_review_day(self, settings: Settings) -> None:
        persist_daily_snapshot(
            settings,
            TRADE_DATE,
            "daily_csv",
            "data",
            [],
            [(ticker, TRADE_DATE, 10.0, 10.0 * (1.0 + 0.01 * (index - 3)), 2_000_000.0) for index, ticker in enumerate(TICKERS)],
        )

    def _stored_close(self, ticker: str) -> float:
        """The review-day close that _seed_review_day stores for the ticker."""
        return 10.0 * (1.0 + 0.01 * (TICKERS.index(ticker) - 3))

    def _wild_yahoo(
        self, settings: Settings, days: list[date], scale: float = 1.0, agree: bool = True
    ) -> None:
        """Yahoo bars that would reorder every ranking if they leaked in.

        With ``agree`` the review-day close matches the stored one, as a bar must
        to be captured (#121); its open and volume, and every other day, stay wild.
        """
        rows = []
        for day in days:
            for index, ticker in enumerate(TICKERS):
                open_price = 50.0 + index
                close_price = open_price * (1.0 + scale * 0.02 * (7 - index))
                if agree and day == TRADE_DATE:
                    close_price = self._stored_close(ticker)
                    open_price = close_price / (1.0 + scale * 0.02 * (7 - index))
                rows.append((ticker, day, open_price, close_price, 9e9))
            rows.append(("ZZZ", day, 1.0, 9.0, 9e9))
        persist_yahoo_prices(settings, rows)

    def _review_flow(self, settings: Settings) -> None:
        generate_picks(settings, SIGNAL_DATE)
        self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)

    def _rows(self, settings: Settings, sql: str) -> list[tuple]:
        with connect(settings) as conn:
            return [tuple(row) for row in conn.execute(sql)]

    def _primary_evidence(self, settings: Settings) -> dict[str, list[tuple]]:
        return {
            "picks": self._rows(settings, "SELECT date, ticker, score, momentum, volume, risk FROM picks ORDER BY date, ticker"),
            "pilot_picks": self._rows(
                settings,
                "SELECT pilot_name, signal_date, strategy, ticker, selection_rank, candidate_rank, score, "
                "selection_bucket, review_date, open_price, close_price, return_pct, won "
                "FROM strategy_pilot_picks ORDER BY pilot_name, strategy, ticker",
            ),
            "pilot_sessions": self._rows(
                settings,
                "SELECT pilot_name, signal_date, review_date, strategy, pick_count, evaluated_count, wins, "
                "avg_return, is_complete FROM strategy_pilot_sessions ORDER BY pilot_name, strategy",
            ),
            "pilot_state": self._rows(
                settings,
                "SELECT pilot_name, status, completed_sessions, bucketed_session_wins, score_compounded_return, "
                "bucketed_compounded_return, compounded_edge, decision_reason FROM strategy_pilot_state",
            ),
            "reviews": self._rows(
                settings,
                "SELECT as_of_date, review_date, avg_return, win_rate, pick_count, wins, momentum_weight, "
                "volume_weight, strategy_version FROM review_runs ORDER BY id",
            ),
            "pick_results": self._rows(
                settings,
                "SELECT ticker, score, open_price, close_price, return_pct, won FROM review_pick_results ORDER BY ticker",
            ),
            "candidate_outcomes": self._rows(
                settings,
                "SELECT signal_date, review_date, ticker, candidate_rank, score, selected_score_ranked, "
                "selected_bucketed, bucketed_bucket, return_pct, won FROM candidate_outcomes ORDER BY ticker",
            ),
            "deep_candidate_outcomes": self._rows(settings, "SELECT * FROM deep_candidate_outcomes ORDER BY ticker"),
            "weights": self._rows(settings, "SELECT date, momentum_weight, volume_weight FROM weights ORDER BY date"),
            "universe_benchmarks": self._rows(
                settings, "SELECT review_date, universe_size, mean_return, median_return FROM review_universe_benchmarks"
            ),
            "missed_movers": self._rows(
                settings,
                "SELECT mover_order, ticker, classification, reason, close_change_return, data_status, candidate_rank, "
                "selection_note FROM review_missed_mover_results ORDER BY mover_order",
            ),
        }

    def _open_close_rows(self, settings: Settings) -> list[dict[str, object]]:
        with connect(settings) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM open_close_returns ORDER BY ticker")]

    def _reviewed_tickers(self, settings: Settings) -> set[str]:
        tickers = {row[0] for row in self._rows(settings, "SELECT ticker FROM review_pick_results")}
        tickers |= {
            row[0]
            for row in self._rows(
                settings,
                f"SELECT ticker FROM strategy_pilot_picks WHERE pilot_name = '{PILOT_NAME}' AND review_date IS NOT NULL",
            )
        }
        return tickers


class YahooIsolationTests(OpenCloseReviewTestCase):
    def test_yahoo_rows_cannot_change_ranking_picks_pilots_or_primary_review(self) -> None:
        plain = self._settings("plain")
        with_yahoo = self._settings("yahoo")
        self._seed(plain)
        self._seed(with_yahoo)
        # Yahoo bars on every signal-window day and the review day, before ranking.
        self._wild_yahoo(with_yahoo, [*SEED_DAYS, TRADE_DATE])

        plain_ranked = [(pick.ticker, pick.score) for pick in rank_candidates(plain, SIGNAL_DATE)]
        yahoo_ranked = [(pick.ticker, pick.score) for pick in rank_candidates(with_yahoo, SIGNAL_DATE)]
        self.assertTrue(plain_ranked)
        self.assertEqual(yahoo_ranked, plain_ranked)

        self._review_flow(plain)
        self._review_flow(with_yahoo)

        plain_evidence = self._primary_evidence(plain)
        self.assertTrue(plain_evidence["pick_results"])
        self.assertTrue(plain_evidence["pilot_sessions"])
        self.assertEqual(self._primary_evidence(with_yahoo), plain_evidence)

        # Only the secondary table differs: captured for reviewed tickers only.
        self.assertEqual(self._open_close_rows(plain), [])
        captured = self._open_close_rows(with_yahoo)
        self.assertEqual({row["ticker"] for row in captured}, self._reviewed_tickers(with_yahoo))
        self.assertNotIn("ZZZ", {row["ticker"] for row in captured})
        for row in captured:
            self.assertEqual(row["review_date"], TRADE_DATE.isoformat())
            self.assertEqual(row["source_label"], "yahoo_ohlcv")
            self.assertAlmostEqual(
                row["return_pct"], (row["close_price"] - row["open_price"]) / row["open_price"], places=6
            )

    def test_yahoo_rows_on_other_dates_are_never_used(self) -> None:
        settings = self._settings("other_dates")
        self._seed(settings)
        # Bars the day after the review date (future) and on the signal date only. Their
        # closes equal the stored review close, so only the date filter can refuse them.
        persist_yahoo_prices(
            settings,
            [
                (ticker, day, self._stored_close(ticker) / 1.01, self._stored_close(ticker), 1.0)
                for day in (SIGNAL_DATE, TRADE_DATE + timedelta(days=1))
                for ticker in TICKERS
            ],
        )
        self._review_flow(settings)

        self.assertEqual(self._open_close_rows(settings), [])
        self.assertEqual(capture_open_close_returns(settings, TRADE_DATE), 0)
        review = load_review_by_id(settings, 1)
        self.assertEqual(review["openToClose"]["status"], "not_captured")
        self.assertTrue(all(item["openToClose"]["status"] == "not_captured" for item in review["outcomes"]))


class IntradayYahooTests(OpenCloseReviewTestCase):
    def test_a_yahoo_run_imported_before_the_close_is_never_captured(self) -> None:
        settings = self._settings("intraday")
        self._seed(settings)
        self._review_flow(settings)
        ticker = load_review_by_id(settings, 1)["outcomes"][0]["ticker"]
        # A download during the review session: a partial bar dated the review date.
        close = self._stored_close(ticker)
        partial_id = create_snapshot_run(settings, TRADE_DATE, YAHOO_OHLCV_SOURCE, "test/intraday")
        upsert_prices(settings, [(partial_id, ticker, TRADE_DATE, close / 1.03, close, 1.0)])
        with connect(settings) as conn:
            conn.execute(
                "UPDATE snapshot_runs SET imported_at = ? WHERE id = ?", (f"{TRADE_DATE} 15:29:59", partial_id)
            )
        self.assertEqual(capture_open_close_returns(settings, TRADE_DATE), 0)
        self.assertEqual(self._open_close_rows(settings), [])

        # A run imported after the close is captured, and the partial bar is not used.
        persist_yahoo_prices(settings, [(ticker, TRADE_DATE, close / 1.01, close, 1.0)])
        rows = self._open_close_rows(settings)
        self.assertEqual([(row["ticker"], row["return_pct"]) for row in rows], [(ticker, 0.01)])
        self.assertNotEqual(rows[0]["source_snapshot_id"], partial_id)


    def test_a_download_started_before_the_close_is_never_captured(self) -> None:
        settings = self._settings("started_early")
        self._seed(settings)
        self._review_flow(settings)
        ticker = load_review_by_id(settings, 1)["outcomes"][0]["ticker"]
        # Fetched at 15:00 UTC, stored as one batch later: stamped with the fetch start.
        early = datetime(TRADE_DATE.year, TRADE_DATE.month, TRADE_DATE.day, 15, 0, tzinfo=UTC)
        close = self._stored_close(ticker)
        persist_yahoo_prices(settings, [(ticker, TRADE_DATE, close / 1.03, close, 1.0)], fetched_at=early)
        self.assertEqual(self._open_close_rows(settings), [])
        with connect(settings) as conn:
            stamped = conn.execute(
                "SELECT imported_at FROM snapshot_runs WHERE source_label = 'yahoo_ohlcv'"
            ).fetchone()[0]
        self.assertEqual(stamped, f"{TRADE_DATE} 15:00:00")

        after = early + timedelta(hours=1)
        persist_yahoo_prices(settings, [(ticker, TRADE_DATE, close / 1.01, close, 1.0)], fetched_at=after)
        self.assertEqual([row["return_pct"] for row in self._open_close_rows(settings)], [0.01])


class LateFillTests(OpenCloseReviewTestCase):
    def test_late_yahoo_bars_fill_only_the_secondary_figure_once(self) -> None:
        settings = self._settings("late")
        self._seed(settings)
        self._review_flow(settings)
        before = self._primary_evidence(settings)
        self.assertEqual(self._open_close_rows(settings), [])
        self.assertEqual(load_review_by_id(settings, 1)["openToClose"]["status"], "not_captured")

        self._wild_yahoo(settings, [TRADE_DATE])
        first = self._open_close_rows(settings)
        self.assertEqual({row["ticker"] for row in first}, self._reviewed_tickers(settings))
        self.assertEqual(self._primary_evidence(settings), before)

        # A later download with other numbers never replaces a captured row.
        self._wild_yahoo(settings, [TRADE_DATE], scale=-3.0)
        self.assertEqual(self._open_close_rows(settings), first)
        self.assertEqual(self._primary_evidence(settings), before)

        with connect(settings) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable evidence"):
                conn.execute("UPDATE open_close_returns SET return_pct = 0")
        with connect(settings) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable evidence"):
                conn.execute("DELETE FROM open_close_returns")

    def test_review_payloads_show_both_bases_with_gap(self) -> None:
        settings = self._settings("payload")
        self._seed(settings)
        self._review_flow(settings)
        # Capture only one reviewed pick so the payloads show partial coverage.
        review = load_review_by_id(settings, 1)
        first_ticker = review["outcomes"][0]["ticker"]
        close = self._stored_close(first_ticker)
        persist_yahoo_prices(settings, [(first_ticker, TRADE_DATE, close / 1.01, close, 1.0)])

        review = load_review_by_id(settings, 1)
        by_ticker = {item["ticker"]: item for item in review["outcomes"]}
        first = by_ticker[first_ticker]
        self.assertEqual(first["openToClose"]["status"], "captured")
        self.assertEqual(first["openToClose"]["source"], "yahoo_ohlcv")
        self.assertEqual(first["openToClose"]["returnPct"], 0.01)
        self.assertEqual(first["openToClose"]["gapContribution"], round(first["returnPct"] - 0.01, 6))
        others = [item for ticker, item in by_ticker.items() if ticker != first_ticker]
        self.assertTrue(all(item["openToClose"]["status"] == "not_captured" for item in others))
        summary = review["openToClose"]
        self.assertEqual(summary["status"], "partial" if others else "captured")
        self.assertEqual(summary["capturedCount"], 1)
        self.assertAlmostEqual(summary["primaryAverageReturn"], first["returnPct"], places=6)

        playback = load_strategy_playback(settings, 1)
        basket = {pick["ticker"]: pick for pick in playback["basket"]["picks"]}
        self.assertEqual(basket[first_ticker]["openToClose"]["returnPct"], 0.01)
        arms = {arm["strategy"]: arm for arm in playback["pilotComparison"]["arms"]}
        self.assertEqual(set(arms), {"score_ranked", "bucketed"})
        for arm in arms.values():
            self.assertIn(arm["openToClose"]["status"], {"captured", "partial", "not_captured"})
            self.assertEqual(arm["openToClose"]["pickCount"], arm["evaluatedCount"])

        evidence = load_strategy_evidence(settings, window=None)
        session = evidence["comparison"]["sessions"][0]
        for key in ("scoreRanked", "bucketed"):
            self.assertEqual(session[key]["openToClose"], arms["score_ranked" if key == "scoreRanked" else "bucketed"]["openToClose"])


class DisagreeingBarTests(OpenCloseReviewTestCase):
    def _reviewed(self, name: str) -> tuple[Settings, str]:
        settings = self._settings(name)
        self._seed(settings)
        self._review_flow(settings)
        return settings, load_review_by_id(settings, 1)["outcomes"][0]["ticker"]

    def test_disagreeing_bars_are_reported_and_never_captured(self) -> None:
        settings, _ = self._reviewed("disagree")
        before = self._primary_evidence(settings)
        self._wild_yahoo(settings, [SIGNAL_DATE, TRADE_DATE], agree=False)

        self.assertEqual(self._open_close_rows(settings), [])
        self.assertEqual(self._primary_evidence(settings), before)
        status = open_close_capture_status(settings, [TRADE_DATE])
        reviewed = self._reviewed_tickers(settings)
        self.assertEqual((status["reviewed"], status["captured"]), (len(reviewed), 0))
        self.assertEqual(status["not_captured"], len(reviewed))
        self.assertEqual({item["ticker"] for item in status["disagreements"]}, reviewed)
        item = status["disagreements"][0]
        self.assertEqual(item["review_date"], TRADE_DATE.isoformat())
        self.assertAlmostEqual(item["stored_close"], self._stored_close(item["ticker"]))
        self.assertGreater(item["bar_close"], 40)

        # A later bar that agrees still fills the row.
        self._wild_yahoo(settings, [TRADE_DATE])
        self.assertEqual({row["ticker"] for row in self._open_close_rows(settings)}, reviewed)
        status = open_close_capture_status(settings, [TRADE_DATE])
        self.assertEqual((status["captured"], status["not_captured"]), (len(reviewed), 0))
        self.assertEqual(status["disagreements"], [])

    def test_bars_stored_before_the_review_are_checked_too(self) -> None:
        settings = self._settings("before_review")
        self._seed(settings)
        self._wild_yahoo(settings, [TRADE_DATE], agree=False)
        self._review_flow(settings)
        plain, _ = self._reviewed("before_review_plain")
        self.assertEqual(self._primary_evidence(settings), self._primary_evidence(plain))
        self.assertEqual(self._open_close_rows(settings), [])
        self.assertTrue(open_close_capture_status(settings, [TRADE_DATE])["disagreements"])

    def test_a_split_adjusted_batch_is_captured_with_the_source_prices(self) -> None:
        settings, ticker = self._reviewed("split")
        close = self._stored_close(ticker) / 5
        # _seed_review_day stores a previous close of 10.00, so 2.00 after a 5:1 split.
        persist_yahoo_prices(
            settings,
            [(ticker, SIGNAL_DATE, 1.9, 2.0, 1.0), (ticker, TRADE_DATE, close / 1.01, close, 1.0)],
            fetched_at=datetime(2026, 11, 20, 8, 0, tzinfo=UTC),
        )
        rows = self._open_close_rows(settings)
        self.assertEqual([(row["ticker"], row["return_pct"]) for row in rows], [(ticker, 0.01)])
        self.assertAlmostEqual(rows[0]["close_price"], close)

    def test_the_previous_bar_must_come_from_the_same_download(self) -> None:
        settings, ticker = self._reviewed("batches")
        close = self._stored_close(ticker) / 5
        first = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
        persist_yahoo_prices(settings, [(ticker, SIGNAL_DATE, 1.9, 2.0, 1.0)], fetched_at=first)
        persist_yahoo_prices(
            settings, [(ticker, TRADE_DATE, close / 1.01, close, 1.0)], fetched_at=first + timedelta(hours=1)
        )
        self.assertEqual(self._open_close_rows(settings), [])
        self.assertEqual(len(open_close_capture_status(settings, [TRADE_DATE])["disagreements"]), 1)


class OpenCloseMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"otc_migration_{uuid.uuid4().hex}"
        self.settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)

    def _has_table(self) -> bool:
        with connect(self.settings) as conn:
            return conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'open_close_returns'"
            ).fetchone() is not None

    def test_version_two_database_gains_the_table(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 3)
        init_db(self.settings)
        with connect(self.settings) as conn:
            conn.execute("DROP TRIGGER open_close_returns_immutable")
            conn.execute("DROP TRIGGER open_close_returns_no_delete")
            conn.execute("DROP TABLE open_close_returns")
            conn.execute("PRAGMA user_version = 2")
        self.assertFalse(self._has_table())

        init_db(self.settings)
        init_db(self.settings)  # idempotent

        self.assertTrue(self._has_table())
        with connect(self.settings) as conn:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            triggers = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'open_close_returns'")
            }
        self.assertEqual(triggers, {"open_close_returns_immutable", "open_close_returns_no_delete"})

    def test_version_four_table_keeps_its_rows_and_accepts_the_datastore_label(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 5)
        init_db(self.settings)
        insert = (
            "INSERT INTO open_close_returns (review_date, ticker, source_label, source_snapshot_id, open_price, "
            "close_price, return_pct, captured_at) VALUES ('2026-11-19', ?, ?, 1, 10, 11, 0.1, '2026-11-20 08:00:00')"
        )
        with connect(self.settings) as conn:
            # The table as user_version 3 and 4 had it: one allowed label.
            old = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'open_close_returns'").fetchone()[0]
            old = old.replace("IN ('yahoo_ohlcv', 'bist_datastore')", "= 'yahoo_ohlcv'")
            self.assertNotIn("bist_datastore", old)
            triggers = [
                row[0]
                for row in conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'open_close_returns'")
            ]
            conn.execute("DROP TABLE open_close_returns")
            for statement in (old, *triggers):
                conn.execute(statement)
            conn.execute("INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir) VALUES ('2026-11-19', 'yahoo_ohlcv', 'x')")
            conn.execute(insert, ("AAA", "yahoo_ohlcv"))
            conn.execute("PRAGMA user_version = 4")
        with connect(self.settings) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(insert, ("BBB", "bist_datastore"))
            before = [tuple(row) for row in conn.execute("SELECT * FROM open_close_returns")]

        init_db(self.settings)
        init_db(self.settings)  # idempotent

        with connect(self.settings) as conn:
            self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM open_close_returns")], before)
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            conn.execute(insert, ("BBB", "bist_datastore"))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(insert, ("CCC", "other"))
            for statement in ("UPDATE open_close_returns SET return_pct = 0", "DELETE FROM open_close_returns"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable evidence"):
                    conn.execute(statement)
            leftovers = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'open_close_returns_old%'").fetchall()
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
