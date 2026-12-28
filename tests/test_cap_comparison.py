"""Reporting-only capped vs full-size basket comparison (GitHub issue #93).

Real temporary SQLite databases under .test_tmp, seeded with daily_csv
snapshots. No network.
"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

from stock_expert.comparison_variants import paired_basket_stats
from stock_expert.config import Settings
from stock_expert.database import connect, get_latest_snapshot_id, init_db, persist_daily_snapshot, persist_review_bundle
from stock_expert.models import Weights
from stock_expert.services import (
    adaptive_pick_exposure,
    bucketed_strategy_comparison_output,
    cap_comparison,
    generate_picks,
    rank_candidates,
    review_output,
)
from tests.test_comparison_variants import NEXT_DATE, SEED_DAYS, SIGNAL_DATE, TICKERS, TRADE_DATE, market_row


def entry(ticker: str, return_pct: float | None) -> dict[str, object]:
    return {"ticker": ticker, "return": return_pct}


class PairedBasketStatsTests(unittest.TestCase):
    def test_sessions_are_weighted_equally_and_paired(self) -> None:
        stats = paired_basket_stats(
            [
                ([entry("A", 0.02)], [entry("A", 0.02), entry("B", 0.06)]),
                ([entry("C", 0.01)], [entry("C", 0.01), entry("D", -0.01)]),
                ([entry("E", 0.0)], [entry("E", 0.0)]),
            ]
        )
        self.assertEqual(stats["sessions"], 3)
        self.assertEqual(stats["base"], {"picks": 3, "wins": 0, "win_rate": 0.0, "avg_session_return": 0.01})
        self.assertEqual(stats["alternative"], {"picks": 5, "wins": 1, "win_rate": 0.2, "avg_session_return": 0.0133})
        self.assertEqual(
            (stats["alternative_better"], stats["base_better"], stats["ties"]),
            (1, 1, 1),
        )
        self.assertEqual(stats["mean_difference"], 0.0033)
        self.assertEqual(stats["t_stat"], 0.38)

    def test_no_sessions_report_no_rates(self) -> None:
        stats = paired_basket_stats([])
        self.assertEqual(stats["sessions"], 0)
        for value in (stats["base"]["win_rate"], stats["alternative"]["avg_session_return"], stats["mean_difference"], stats["t_stat"]):
            self.assertIsNone(value)


class CapComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = self._settings()

    def _settings(self) -> Settings:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"cap_{uuid.uuid4().hex}"
        settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(settings)
        return settings

    def _seed_day(
        self, settings: Settings, position: int, advancers: int = 10, spike: str | None = None, volume: float = 1_000_000.0
    ) -> None:
        day = SEED_DAYS[position]
        rows = []
        for index, ticker in enumerate(TICKERS):
            close = 10.0 + position * (0.10 + 0.002 * index)
            if ticker == spike and position == len(SEED_DAYS) - 3:
                close *= 1.10  # up ~10% two sessions before the signal, then back
            # The previous close decides breadth; only the first ``advancers`` rose.
            opened = close - 0.05 if index < advancers else close + 0.05
            rows.append((ticker, day, opened, close, volume))
        persist_daily_snapshot(settings, day, "daily_csv", "data", [market_row(t, day) for t in TICKERS], rows)

    def _seed(self, settings: Settings, advancers: int = 10, **kwargs: object) -> None:
        for position in range(len(SEED_DAYS)):
            self._seed_day(settings, position, advancers if position == len(SEED_DAYS) - 1 else 10, **kwargs)

    def _seed_review_day(self, settings: Settings, without: set[str] = frozenset()) -> None:
        tickers = [t for t in TICKERS if t not in without]
        rows = [(t, TRADE_DATE, 10.0, round(10.0 + 0.1 * TICKERS.index(t), 2), 1_000_000.0) for t in tickers]
        persist_daily_snapshot(
            settings, TRADE_DATE, "daily_csv", "data", [market_row(t, TRADE_DATE) for t in tickers], rows
        )

    def _review(self, settings: Settings, pick_count: int | None = None, without: set[str] = frozenset()) -> list[str]:
        picks = generate_picks(settings, SIGNAL_DATE, pick_count=pick_count)
        self._seed_review_day(settings, without)
        review_output(settings, TRADE_DATE)
        return [pick.ticker for pick in picks]

    def _dump(self, settings: Settings, drop_timestamps: bool = False) -> dict[str, list[tuple]]:
        with connect(settings) as conn:
            tables = [
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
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

    def _reason_row(self, payload: dict[str, object], reason: str) -> dict[str, object]:
        return next(row for row in payload["history"]["by_cap_reason"] if row["cap_reason"] == reason)

    def _earlier_outcomes(self, settings: Settings, returns: list[float]) -> None:
        """One stored review of an earlier session: rolling evidence for the signal date."""
        rows = [
            {
                "ticker": TICKERS[index],
                "candidate_rank": index + 1,
                "score": 1.0,
                "momentum": 0.9,
                "volume": 0.9,
                "technical": 0.0,
                "fundamental": 0.0,
                "quality": 0.0,
                "setup_penalty": 0.0,
                "selected_score_ranked": 1,
                "selected_bucketed": 0,
                "bucketed_bucket": None,
                "return_pct": value,
                "won": 0,
            }
            for index, value in enumerate(returns)
        ]
        persist_review_bundle(
            settings,
            as_of=SEED_DAYS[0],
            review_date=SEED_DAYS[1],
            avg_return=0.0,
            win_rate=0.0,
            picks=[],
            weights=Weights(SEED_DAYS[1], 0.5, 0.5),
            candidate_outcomes=rows,
            signal_snapshot_id=get_latest_snapshot_id(settings, SEED_DAYS[0]),
        )

    def test_weak_breadth_caps_are_reported_separately(self) -> None:
        for advancers, cap in ((1, 2), (2, 3)):
            with self.subTest(cap=cap):
                settings = self._settings()
                self._seed(settings, advancers)
                published = self._review(settings)
                self.assertEqual(len(published), cap)
                payload = cap_comparison(settings, TRADE_DATE)
                current = payload["current"]
                self.assertEqual((current["status"], current["cap_reason"]), ("scored", f"weak_breadth_cap_{cap}"))
                self.assertEqual(current["strategy"], "bucketed")
                self.assertEqual({row["ticker"] for row in current["capped"]}, set(published))
                # The cap only cuts the end of the same basket off.
                self.assertEqual(current["full"][:cap], current["capped"])
                self.assertEqual(len(current["full"]), 5)

                row = self._reason_row(payload, f"weak_breadth_cap_{cap}")
                self.assertEqual((row["capped_sessions"], row["scored_sessions"]), (1, 1))
                self.assertEqual(row["strategies"], {"bucketed": 1})
                expected = [0.01 * TICKERS.index(item["ticker"]) for item in current["full"]]
                self.assertAlmostEqual(row["full"]["avg_session_return"], sum(expected) / 5, places=4)
                self.assertAlmostEqual(row["capped"]["avg_session_return"], sum(expected[:cap]) / cap, places=4)
                others = [r for r in payload["history"]["by_cap_reason"] if r is not row]
                self.assertEqual([r["capped_sessions"] for r in others], [0, 0])

    def test_rolling_top_three_needs_point_in_time_evidence(self) -> None:
        self._seed(self.settings)
        self._earlier_outcomes(self.settings, [0.01, 0.01, 0.01, -0.09, -0.09])
        self._review(self.settings, pick_count=3)
        payload = cap_comparison(self.settings, TRADE_DATE)
        self.assertEqual(payload["current"]["cap_reason"], "rolling_top_3")
        self.assertEqual(self._reason_row(payload, "rolling_top_3")["scored_sessions"], 1)

    def test_an_unexplained_basket_size_is_not_attributed(self) -> None:
        self._seed(self.settings)
        self._review(self.settings, pick_count=3)
        payload = cap_comparison(self.settings, TRADE_DATE)
        self.assertEqual(payload["current"]["status"], "not_rebuilt")
        self.assertEqual([row["reason"] for row in payload["history"]["not_rebuilt"]], ["cap_reason_unknown"])
        self.assertEqual(payload["history"]["scored_sessions"], 0)

    def test_full_size_session_is_not_capped(self) -> None:
        self._seed(self.settings)
        self._review(self.settings)
        payload = cap_comparison(self.settings, TRADE_DATE)
        self.assertEqual(payload["current"]["status"], "not_capped")
        self.assertEqual((payload["history"]["reviewed_sessions"], payload["history"]["undersized_sessions"]), (1, 0))

    def test_breakout_bucket_keeps_its_liquidity_condition(self) -> None:
        # 10 x 100k = 1M traded value: passes the risk filter, liquidity 0.2 < 1.0.
        self._seed(self.settings, 2, volume=100_100.0)
        self._review(self.settings)
        current = cap_comparison(self.settings, TRADE_DATE)["current"]
        self.assertEqual(len(current["full"]), 5)
        self.assertNotIn("breakout_technical", {row["selection_bucket"] for row in current["full"]})

    def test_reviews_older_than_the_fade_penalty_replay_with_their_own_rule(self) -> None:
        old = replace(self.settings, fade_then_rechase_penalty=0.0, fade_then_rechase_breadth_extra=0.0)
        self._seed(old, 2, spike="T9")
        published = self._review(old)
        self.assertNotEqual(rank_candidates(old, SIGNAL_DATE), rank_candidates(self.settings, SIGNAL_DATE))
        current = cap_comparison(self.settings, TRADE_DATE)["current"]
        self.assertEqual((current["status"], current["scoring"]), ("scored", "before_fade_then_rechase"))
        self.assertEqual({row["ticker"] for row in current["capped"]}, set(published))

    def test_a_ranking_stored_with_another_companys_bars_is_still_rebuilt(self) -> None:
        self._seed(self.settings, 2)
        published = self._review(self.settings)
        first = TICKERS[0]
        (self.settings.data_dir / "ticker_map.csv").write_text(
            "company_key,ticker,company_name,matched_name,match_type\n"
            f"OLDCOMPANY,OTHER,Old Company,Old Company,test\nNEWCOMPANY,{first},New Company,New Company,test\n",
            encoding="utf-8",
        )
        with connect(self.settings) as conn:
            conn.execute(
                "UPDATE market_snapshots SET company_name = CASE WHEN date < ? THEN 'Old Company' ELSE 'New Company' END "
                "WHERE ticker = ?",
                (SIGNAL_DATE.isoformat(), first),
            )
        current = cap_comparison(self.settings, TRADE_DATE)["current"]
        self.assertEqual((current["status"], current["scoring"]), ("scored", "before_company_history_cut"))
        self.assertEqual({row["ticker"] for row in current["capped"]}, set(published))

    def test_a_ranking_no_known_rule_reproduces_is_not_rebuilt(self) -> None:
        self._seed(self.settings, 2)
        self._review(self.settings)
        with connect(self.settings) as conn:
            conn.execute("UPDATE candidate_outcomes SET score = score + 0.5 WHERE candidate_rank = 7")
        history = cap_comparison(self.settings, TRADE_DATE)["history"]
        self.assertEqual(
            history["not_rebuilt"],
            [
                {
                    "signal_date": "2026-11-18",
                    "review_date": "2026-11-19",
                    "pick_count": 3,
                    "cap_reason": "weak_breadth_cap_3",
                    "reason": "stored_ranking_not_reproduced",
                }
            ],
        )
        self.assertEqual((history["undersized_sessions"], history["rebuilt_sessions"]), (1, 0))

    def test_a_different_published_basket_is_not_rebuilt(self) -> None:
        self._seed(self.settings, 2)
        published = self._review(self.settings)
        with connect(self.settings) as conn:
            conn.execute("UPDATE picks SET selection_bucket = 'score_fill' WHERE ticker = ?", (published[0],))
        history = cap_comparison(self.settings, TRADE_DATE)["history"]
        self.assertEqual([row["reason"] for row in history["not_rebuilt"]], ["published_basket_not_reproduced"])

    def test_a_basket_republished_after_its_review_is_never_scored(self) -> None:
        # (reviewed size, republished size): the review's own size decides whether it was capped.
        for reviewed, republished, undersized in ((3, 5, 1), (5, 3, 0)):
            with self.subTest(reviewed=reviewed):
                settings = self._settings()
                self._seed(settings)
                with patch("stock_expert.services._pilot_applies_to_signal_date", return_value=False):
                    self._review(settings, pick_count=reviewed)
                    generate_picks(settings, SIGNAL_DATE, pick_count=republished)
                with connect(settings) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0], republished)
                history = cap_comparison(settings, TRADE_DATE)["history"]
                self.assertEqual((history["undersized_sessions"], history["scored_sessions"]), (undersized, 0))
                self.assertEqual(
                    [(row["pick_count"], row["reason"]) for row in history["not_rebuilt"]],
                    [(3, "published_basket_changed_after_review")] * undersized,
                )

    def test_an_unpriced_published_pick_is_a_missing_outcome_not_a_changed_basket(self) -> None:
        self._seed(self.settings, 2)
        published = [pick.ticker for pick in generate_picks(self.settings, SIGNAL_DATE, dry_run=True, selection_strategy="bucketed")]
        self._review(self.settings, without={published[0]})
        payload = cap_comparison(self.settings, TRADE_DATE)
        self.assertEqual((payload["current"]["status"], payload["current"]["pick_count"]), ("incomplete_outcomes", 3))
        self.assertEqual([row["ticker"] for row in payload["history"]["incomplete_outcomes"][0]["missing"]], published[:1])

    def test_prices_the_review_did_not_read_never_mark_a_basket_as_changed(self) -> None:
        # The unpriced pick has a price only in an older import or a non-operational Yahoo snapshot.
        for source in ("daily_csv", "yahoo_ohlcv"):
            with self.subTest(source=source):
                settings = self._settings()
                self._seed(settings, 2)
                published = [pick.ticker for pick in generate_picks(settings, SIGNAL_DATE)]
                extra = published[0]
                persist_daily_snapshot(
                    settings, TRADE_DATE, source, "data", [market_row(extra, TRADE_DATE)], [(extra, TRADE_DATE, 10.0, 11.0, 1_000_000.0)]
                )
                self._seed_review_day(settings, {extra})
                review_output(settings, TRADE_DATE)
                payload = cap_comparison(settings, TRADE_DATE)
                self.assertEqual((payload["current"]["status"], payload["current"]["pick_count"]), ("incomplete_outcomes", 3))
                self.assertEqual(payload["history"]["not_rebuilt"], [])

    def test_a_published_pick_below_the_stored_ranks_uses_its_review_result(self) -> None:
        self._seed(self.settings, 2)
        self._review(self.settings)
        entries = cap_comparison(self.settings, TRADE_DATE)["current"]["capped"]
        deepest = max(entries, key=lambda row: row["operational_rank"])
        with connect(self.settings) as conn:
            conn.execute("DELETE FROM candidate_outcomes WHERE ticker = ?", (deepest["ticker"],))
        current = cap_comparison(self.settings, TRADE_DATE)["current"]
        self.assertEqual(current["status"], "scored")
        self.assertAlmostEqual(
            next(row["return"] for row in current["capped"] if row["ticker"] == deepest["ticker"]), deepest["return"], places=4
        )

    def test_breadth_wins_when_both_rules_apply(self) -> None:
        self._seed(self.settings, 2)
        self._earlier_outcomes(self.settings, [0.01, 0.01, 0.01, -0.09, -0.09])
        self._review(self.settings)
        self.assertEqual(cap_comparison(self.settings, TRADE_DATE)["current"]["cap_reason"], "weak_breadth_cap_3")

    def test_rolling_cap_needs_the_evidence_gate_once_it_shipped(self) -> None:
        self._seed(self.settings)
        self._earlier_outcomes(self.settings, [0.01, 0.01, 0.01, -0.09, -0.09])
        self._review(self.settings, pick_count=3)
        with patch("stock_expert.services.TOP_THREE_GATE_START", SIGNAL_DATE):
            history = cap_comparison(self.settings, TRADE_DATE)["history"]
        self.assertEqual([row["reason"] for row in history["not_rebuilt"]], ["cap_reason_unknown"])

    def test_missing_snapshot_or_outcomes_are_counted(self) -> None:
        self._seed(self.settings, 2)
        self._review(self.settings)
        with connect(self.settings) as conn:
            conn.execute("DELETE FROM candidate_outcomes")
        history = cap_comparison(self.settings, TRADE_DATE)["history"]
        self.assertEqual([row["reason"] for row in history["not_rebuilt"]], ["no_candidate_outcomes"])
        with connect(self.settings) as conn:
            conn.execute("UPDATE review_runs SET signal_snapshot_id = NULL")
        payload = cap_comparison(self.settings, TRADE_DATE)
        self.assertEqual(
            [(row["reason"], row["pick_count"]) for row in payload["history"]["not_rebuilt"]],
            [("signal_snapshot_unavailable", 3)],
        )
        self.assertEqual(payload["current"]["status"], "not_rebuilt")

    def test_a_missing_outcome_leaves_the_session_out_of_the_averages(self) -> None:
        self._seed(self.settings, 2)
        full = [
            pick.ticker for pick in generate_picks(self.settings, SIGNAL_DATE, pick_count=5, dry_run=True, selection_strategy="bucketed")
        ]
        self._review(self.settings, without={full[-1]})
        payload = cap_comparison(self.settings, TRADE_DATE)
        history = payload["history"]
        self.assertEqual(payload["current"]["status"], "incomplete_outcomes")
        self.assertEqual((history["rebuilt_sessions"], history["scored_sessions"]), (1, 0))
        self.assertEqual(
            history["incomplete_outcomes"],
            [
                {
                    "signal_date": "2026-11-18",
                    "review_date": "2026-11-19",
                    "cap_reason": "weak_breadth_cap_3",
                    "missing": [{"ticker": full[-1], "reason": "no_stored_outcome"}],
                }
            ],
        )
        self.assertIsNone(self._reason_row(payload, "weak_breadth_cap_3")["full"]["avg_session_return"])

    def test_unreviewed_session_shows_baskets_without_returns(self) -> None:
        self._seed(self.settings, 2)
        published = generate_picks(self.settings, SIGNAL_DATE)
        self._seed_review_day(self.settings)
        current = json.loads(review_output(self.settings, TRADE_DATE, dry_run=True))["cap_comparison"]["current"]
        self.assertEqual((current["status"], current["cap_reason"]), ("no_persisted_review", "weak_breadth_cap_3"))
        self.assertEqual([row["ticker"] for row in current["capped"]], [pick.ticker for pick in published])
        self.assertEqual(len(current["full"]), 5)
        self.assertEqual({row["return"] for row in current["full"]}, {None})

    def test_missing_signal_date_is_reported(self) -> None:
        payload = cap_comparison(self.settings, TRADE_DATE)
        self.assertEqual(payload["current"]["status"], "no_picks")
        self.assertEqual(payload["history"]["reviewed_sessions"], 0)

    def test_later_data_never_changes_an_earlier_comparison(self) -> None:
        self._seed(self.settings, 2)
        self._review(self.settings)
        before = cap_comparison(self.settings, TRADE_DATE)
        # Later re-imports of the signal date and of a history date, then a later review.
        self._seed_day(self.settings, len(SEED_DAYS) - 1, 10, volume=5_000_000.0)
        self._seed_day(self.settings, 2, 1, volume=5_000_000.0)
        generate_picks(self.settings, TRADE_DATE)
        persist_daily_snapshot(
            self.settings,
            NEXT_DATE,
            "daily_csv",
            "data",
            [market_row(t, NEXT_DATE) for t in TICKERS],
            [(t, NEXT_DATE, 10.0, 11.0, 1_000_000.0) for t in TICKERS],
        )
        review_output(self.settings, NEXT_DATE)
        self.assertEqual(cap_comparison(self.settings, TRADE_DATE), before)
        self.assertEqual(cap_comparison(self.settings, NEXT_DATE)["history"]["reviewed_sessions"], 2)

    def test_printed_in_both_outputs_without_writes(self) -> None:
        self._seed(self.settings, 2)
        generate_picks(self.settings, SIGNAL_DATE)
        self._seed_review_day(self.settings)
        persisted = json.loads(review_output(self.settings, TRADE_DATE))
        self.assertNotIn("cap_comparison", persisted)
        before = self._dump(self.settings)
        comparison = json.loads(bucketed_strategy_comparison_output(self.settings, TRADE_DATE))
        dry_run = json.loads(review_output(self.settings, TRADE_DATE, dry_run=True))
        self.assertEqual(self._dump(self.settings), before)
        self.assertEqual(comparison["cap_comparison"], dry_run["cap_comparison"])
        self.assertIn("overnight gap", comparison["cap_comparison"]["note"])

    def test_a_reporting_error_does_not_break_the_routine_comparison(self) -> None:
        self._seed(self.settings, 2)
        self._review(self.settings)
        with patch("stock_expert.services.cap_comparison", side_effect=RuntimeError("boom")):
            payload = json.loads(bucketed_strategy_comparison_output(self.settings, TRADE_DATE))
        self.assertEqual(payload["cap_comparison"]["error"], "RuntimeError: boom")
        self.assertEqual(len(payload["strategies"]), 2)

    def test_operational_selection_and_exposure_are_unchanged(self) -> None:
        def flow(settings: Settings) -> tuple[object, ...]:
            self._seed(settings, 2)
            published = generate_picks(settings, SIGNAL_DATE)
            self._seed_review_day(settings)
            review_output(settings, TRADE_DATE)
            bucketed_strategy_comparison_output(settings, TRADE_DATE)
            review_output(settings, TRADE_DATE, dry_run=True)
            with connect(settings) as conn:
                prices = [dict(row) for row in conn.execute("SELECT open_price, close_price FROM stocks WHERE date = ?", (SIGNAL_DATE.isoformat(),))]
            exposure = adaptive_pick_exposure(settings, [_Bar(**row) for row in prices], SIGNAL_DATE)
            generate_picks(settings, TRADE_DATE)
            return published, exposure, rank_candidates(settings, TRADE_DATE), self._dump(settings, True)

        with patch("stock_expert.services.cap_comparison", return_value=None):
            without = flow(self._settings())
        with_comparison = flow(self.settings)
        self.assertEqual(with_comparison, without)
        self.assertEqual(len(with_comparison[0]), 3)
        self.assertEqual(with_comparison[1]["pick_count_cap"], 3)
        self.assertEqual(with_comparison[1]["policy"], "reduced_for_weak_breadth")


class _Bar:
    def __init__(self, open_price: float, close_price: float) -> None:
        self.open_price = open_price
        self.close_price = close_price


if __name__ == "__main__":
    unittest.main()
