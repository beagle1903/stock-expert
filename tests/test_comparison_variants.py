"""Reporting-only comparison variants (GitHub issue #65).

Real temporary SQLite databases under .test_tmp, seeded with daily_csv
snapshots. No network.
"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import patch

from stock_expert import services
from stock_expert.comparison_variants import basket_entries, outcome_stats, reviewed_sessions, stored_selection_stats
from stock_expert.config import Settings
from stock_expert.database import connect, get_latest_snapshot_id, init_db, insert_weights, persist_daily_snapshot, persist_review_bundle
from stock_expert.models import MarketSnapshot, PickRow, PriceBar, Weights
from stock_expert.services import (
    ComparisonVariant,
    ScoreChange,
    bucketed_strategy_comparison_output,
    generate_picks,
    rank_candidates,
    review_output,
    variant_comparison,
)
from stock_expert.signals import compute_setup_penalty

SEED_DAYS = [date(2026, 11, day) for day in (11, 12, 13, 16, 17, 18)]
SIGNAL_DATE = SEED_DAYS[-1]
TRADE_DATE = date(2026, 11, 19)
NEXT_DATE = date(2026, 11, 20)
TICKERS = [f"T{index}" for index in range(10)]
# Weekly/monthly runners: only their stretched penalty and technical boost differ.
STRETCHED = {"T0", "T1", "T2"}


def market_row(ticker: str, day: date, **overrides: object) -> MarketSnapshot:
    index = TICKERS.index(ticker)
    fields: dict[str, object] = {
        "date": day,
        "ticker": ticker,
        "company_name": f"Company {ticker}",
        "last_price": 10.0,
        "high_price": 10.5,
        "low_price": 9.5,
        "daily_change_pct": 1.0 + 0.1 * index,
        "volume": 1_000_000.0,
        "weekly_perf_pct": 25.0 if ticker in STRETCHED else 5.0,
        "monthly_perf_pct": 40.0 if ticker in STRETCHED else 5.0,
        "ytd_perf_pct": 10.0,
        "yearly_perf_pct": 10.0,
        "technical_hourly": "Al",
        "technical_daily": "Sat" if index == 9 else "Nötr" if ticker in STRETCHED else "Güçlü Al",
        "technical_weekly": "Nötr" if ticker in STRETCHED else "Al",
        "technical_monthly": "Al",
        "avg_volume_3m": 1_000_000.0,
        "market_cap": 1e10,
        "beta": 1.0,
        "revenue": 1e9,
        "pe_ratio": 10.0,
    }
    fields.update(overrides)
    return MarketSnapshot(**fields)


def outcome(owner: int, ticker: str, rank: int, return_pct: float, **overrides: object) -> dict[str, object]:
    return {
        "review_run_id": owner,
        "signal_date": "2026-11-18",
        "review_date": "2026-11-19",
        "signal_snapshot_id": 6,
        "ticker": ticker,
        "candidate_rank": rank,
        "score": 1.0,
        "selected_score_ranked": 0,
        "selected_bucketed": 0,
        "return_pct": return_pct,
        **overrides,
    }


def pick(ticker: str) -> PickRow:
    return PickRow(date=SIGNAL_DATE, ticker=ticker, score=1.0, momentum=0.9, volume=0.9, risk="high")


class SetupPenaltyComponentTests(unittest.TestCase):
    def test_only_the_stretched_components_are_switched_off(self) -> None:
        price = PriceBar("T5", SIGNAL_DATE, 9.0, 10.0, 1_000_000.0)
        cases = [
            # overrides, full penalty, penalty without the stretched parts
            ({"weekly_perf_pct": 20.0}, 0.015, 0.0),
            ({"monthly_perf_pct": 30.0}, 0.015, 0.0),
            ({"daily_change_pct": 8.0, "weekly_perf_pct": 15.0}, 0.02, 0.0),
            ({"technical_daily": "Sat", "technical_weekly": "Sat"}, 0.07, 0.07),
            ({"revenue": 0.0}, 0.025, 0.025),
            ({"pe_ratio": -1.0}, 0.025, 0.025),
            ({"pe_ratio": 81.0}, 0.02, 0.02),
            ({"market_cap": 0.0}, 0.02, 0.02),
            ({"avg_volume_3m": 0.0}, 0.02, 0.02),
            ({"avg_volume_3m": 100_000.0}, 0.02, 0.02),
            ({"avg_volume_3m": 10_000_000.0}, 0.015, 0.015),
        ]
        for overrides, full, kept in cases:
            with self.subTest(overrides=overrides):
                row = market_row("T5", SIGNAL_DATE, **overrides)
                self.assertEqual(compute_setup_penalty(row, price), full)
                self.assertEqual(compute_setup_penalty(row, price, include_stretched=False), kept)
        self.assertEqual(compute_setup_penalty(None, price, include_stretched=False), 0.03)


class OutcomeBookkeepingTests(unittest.TestCase):
    def test_missing_outcomes_are_explained_and_never_losses(self) -> None:
        rows = [outcome(1, "AAA", 1, 0.05), outcome(1, "BBB", 50, -0.01)]
        session = reviewed_sessions(rows)[0]
        entries = basket_entries(
            [pick("AAA"), pick("BBB"), pick("DEEP"), pick("NOPX")],
            {"AAA": 1, "BBB": 50, "DEEP": 51, "NOPX": 7},
            session,
        )
        self.assertEqual(
            [(entry["ticker"], entry["won"], entry["missing_outcome"]) for entry in entries],
            [
                ("AAA", True, None),
                ("BBB", False, None),
                ("DEEP", None, "outside_stored_candidates"),
                ("NOPX", None, "no_stored_outcome"),
            ],
        )
        stats = outcome_stats(1, [entry["return"] for entry in entries])
        self.assertEqual((stats["picks"], stats["evaluated_picks"], stats["missing_outcomes"]), (4, 2, 2))
        self.assertEqual((stats["wins"], stats["win_rate"], stats["outcome_coverage"]), (1, 0.5, 0.5))
        self.assertEqual(stats["avg_return"], 0.02)

    def test_no_outcomes_report_no_rate(self) -> None:
        stats = outcome_stats(1, [None, None])
        self.assertEqual(stats["missing_outcomes"], 2)
        self.assertIsNone(stats["win_rate"])
        self.assertIsNone(stats["avg_return"])
        self.assertEqual(basket_entries([pick("AAA")], {"AAA": 1}, None)[0]["missing_outcome"], "no_persisted_review")

    def test_stored_baskets_count_picks_without_a_stored_outcome(self) -> None:
        # Rank 2 had no review price, so the three-pick basket has two stored rows.
        rows = [
            outcome(1, "AAA", 1, 0.04, selected_score_ranked=1, selected_bucketed=1),
            outcome(1, "CCC", 3, 0.0, selected_score_ranked=1),
            outcome(1, "DDD", 4, 0.9),
        ]
        sessions = reviewed_sessions(rows)
        self.assertEqual(sessions[0].pick_count, 3)
        score = stored_selection_stats(sessions, "selected_score_ranked")
        self.assertEqual((score["picks"], score["evaluated_picks"], score["wins"]), (3, 2, 1))
        bucketed = stored_selection_stats(sessions, "selected_bucketed")
        self.assertEqual((bucketed["picks"], bucketed["missing_outcomes"], bucketed["win_rate"]), (3, 2, 1.0))


class VariantComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = self._settings()
        self._seed_signal_days(self.settings)

    def _settings(self) -> Settings:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"variants_{uuid.uuid4().hex}"
        settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(settings)
        return settings

    def _seed_day(
        self, settings: Settings, day: date, position: int, flip: bool = False, without: str | None = None
    ) -> None:
        rows = []
        for index, ticker in enumerate(TICKERS):
            if ticker == without:
                continue
            # Slightly stronger runners, so the switched-off components decide the order.
            close = 10.0 + position * (0.10 + 0.002 * (index if flip else 9 - index))
            rows.append((ticker, day, close - 0.05, close, 1_000_000.0))
        persist_daily_snapshot(settings, day, "daily_csv", "data", [market_row(t, day) for t in TICKERS if t != without], rows)

    def _seed_signal_days(self, settings: Settings) -> None:
        for position, day in enumerate(SEED_DAYS):
            self._seed_day(settings, day, position)

    def _seed_review_day(self, settings: Settings, without: tuple[str, ...] = ()) -> None:
        rows = [
            (ticker, TRADE_DATE, 10.0, 10.0 * (1.05 if ticker in STRETCHED else 0.99), 1_000_000.0)
            for ticker in TICKERS
            if ticker not in without
        ]
        market = [market_row(t, TRADE_DATE) for t in TICKERS if t not in without]
        persist_daily_snapshot(settings, TRADE_DATE, "daily_csv", "data", market, rows)

    def _review(self, settings: Settings, without: tuple[str, ...] = ()) -> str:
        generate_picks(settings, SIGNAL_DATE)
        self._seed_review_day(settings, without)
        return review_output(settings, TRADE_DATE)

    def _dump(self, settings: Settings, drop_timestamps: bool = False) -> dict[str, list[tuple]]:
        with connect(settings) as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            result = {}
            for table in tables:
                columns = [
                    row[1]
                    for row in conn.execute(f"PRAGMA table_info({table})")
                    if not (drop_timestamps and str(row[1]).endswith("_at"))
                ]
                rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table}")
                result[table] = sorted((tuple(row) for row in rows), key=repr)
            return result

    def _variant(self, payload: dict[str, object]) -> dict[str, object]:
        return payload["variants"][0]

    def test_variant_score_differs_only_by_the_removed_components(self) -> None:
        inputs = services._replay_inputs(self.settings, SIGNAL_DATE, get_latest_snapshot_id(self.settings, SIGNAL_DATE))
        operational = {row.ticker: row for row in services._rank_inputs(self.settings, inputs)}
        variant = {
            row.ticker: row
            for row in services._rank_inputs(
                self.settings, inputs, ScoreChange(stretched_penalty=False, technical_ceiling=0.0)
            )
        }
        self.assertEqual(set(variant), set(TICKERS))
        for ticker, before in operational.items():
            after = variant[ticker]
            with self.subTest(ticker=ticker):
                stretched = 0.03 if ticker in STRETCHED else 0.0
                self.assertAlmostEqual(before.setup_penalty - after.setup_penalty, stretched)
                self.assertEqual(after.technical, min(before.technical, 0.0))
                self.assertAlmostEqual(
                    after.score - before.score, stretched - max(before.technical, 0.0), places=3
                )
                for name in ("momentum", "volume", "fundamental", "quality", "ma_trend", "liquidity", "risk"):
                    self.assertEqual(getattr(after, name), getattr(before, name))
        # The bearish label keeps both its negative adjustment and its penalty.
        self.assertEqual(variant["T9"].technical, operational["T9"].technical)
        self.assertLess(variant["T9"].technical, 0.0)
        self.assertGreater(variant["T9"].setup_penalty, 0.0)

    def test_technical_ceiling_does_not_undo_the_strong_momentum_penalty_cap(self) -> None:
        inputs = services._replay_inputs(self.settings, SIGNAL_DATE, get_latest_snapshot_id(self.settings, SIGNAL_DATE))
        strong = [services.replace(signal, momentum=1.0, liquidity=1.0) for signal in inputs.signals]
        weak_books = {
            ticker: services.replace(row, revenue=0.0, pe_ratio=-1.0, technical_weekly="Güçlü Al")
            for ticker, row in inputs.snapshots.items()
        }
        inputs = services.replace(inputs, signals=strong, snapshots=weak_books)
        for change in (ScoreChange(), ScoreChange(stretched_penalty=False, technical_ceiling=0.0)):
            row = next(row for row in services._rank_inputs(self.settings, inputs, change) if row.ticker == "T5")
            self.assertEqual(row.setup_penalty, 0.03)

    def test_replay_reproduces_the_operational_ranking(self) -> None:
        inputs = services._replay_inputs(self.settings, SIGNAL_DATE, get_latest_snapshot_id(self.settings, SIGNAL_DATE))
        self.assertEqual(services._rank_inputs(self.settings, inputs), rank_candidates(self.settings, SIGNAL_DATE))

    def test_reviewed_session_reports_basket_and_history(self) -> None:
        self._review(self.settings)
        payload = variant_comparison(self.settings, TRADE_DATE, pick_count=1)
        variant = self._variant(payload)

        self.assertEqual(payload["outcome_status"], "reviewed")
        self.assertEqual(payload["window"]["sessions"], 1)
        self.assertEqual(payload["window"]["replay_matched_sessions"], 1)
        # Size comes from the stored review (5), not from the pick_count argument.
        self.assertEqual(len(variant["basket"]), 5)
        self.assertLessEqual(STRETCHED, {entry["ticker"] for entry in variant["basket"]})
        history = variant["history"]
        self.assertEqual((history["sessions"], history["picks"], history["missing_outcomes"]), (1, 5, 0))
        self.assertEqual((history["wins"], history["win_rate"]), (3, 0.6))
        self.assertAlmostEqual(history["avg_return"], (3 * 0.05 - 2 * 0.01) / 5)
        self.assertEqual(payload["stored_baskets"]["score_ranked"]["picks"], 5)
        self.assertIn("overnight gap", payload["note"])

    def test_missing_outcome_is_listed_and_not_a_loss(self) -> None:
        self._review(self.settings, without=("T1",))
        variant = self._variant(variant_comparison(self.settings, TRADE_DATE, pick_count=5))
        history = variant["history"]
        self.assertEqual((history["picks"], history["evaluated_picks"], history["missing_outcomes"]), (5, 4, 1))
        self.assertEqual((history["wins"], history["win_rate"]), (2, 0.5))
        self.assertEqual(
            [(row["ticker"], row["signal_date"], row["reason"]) for row in variant["missing_outcome_picks"]],
            [("T1", "2026-11-18", "no_stored_outcome")],
        )

    def test_unpriced_picks_never_shrink_the_basket(self) -> None:
        generate_picks(self.settings, SIGNAL_DATE)
        with connect(self.settings) as conn:
            baskets: dict[str, list[str]] = {}
            for row in conn.execute("SELECT strategy, ticker FROM strategy_pilot_picks ORDER BY selection_rank"):
                baskets.setdefault(row["strategy"], []).append(row["ticker"])
        # The last score-ranked pick and one bucketed pick get no review price.
        unpriced = {baskets["score_ranked"][-1], baskets["bucketed"][0]}
        self._seed_review_day(self.settings, tuple(unpriced))
        review_output(self.settings, TRADE_DATE)
        payload = variant_comparison(self.settings, TRADE_DATE, pick_count=5)
        self.assertEqual(self._variant(payload)["history"]["picks"], 5)
        for strategy, stats in payload["stored_baskets"].items():
            self.assertEqual(stats["picks"], 5)
            self.assertEqual(stats["missing_outcomes"], len(unpriced & set(baskets[strategy])))

    def test_reimport_with_a_ticker_missing_from_the_reviewed_snapshot_never_enters(self) -> None:
        settings = self._settings()
        for position, day in enumerate(SEED_DAYS):
            self._seed_day(settings, day, position, without="T0" if day == SIGNAL_DATE else None)
        self._review(settings)
        before = variant_comparison(settings, TRADE_DATE, pick_count=5)
        self._seed_day(settings, SIGNAL_DATE, len(SEED_DAYS) - 1)
        self.assertEqual(variant_comparison(settings, TRADE_DATE, pick_count=5), before)
        self.assertNotIn("T0", {entry["ticker"] for entry in self._variant(before)["basket"]})

    def test_replay_ignores_weights_dated_after_the_signal_date(self) -> None:
        insert_weights(self.settings, Weights(SIGNAL_DATE, 0.5, 0.5))
        insert_weights(self.settings, Weights(TRADE_DATE, 0.9, 0.1))
        snapshot_id = get_latest_snapshot_id(self.settings, SIGNAL_DATE)
        inputs = services._replay_inputs(self.settings, SIGNAL_DATE, snapshot_id)
        self.assertEqual((inputs.weights.momentum_weight, inputs.weights.volume_weight), (0.5, 0.5))

    def test_review_without_stored_evidence_is_not_called_unreviewed(self) -> None:
        self._review(self.settings)
        with connect(self.settings) as conn:
            conn.execute("UPDATE review_runs SET signal_snapshot_id = NULL")
        payload = variant_comparison(self.settings, TRADE_DATE, pick_count=5)
        self.assertEqual(payload["outcome_status"], "reviewed_evidence_unavailable")
        self.assertEqual(payload["window"]["skipped_signal_dates"], ["2026-11-18"])
        self.assertEqual(self._variant(payload)["basket"], [])

    def test_a_reporting_error_does_not_break_the_routine_comparison(self) -> None:
        self._review(self.settings)
        with patch("stock_expert.services.variant_comparison", side_effect=RuntimeError("boom")):
            payload = json.loads(bucketed_strategy_comparison_output(self.settings, TRADE_DATE))
        self.assertEqual(payload["variant_comparison"]["error"], "RuntimeError: boom")
        self.assertEqual(len(payload["strategies"]), 2)

    def test_unreviewed_session_never_scores_from_prices(self) -> None:
        generate_picks(self.settings, SIGNAL_DATE)
        self._seed_review_day(self.settings)
        payload = json.loads(review_output(self.settings, TRADE_DATE, dry_run=True))["variant_comparison"]
        self.assertEqual(payload["outcome_status"], "no_persisted_review")
        basket = self._variant(payload)["basket"]
        self.assertEqual(len(basket), 5)
        self.assertEqual({entry["missing_outcome"] for entry in basket}, {"no_persisted_review"})
        self.assertEqual({entry["return"] for entry in basket}, {None})
        self.assertEqual(self._variant(payload)["history"]["sessions"], 0)

    def test_missing_signal_snapshot_is_reported(self) -> None:
        payload = variant_comparison(self._settings(), TRADE_DATE, pick_count=5)
        self.assertEqual(payload["outcome_status"], "signal_snapshot_unavailable")
        self.assertEqual(self._variant(payload)["basket"], [])

    def test_later_data_never_changes_an_earlier_comparison(self) -> None:
        self._review(self.settings)
        before = variant_comparison(self.settings, TRADE_DATE, pick_count=5)
        # Re-imports of a history date and of the signal date, a later session, and a
        # review after the requested date.
        self._seed_day(self.settings, SEED_DAYS[2], 30, flip=True)
        self._seed_day(self.settings, SIGNAL_DATE, 1, flip=True)
        generate_picks(self.settings, TRADE_DATE)
        self._seed_day(self.settings, NEXT_DATE, 20, flip=True)
        review_output(self.settings, NEXT_DATE)
        with connect(self.settings) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM review_runs").fetchone()[0], 2)

        self.assertEqual(variant_comparison(self.settings, TRADE_DATE, pick_count=5), before)
        self.assertEqual(variant_comparison(self.settings, NEXT_DATE, pick_count=5)["window"]["sessions"], 2)

    def test_a_stored_weekend_review_after_the_requested_date_is_excluded(self) -> None:
        self._review(self.settings)

        def reported() -> tuple[object, object]:
            review = json.loads(review_output(self.settings, NEXT_DATE, dry_run=True))
            return review["variant_comparison"], review["rolling_candidate_diagnostics"]

        before = reported()
        self.assertEqual(before[0]["window"]["sessions"], 1)
        self.assertEqual(before[1]["session_count"], 1)
        with connect(self.settings) as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM candidate_outcomes")]
        persist_review_bundle(
            self.settings,
            as_of=TRADE_DATE,
            review_date=date(2026, 11, 21),  # Saturday, like review 136
            avg_return=0.0,
            win_rate=0.0,
            picks=[],
            weights=Weights(date(2026, 11, 21), 0.5, 0.5),
            candidate_outcomes=rows,
            signal_snapshot_id=get_latest_snapshot_id(self.settings, TRADE_DATE),
        )
        self.assertEqual(reported(), before)

    def test_printed_beside_the_comparison_and_in_dry_run_review_without_writes(self) -> None:
        persisted = json.loads(self._review(self.settings))
        self.assertNotIn("variant_comparison", persisted)
        before = self._dump(self.settings)
        comparison = json.loads(bucketed_strategy_comparison_output(self.settings, TRADE_DATE))
        dry_run = json.loads(review_output(self.settings, TRADE_DATE, dry_run=True))
        self.assertEqual(self._dump(self.settings), before)
        self.assertEqual([row["strategy"] for row in comparison["strategies"]], ["score_ranked", "bucketed"])
        self.assertEqual(comparison["variant_comparison"], dry_run["variant_comparison"])
        self.assertEqual(
            self._variant(dry_run["variant_comparison"])["name"], "no_stretched_penalty_no_technical_boost"
        )

    def test_operational_evidence_is_identical_with_and_without_variants(self) -> None:
        other = self._settings()
        self._seed_signal_days(other)

        def flow(settings: Settings) -> tuple[dict[str, list[tuple]], dict[str, object], list[PickRow]]:
            self._review(settings)
            comparison = json.loads(bucketed_strategy_comparison_output(settings, TRADE_DATE))
            comparison.pop("variant_comparison", None)
            dry = json.loads(review_output(settings, TRADE_DATE, dry_run=True))
            dry.pop("variant_comparison", None)
            generate_picks(settings, TRADE_DATE)
            return self._dump(settings, True), {"c": comparison, "d": dry}, rank_candidates(settings, TRADE_DATE)

        with patch("stock_expert.services.variant_comparison", return_value=None):
            without = flow(other)
        self.assertEqual(flow(self.settings), without)

    def test_another_variant_needs_only_a_definition(self) -> None:
        self._review(self.settings)
        control = ComparisonVariant(
            "control", "operational order", lambda settings, inputs, ranked, count: ranked[:count]
        )
        with patch("stock_expert.services.COMPARISON_VARIANTS", (*services.COMPARISON_VARIANTS, control)):
            payload = variant_comparison(self.settings, TRADE_DATE, pick_count=5)
        self.assertEqual([row["name"] for row in payload["variants"]][-1], "control")
        self.assertEqual(payload["variants"][-1]["history"], payload["stored_baskets"]["score_ranked"])


if __name__ == "__main__":
    unittest.main()
