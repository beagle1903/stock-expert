from __future__ import annotations

import json
import unittest
import uuid
from datetime import date
from pathlib import Path
import shutil
from unittest.mock import patch

from stock_expert.config import Settings
from stock_expert.database import (
    connect,
    ensure_strategy_pilot,
    get_candidate_outcomes,
    get_conflicting_review_runs,
    get_latest_snapshot_id,
    get_signal_window_coverage,
    get_strategy_pilot_baskets,
    init_db,
    insert_review_run,
    persist_daily_snapshot,
    persist_review_bundle,
    replace_picks_and_strategy_pilot_baskets,
    replace_strategy_pilot_baskets,
)
from stock_expert.models import MarketSnapshot, PickRow, PriceBar, SignalRow, Weights
from stock_expert.services import (
    RankingContext,
    ReviewDateNotTradingSession,
    ReviewEvidenceConflict,
    _attribution_for_pick,
    apply_fade_then_rechase_penalty,
    bucketed_strategy_comparison_output,
    cap_setup_penalty_for_strong_momentum,
    check_review_evidence,
    classify_missed_mover,
    daily_summary,
    downside_risk_output,
    generate_bucketed_picks,
    generate_picks,
    market_context_for_dates,
    market_context_score_penalty,
    next_review_weights,
    picks_output,
    rank_candidates,
    review_evidence_conflict_message,
    review_output,
    rolling_candidate_diagnostics,
    rolling_review_weights,
    strategy_pilot_payload,
    weak_market_breadth,
)
from stock_expert.signals import (
    compute_fundamental_adjustment,
    compute_quality_adjustment,
    compute_setup_penalty,
    compute_technical_adjustment,
    score_signal,
)
from stock_expert.trading_calendar import next_trading_session


class MarketContextTests(unittest.TestCase):
    def test_market_context_marks_political_shock_window(self) -> None:
        context = market_context_for_dates(date(2026, 5, 21), date(2026, 5, 22), date(2026, 5, 25), date(2026, 5, 26))

        self.assertEqual(
            [entry["tag"] for entry in context["tags"]],
            [
                "political_shock_session",
                "political_shock_follow_through",
                "political_shock_follow_through",
                "half_holiday_low_liquidity",
            ],
        )
        self.assertEqual(
            [entry["date"] for entry in context["tags"]],
            ["2026-05-21", "2026-05-22", "2026-05-25", "2026-05-26"],
        )
        self.assertIn("exogenous political-shock", context["interpretation"])
        self.assertEqual(context["selection_policy"], "shock_mode_penalty")

    def test_half_holiday_uses_liquidity_policy_without_shock_penalty(self) -> None:
        context = market_context_for_dates(date(2026, 5, 26))

        self.assertEqual(context["selection_policy"], "reduced_liquidity")
        self.assertIn("low-liquidity", context["interpretation"])

    def test_republic_day_eve_half_day_uses_liquidity_policy(self) -> None:
        context = market_context_for_dates(date(2026, 10, 28))

        self.assertEqual(context["selection_policy"], "reduced_liquidity")
        self.assertEqual(
            context["tags"],
            [{"date": "2026-10-28", "tag": "half_holiday_low_liquidity"}],
        )

    def test_full_session_keeps_normal_policy(self) -> None:
        context = market_context_for_dates(date(2026, 10, 27))

        self.assertEqual(context["selection_policy"], "normal")
        self.assertEqual(context["tags"], [])
        self.assertIsNone(context["interpretation"])


class EnrichmentSignalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = MarketSnapshot(
            date=date(2026, 4, 21),
            ticker="AAA",
            company_name="AAA",
            last_price=10.0,
            high_price=11.0,
            low_price=9.5,
            daily_change_pct=6.0,
            volume=1_000_000,
            weekly_perf_pct=5.0,
            monthly_perf_pct=8.0,
            ytd_perf_pct=10.0,
            yearly_perf_pct=12.0,
            technical_hourly="Güçlü Al",
            technical_daily="Güçlü Al",
            technical_weekly="Al",
            technical_monthly="Nötr",
            avg_volume_3m=500_000,
            market_cap=12_000_000_000,
            beta=0.9,
            revenue=2_100_000_000,
            pe_ratio=12.0,
        )
        self.price = PriceBar(ticker="AAA", date=date(2026, 4, 21), open_price=9.0, close_price=10.0, volume=1_000_000)

    def test_technical_labels_produce_bounded_adjustment(self) -> None:
        self.assertGreater(compute_technical_adjustment(self.snapshot), 0.0)
        bearish = self.snapshot.__class__(**{**self.snapshot.__dict__, "technical_daily": "Güçlü Sat", "technical_weekly": "Sat"})
        self.assertLess(compute_technical_adjustment(bearish), 0.0)

    def test_quality_and_fundamental_adjustments_are_bounded(self) -> None:
        quality = compute_quality_adjustment(self.snapshot, self.price)
        fundamental = compute_fundamental_adjustment(self.snapshot)
        self.assertLessEqual(abs(quality), 0.05)
        self.assertLessEqual(abs(fundamental), 0.04)

    def test_setup_penalty_discounts_weak_snapshot_context(self) -> None:
        weak = self.snapshot.__class__(
            **{
                **self.snapshot.__dict__,
                "technical_daily": "Güçlü Sat",
                "technical_weekly": "Sat",
                "revenue": 0,
                "pe_ratio": -12,
            }
        )

        self.assertEqual(compute_setup_penalty(self.snapshot, self.price), 0.0)
        self.assertGreater(compute_setup_penalty(weak, self.price), 0.08)

    def test_setup_penalty_discounts_stretched_snapshot_context(self) -> None:
        stretched = self.snapshot.__class__(
            **{
                **self.snapshot.__dict__,
                "daily_change_pct": 9.2,
                "weekly_perf_pct": 22.0,
                "monthly_perf_pct": 34.0,
            }
        )

        self.assertEqual(compute_setup_penalty(stretched, self.price), 0.05)

    def test_strong_momentum_technical_context_caps_setup_penalty(self) -> None:
        strong = SignalRow(
            ticker="AAA",
            date=date(2026, 4, 21),
            momentum=0.92,
            volume_spike=0.8,
            technical=0.06,
            liquidity=1.0,
        )
        weak_technical = SignalRow(
            ticker="BBB",
            date=date(2026, 4, 21),
            momentum=0.92,
            volume_spike=0.8,
            technical=0.03,
            liquidity=1.0,
        )

        self.assertEqual(cap_setup_penalty_for_strong_momentum(strong, 0.075), 0.03)
        self.assertEqual(cap_setup_penalty_for_strong_momentum(weak_technical, 0.075), 0.075)

    def test_adjustments_do_not_overpower_bad_base_signal(self) -> None:
        weak = SignalRow(ticker="AAA", date=date(2026, 4, 21), momentum=0.1, volume_spike=0.1)
        strong = SignalRow(ticker="BBB", date=date(2026, 4, 21), momentum=0.9, volume_spike=0.9)
        weights = Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)
        weak_total = score_signal(weak, weights) + compute_technical_adjustment(self.snapshot) + compute_quality_adjustment(self.snapshot, self.price) + compute_fundamental_adjustment(self.snapshot)
        strong_total = score_signal(strong, weights)
        self.assertLess(weak_total, strong_total)

    def test_chase_penalty_still_reduces_enriched_score(self) -> None:
        from stock_expert.services import apply_same_day_chase_penalty

        enriched_score = 1.08
        penalized = apply_same_day_chase_penalty(self._settings_stub(), enriched_score, 10.0)
        self.assertLess(penalized, enriched_score)

    def test_fade_then_rechase_skips_immediate_limit_up_continuation(self) -> None:
        settings = self._settings_stub()
        score = apply_fade_then_rechase_penalty(
            settings,
            1.2,
            prior_returns_pct=[1.0, 9.9],
            reduced_breadth=True,
        )
        self.assertEqual(score, 1.2)

    def test_fade_then_rechase_penalizes_older_limit_up_then_reselect(self) -> None:
        settings = self._settings_stub()
        score = apply_fade_then_rechase_penalty(
            settings,
            1.2,
            prior_returns_pct=[9.9, -5.6],
            reduced_breadth=False,
        )
        self.assertLess(score, 1.2)
        reduced = apply_fade_then_rechase_penalty(
            settings,
            1.2,
            prior_returns_pct=[10.0, 5.2],
            reduced_breadth=True,
        )
        self.assertLess(reduced, score)

    def test_fade_then_rechase_extra_uses_live_breadth_not_rolling_cap(self) -> None:
        settings = self._settings_stub()
        strong = [
            PriceBar(ticker=f"A{i}", date=date(2026, 4, 21), open_price=10.0, close_price=11.0, volume=1_000_000)
            for i in range(10)
        ]
        weak = [
            PriceBar(ticker=f"B{i}", date=date(2026, 4, 21), open_price=11.0, close_price=10.0, volume=1_000_000)
            for i in range(10)
        ]
        self.assertFalse(weak_market_breadth(settings, strong))
        self.assertTrue(weak_market_breadth(settings, weak))

    def test_setup_penalized_limit_up_is_not_an_actionable_miss(self) -> None:
        settings = self._settings_stub()
        mover = {
            "ticker": "UNLU",
            "close_change_return": 0.10,
            "close_price": 10.0,
            "volume": settings.low_liquidity_threshold,
        }
        pick = PickRow(
            date=date(2026, 4, 20),
            ticker="UNLU",
            score=0.2,
            momentum=0.4,
            volume=0.4,
            risk="medium",
            setup_penalty=0.095,
        )
        classification, reason = classify_missed_mover(
            settings,
            mover,
            candidate=(237, pick),
        )
        self.assertEqual(classification, "non_actionable")
        self.assertEqual(reason, "setup_penalized_limit_up")

    def test_near_cutoff_note_wins_over_setup_overwrite(self) -> None:
        settings = self._settings_stub()
        pick = PickRow(
            date=date(2026, 4, 20),
            ticker="TKFEN",
            score=0.8,
            momentum=0.8,
            volume=0.8,
            risk="high",
            setup_penalty=0.02,
        )
        attribution = _attribution_for_pick(
            settings,
            (8, pick),
            effective_pick_count=5,
            mover_return=0.0204,
        )
        self.assertEqual(attribution["selection_note"], "near_cutoff")

    def test_selected_pick_rank_outside_top_five_is_not_near_cutoff(self) -> None:
        settings = self._settings_stub()
        pick = PickRow(
            date=date(2026, 4, 20),
            ticker="COV",
            score=0.7,
            momentum=0.7,
            volume=0.7,
            risk="medium",
        )
        attribution = _attribution_for_pick(settings, (8, pick), effective_pick_count=5)
        self.assertEqual(attribution["selection_note"], "below_top_pick_cutoff")

    def test_market_context_score_penalty_flags_shock_downside(self) -> None:
        weak = self.snapshot.__class__(
            **{
                **self.snapshot.__dict__,
                "daily_change_pct": -5.2,
                "technical_hourly": "Sat",
                "technical_daily": "Sat",
            }
        )

        self.assertEqual(market_context_score_penalty(date(2026, 4, 21), weak), 0.0)
        self.assertEqual(market_context_score_penalty(date(2026, 5, 21), weak), 0.16)
        self.assertEqual(market_context_score_penalty(date(2026, 5, 26), weak), 0.0)

    def _settings_stub(self) -> Settings:
        return Settings(base_dir=Path("."), data_dir=Path("data"), db_path=Path("data/test.db"))


class ReviewOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"review_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.settings)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def test_dry_run_review_does_not_persist(self) -> None:
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_weights", return_value=None),
            patch("stock_expert.services.insert_weights") as insert_weights,
            patch("stock_expert.services.persist_review_bundle") as persist_review_bundle,
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=True))

        insert_weights.assert_not_called()
        persist_review_bundle.assert_not_called()
        self.assertTrue(payload["dry_run"])
        self.assertIsNone(payload["review_run_id"])

    def test_normal_review_persists(self) -> None:
        recent_rows = [{"ticker": "AAA", "score": 1.0, "open_price": 10.0, "close_price": 11.0}]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_weights", return_value=None),
            patch("stock_expert.services.persist_review_bundle", return_value=(7, True)) as persist_review_bundle,
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        persist_review_bundle.assert_called_once()
        self.assertFalse(payload["dry_run"])
        self.assertEqual(payload["review_run_id"], 7)

    def test_normal_review_recomputes_candidate_ranking_without_rewriting_picks(self) -> None:
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]) as generate_picks,
            patch("stock_expert.services.get_pick_results", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_weights", return_value=None),
        ):
            review_output(self.settings, date(2026, 4, 21), dry_run=False)

        generate_picks.assert_called_once_with(
            self.settings,
            date(2026, 4, 20),
            dry_run=True,
            ranking_context=None,
        )

    def test_review_win_rate_requires_four_percent_return(self) -> None:
        recent_rows = [
            {"ticker": "AAA", "score": 1.0, "open_price": 100.0, "close_price": 103.0},
            {"ticker": "BBB", "score": 1.0, "open_price": 100.0, "close_price": 104.0},
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_weights", return_value=None),
            patch("stock_expert.services.persist_review_bundle", return_value=(7, True)) as persist_review_bundle,
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        self.assertEqual(payload["performance"]["avg_return"], 0.035)
        self.assertEqual(payload["performance"]["win_rate"], 0.5)
        self.assertEqual(payload["performance"]["min_win_return"], 0.04)
        self.assertEqual(payload["performance"]["pick_count"], 2)
        self.assertEqual(payload["performance"]["wins"], 1)

    def test_review_marks_missing_prior_picks_as_operational_gap(self) -> None:
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_weights", return_value=None),
            patch("stock_expert.services.get_review_run", return_value=None),
            patch("stock_expert.services.insert_weights") as insert_weights,
            patch("stock_expert.services.persist_review_bundle") as persist_review_bundle,
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        insert_weights.assert_not_called()
        persist_review_bundle.assert_not_called()
        self.assertIsNone(payload["review_run_id"])
        self.assertEqual(payload["performance"]["evaluation_status"], "no_prior_picks")
        self.assertIn("No persisted picks", payload["performance"]["note"])
        self.assertEqual(payload["performance"]["pick_count"], 0)
        self.assertEqual(payload["reviewed_picks"], [])

    def test_review_persists_incomplete_pilot_session_when_prices_are_missing(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 20),
            weights=Weights(
                date=date(2026, 4, 20),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        replace_strategy_pilot_baskets(
            self.settings,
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
                },
                {
                    "strategy": "bucketed",
                    "ticker": "BBB",
                    "selection_rank": 1,
                    "candidate_rank": 2,
                    "score": 0.9,
                    "selection_bucket": "core_momentum",
                },
            ],
        )
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.rank_candidates", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=[]),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=7),
            patch(
                "stock_expert.services.get_persisted_pick_count",
                return_value=1,
            ),
        ):
            payload = json.loads(
                review_output(
                    self.settings,
                    date(2026, 4, 21),
                    dry_run=False,
                )
            )

        with connect(self.settings) as conn:
            sessions = conn.execute(
                """
                SELECT strategy, evaluated_count, is_complete
                FROM strategy_pilot_sessions
                ORDER BY strategy
                """
            ).fetchall()
        self.assertEqual(
            payload["performance"]["evaluation_status"],
            "missing_price_outcomes",
        )
        self.assertTrue(payload["performance"]["incomplete"])
        self.assertEqual(payload["performance"]["persisted_pick_count"], 1)
        self.assertIn("target prices", payload["performance"]["note"])
        self.assertEqual(
            [
                (row["strategy"], row["evaluated_count"], row["is_complete"])
                for row in sessions
            ],
            [
                ("bucketed", 0, 0),
                ("score_ranked", 0, 0),
            ],
        )

    def test_partial_price_outcomes_report_incomplete_review(self) -> None:
        recent_rows = [
            {
                "ticker": "AAA",
                "score": 1.0,
                "selection_bucket": "core_momentum",
                "open_price": 100.0,
                "close_price": 105.0,
            }
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.rank_candidates", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch(
                "stock_expert.services.get_persisted_pick_count",
                return_value=2,
            ),
            patch(
                "stock_expert.services.persist_review_bundle",
                return_value=(7, True),
            ),
        ):
            payload = json.loads(
                review_output(self.settings, date(2026, 4, 21), dry_run=False)
            )

        self.assertEqual(
            payload["performance"]["evaluation_status"],
            "missing_price_outcomes",
        )
        self.assertTrue(payload["performance"]["incomplete"])
        self.assertEqual(payload["performance"]["persisted_pick_count"], 2)
        self.assertEqual(payload["performance"]["pick_count"], 1)
        self.assertEqual(payload["performance"]["missing_price_count"], 1)

    def test_pre_start_review_uses_historical_weights_and_strategy(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 22),
            weights=Weights(
                date=date(2026, 4, 22),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        recent_rows = [
            {
                "ticker": "AAA",
                "score": 1.0,
                "selection_bucket": "score_ranked",
                "open_price": 100.0,
                "close_price": 90.0,
            }
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.rank_candidates", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch(
                "stock_expert.services.get_weights_as_of",
                return_value=Weights(
                    date=date(2026, 4, 20),
                    momentum_weight=0.8,
                    volume_weight=0.2,
                ),
            ),
            patch(
                "stock_expert.services.get_recent_review_runs",
                return_value=[
                    {"avg_return": -0.10, "win_rate": 0.0}
                    for _ in range(19)
                ],
            ),
            patch(
                "stock_expert.services.persist_review_bundle",
                return_value=(7, True),
            ) as persist_review_bundle,
        ):
            payload = json.loads(
                review_output(self.settings, date(2026, 4, 21), dry_run=False)
            )

        persisted_weights = persist_review_bundle.call_args.kwargs["weights"]
        self.assertEqual(persisted_weights.momentum_weight, 0.78)
        self.assertEqual(persisted_weights.volume_weight, 0.22)
        self.assertFalse(payload["strategy_pilot"]["signal_date_eligible"])
        self.assertEqual(
            payload["strategy_pilot"]["selected_strategy"],
            "score_ranked",
        )

    def test_dry_run_missed_mover_uses_wide_candidate_attribution(self) -> None:
        top_picks = [
            PickRow(date=date(2026, 4, 20), ticker=f"AAA{i}", score=1.0 - i / 100, momentum=1.0, volume=1.0, risk="high")
            for i in range(5)
        ]
        wide_candidates = [
            PickRow(date=date(2026, 4, 20), ticker=f"AAA{i}", score=1.0 - i / 100, momentum=1.0, volume=1.0, risk="high")
            for i in range(59)
        ] + [
            PickRow(date=date(2026, 4, 20), ticker="BBB", score=0.4, momentum=0.8, volume=0.7, risk="high")
        ]
        movers = [
            {
                "ticker": "BBB",
                "date": "2026-04-21",
                "day_return": 0.08,
                "close_price": 10.0,
                "volume": self.settings.low_liquidity_threshold,
            }
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=top_picks),
            patch("stock_expert.services.rank_candidates", return_value=wide_candidates),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=movers),
            patch("stock_expert.services.get_latest_weights", return_value=None),
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=True))

        attribution = payload["missed_actionable"][0]["attribution"]
        self.assertEqual(attribution["candidate_rank"], 60)
        self.assertEqual(attribution["selection_note"], "below_top_pick_cutoff")

    def test_review_uses_adaptive_pick_count_for_attribution_and_bucketed_comparison(self) -> None:
        selected = [
            PickRow(date=date(2026, 4, 20), ticker=f"AAA{i}", score=1.0 - i / 100, momentum=1.0, volume=1.0, risk="high")
            for i in range(3)
        ]
        candidates = selected + [
            PickRow(date=date(2026, 4, 20), ticker="BBB", score=0.7, momentum=0.8, volume=0.8, risk="high")
        ]
        prices = [
            PriceBar(ticker=pick.ticker, date=date(2026, 4, 20), open_price=9.5, close_price=10.0, volume=1_000_000)
            for pick in candidates
        ]
        candidate_outcomes = []
        # #43: adaptive top 3 needs at least 10 complete review-owned sessions.
        for session in range(10):
            review_date = date(2026, 3, 1 + session)
            for rank in range(1, 6):
                candidate_outcomes.append(
                    {
                        "review_run_id": session + 1,
                        "review_date": review_date.isoformat(),
                        "candidate_rank": rank,
                        "return_pct": 0.05 if rank <= 3 else -0.15,
                        "setup_penalty": 0.0,
                        "technical": 0.0,
                        "selected_score_ranked": 1 if rank <= 5 else 0,
                        "selected_bucketed": 0,
                    }
                )
        movers = [
            {
                "ticker": "BBB",
                "date": "2026-04-21",
                "day_return": 0.08,
                "close_price": 10.0,
                "volume": self.settings.low_liquidity_threshold,
            }
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=selected),
            patch("stock_expert.services.rank_candidates", return_value=candidates),
            patch("stock_expert.services.get_pick_results", return_value=[{"ticker": "AAA0", "score": 1.0, "open_price": 100.0, "close_price": 105.0}]),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_candidate_outcomes", return_value=candidate_outcomes),
            patch("stock_expert.services.get_top_movers", return_value=movers),
            patch("stock_expert.services.get_latest_weights", return_value=None),
            patch("stock_expert.services.persist_review_bundle", return_value=(7, True)),
            patch("stock_expert.services.generate_bucketed_picks", return_value=selected) as generate_bucketed_picks,
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        self.assertEqual(payload["missed_actionable"][0]["attribution"]["selection_note"], "excluded_by_breadth_cap")
        generate_bucketed_picks.assert_called_once_with(
            self.settings,
            date(2026, 4, 20),
            pick_count=3,
            ranking_context=None,
        )

    def test_review_includes_pick_and_missed_mover_attribution(self) -> None:
        recent_rows = [{"ticker": "AAA", "score": 1.0, "open_price": 100.0, "close_price": 105.0}]
        candidates = [
            PickRow(
                date=date(2026, 4, 20),
                ticker="AAA",
                score=1.0,
                momentum=0.9,
                volume=0.8,
                risk="high",
                technical=0.04,
                fundamental=0.02,
                quality=0.01,
                setup_penalty=0.0,
                ma_trend=1.0,
                liquidity=1.0,
            ),
            PickRow(
                date=date(2026, 4, 20),
                ticker="BBB",
                score=0.9,
                momentum=0.8,
                volume=0.7,
                risk="high",
                setup_penalty=0.05,
            ),
        ]
        movers = [
            {
                "ticker": "BBB",
                "date": "2026-04-21",
                "day_return": 0.08,
                "close_price": 10.0,
                "volume": self.settings.low_liquidity_threshold,
            }
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=candidates),
            patch("stock_expert.services.rank_candidates", return_value=candidates),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_top_movers", return_value=movers),
            patch("stock_expert.services.get_latest_weights", return_value=None),
            patch("stock_expert.services.persist_review_bundle", return_value=(7, True)) as persist_review_bundle,
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        self.assertEqual(payload["reviewed_picks"][0]["ticker"], "AAA")
        self.assertEqual(payload["reviewed_picks"][0]["attribution"]["candidate_rank"], 1)
        self.assertEqual(payload["missed_actionable"][0]["ticker"], "BBB")
        self.assertEqual(payload["missed_actionable"][0]["classification"], "actionable")
        self.assertEqual(payload["missed_actionable"][0]["attribution"]["selection_note"], "penalized_by_setup_context")
        persisted_movers = persist_review_bundle.call_args.kwargs["missed_movers"]
        self.assertEqual(persisted_movers, payload["missed_top_movers"])

    def test_review_reserves_slots_for_near_cutoff_winners_behind_top_movers(self) -> None:
        signal_date = date(2026, 4, 20)
        candidates = [
            PickRow(date=signal_date, ticker=f"CAND{i}", score=1.0 - i / 100, momentum=1.0, volume=1.0, risk="high")
            for i in range(1, 31)
        ]

        def mover(ticker: str, day_return: float) -> dict[str, object]:
            return {
                "ticker": ticker,
                "date": "2026-04-21",
                "day_return": day_return,
                "close_price": 10.0,
                "volume": self.settings.low_liquidity_threshold,
            }

        movers = (
            [mover(f"LIMIT{i}", 0.10) for i in range(12)]
            + [
                mover("CAND1", 0.099),  # unpicked top-rank winner (no target prices in this dry run)
                mover("CAND6", 0.098),  # near cutoff winner
                mover("CAND25", 0.097),  # winner outside the near-cutoff band
                mover("UNRANKED", 0.096),  # winner with no candidate rank
            ]
            + [mover(f"CAND{i}", 0.09 - i / 1000) for i in range(7, 13)]  # six more near-cutoff winners
            + [mover("CAND14", 0.039)]  # near cutoff but below the win threshold
        )
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=candidates[:5]),
            patch("stock_expert.services.rank_candidates", return_value=candidates),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=movers),
            patch("stock_expert.services.get_latest_weights", return_value=None),
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=True))

        tickers = [row["ticker"] for row in payload["missed_top_movers"]]
        self.assertEqual(tickers[:12], [f"LIMIT{i}" for i in range(12)])
        self.assertEqual(tickers[12:], ["CAND1", "CAND6", "CAND7", "CAND8", "CAND9"])
        reserved = payload["missed_top_movers"][12:]
        self.assertTrue(all(row["attribution"]["candidate_rank"] <= 20 for row in reserved))
        self.assertTrue(all(row["attribution"]["selection_note"] == "near_cutoff" for row in reserved[1:]))
        self.assertTrue(all(row["classification"] == "actionable" for row in reserved))
        self.assertEqual(
            len(payload["missed_actionable"]) + len(payload["missed_non_actionable"]),
            len(payload["missed_top_movers"]),
        )

    def test_review_adds_no_reserved_rows_when_top_movers_do_not_fill_the_list(self) -> None:
        signal_date = date(2026, 4, 20)
        candidates = [
            PickRow(date=signal_date, ticker=f"CAND{i}", score=1.0 - i / 100, momentum=1.0, volume=1.0, risk="high")
            for i in range(1, 11)
        ]
        movers = [
            {
                "ticker": ticker,
                "date": "2026-04-21",
                "day_return": day_return,
                "close_price": 10.0,
                "volume": self.settings.low_liquidity_threshold,
            }
            for ticker, day_return in [("CAND6", 0.08), ("OTHER", 0.01), ("CAND7", -0.02)]
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=candidates[:5]),
            patch("stock_expert.services.rank_candidates", return_value=candidates),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_top_movers", return_value=movers),
            patch("stock_expert.services.get_latest_weights", return_value=None),
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=True))

        self.assertEqual(
            [row["ticker"] for row in payload["missed_top_movers"]],
            ["CAND6", "OTHER", "CAND7"],
        )

    def test_persisted_review_wins_require_four_percent_return(self) -> None:
        init_db(self.settings)
        picks = [
            {"ticker": "AAA", "score": 1.0, "open_price": 100.0, "close_price": 103.99},
            {"ticker": "BBB", "score": 1.0, "open_price": 100.0, "close_price": 104.0},
        ]

        review_run_id = insert_review_run(
            settings=self.settings,
            as_of=date(2026, 4, 20),
            review_date=date(2026, 4, 21),
            avg_return=0.03995,
            win_rate=0.5,
            picks=picks,
            weights=Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4),
        )

        with connect(self.settings) as conn:
            review_run = conn.execute("SELECT wins FROM review_runs WHERE id = ?", (review_run_id,)).fetchone()
            pick_results = conn.execute(
                "SELECT ticker, won FROM review_pick_results WHERE review_run_id = ? ORDER BY ticker",
                (review_run_id,),
            ).fetchall()

        self.assertEqual(review_run["wins"], 1)
        self.assertEqual([(row["ticker"], row["won"]) for row in pick_results], [("AAA", 0), ("BBB", 1)])

    def test_normal_review_reuses_existing_run(self) -> None:
        recent_rows = [{"ticker": "AAA", "score": 1.0, "open_price": 10.0, "close_price": 11.0}]
        existing_review = {"id": 7, "momentum_weight": 0.63, "volume_weight": 0.37}
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 4, 21), momentum_weight=0.63, volume_weight=0.37)),
            patch("stock_expert.services.get_review_run", return_value=existing_review),
            patch("stock_expert.services.persist_review_bundle", return_value=(7, False)) as persist_review_bundle,
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        persist_review_bundle.assert_called_once()
        self.assertEqual(payload["review_run_id"], 7)
        self.assertEqual(payload["adjustments"]["momentum_weight"], 0.63)

    def test_persisted_review_records_ranked_candidate_outcomes(self) -> None:
        init_db(self.settings)
        candidates = [
            PickRow(date=date(2026, 4, 20), ticker="AAA", score=1.0, momentum=0.9, volume=0.8, risk="high"),
            PickRow(date=date(2026, 4, 20), ticker="BBB", score=0.9, momentum=0.8, volume=0.7, risk="high", setup_penalty=0.03),
        ]
        prices = [
            PriceBar(ticker="AAA", date=date(2026, 4, 21), open_price=100.0, close_price=105.0, volume=1_000_000),
            PriceBar(ticker="BBB", date=date(2026, 4, 21), open_price=100.0, close_price=110.0, volume=1_000_000),
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.generate_bucketed_picks", return_value=[candidates[1]]),
            patch("stock_expert.services.rank_candidates", return_value=candidates),
            patch("stock_expert.services.get_pick_results", return_value=[{"ticker": "AAA", "score": 1.0, "open_price": 100.0, "close_price": 105.0}]),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch("stock_expert.services.get_latest_weights", return_value=None),
            patch("stock_expert.services.get_review_run", return_value=None),
        ):
            review_output(self.settings, date(2026, 4, 21), dry_run=False)

        outcomes = get_candidate_outcomes(self.settings, limit_sessions=10)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[0]["ticker"], "AAA")
        self.assertEqual(outcomes[0]["candidate_rank"], 1)
        self.assertEqual(outcomes[0]["selected_score_ranked"], 1)
        self.assertEqual(outcomes[1]["selected_bucketed"], 1)

    def test_rolling_candidate_diagnostics_compares_rank_bands_and_strategies(self) -> None:
        rows = [
            {"candidate_rank": 1, "return_pct": 0.05, "setup_penalty": 0.0, "technical": 0.06, "selected_score_ranked": 1, "selected_bucketed": 0},
            {"candidate_rank": 8, "return_pct": 0.10, "setup_penalty": 0.03, "technical": 0.06, "selected_score_ranked": 0, "selected_bucketed": 1},
        ]

        payload = rolling_candidate_diagnostics(rows)

        self.assertEqual(payload["rank_bands"][0]["band"], "1-5")
        self.assertEqual(payload["rank_bands"][1]["band"], "6-20")
        self.assertEqual(payload["strategies"][0]["strategy"], "score_ranked")
        self.assertEqual(payload["strategies"][1]["strategy"], "bucketed")
        self.assertGreater(payload["strategies"][1]["avg_return"], payload["strategies"][0]["avg_return"])

    def test_rolling_candidate_diagnostics_reports_feature_bands(self) -> None:
        def row(return_pct: float, setup_penalty: float, technical: float, move: object = "absent") -> dict[str, object]:
            payload: dict[str, object] = {
                "review_date": "2026-04-21",
                "candidate_rank": 1,
                "return_pct": return_pct,
                "setup_penalty": setup_penalty,
                "technical": technical,
                "selected_score_ranked": 0,
                "selected_bucketed": 0,
            }
            if move != "absent":
                payload["signal_daily_change_pct"] = move
            return payload

        rows = [
            row(0.02, 0.0, -0.01, -1.5),
            row(-0.01, 0.03, 0.0, 0.0),
            row(0.03, 0.05, 0.04, 5.0),
            row(0.00, 0.12, 0.0, 9.99),
            row(0.04, 0.10, 0.06, None),
            row(0.01, 0.0, 0.0),
        ]

        payload = rolling_candidate_diagnostics(rows)
        bands = payload["feature_bands"]

        def counts(name: str) -> list[tuple[str, int]]:
            return [(entry["band"], entry["count"]) for entry in bands[name]]

        self.assertEqual(
            counts("setup_penalty"),
            [("0", 2), ("0-0.05", 1), ("0.05-0.10", 1), (">=0.10", 2)],
        )
        self.assertEqual(counts("technical"), [("<0", 1), ("0", 3), (">0", 2)])
        self.assertEqual(
            counts("signal_day_move"),
            [("<0", 1), ("0-5", 1), ("5-9", 1), (">=9", 1), ("not_captured", 2)],
        )
        not_captured = bands["signal_day_move"][4]
        self.assertEqual(not_captured["wins"], 1)
        self.assertEqual(not_captured["avg_return"], 0.025)
        self.assertEqual(not_captured["win_rate"], 0.5)
        tech_zero = bands["technical"][1]
        self.assertEqual(set(tech_zero), {"band", "count", "wins", "avg_return", "win_rate"})
        self.assertEqual(tech_zero["wins"], 0)
        self.assertEqual(tech_zero["win_rate"], 0.0)
        self.assertIn("reporting-only", payload["note"])
        self.assertIn("overnight gap", payload["note"])

        empty = rolling_candidate_diagnostics([])["feature_bands"]
        self.assertEqual([entry["band"] for entry in empty["signal_day_move"]], ["<0", "0-5", "5-9", ">=9", "not_captured"])
        self.assertTrue(all(entry["count"] == 0 for entry in empty["setup_penalty"]))

    def test_rolling_candidate_diagnostics_recommends_best_cutoff_from_rank_bands(self) -> None:
        rows = [
            {"review_date": "2026-04-21", "candidate_rank": 1, "return_pct": -0.03, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 1, "selected_bucketed": 0},
            {"review_date": "2026-04-21", "candidate_rank": 2, "return_pct": -0.02, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 1, "selected_bucketed": 0},
            {"review_date": "2026-04-21", "candidate_rank": 3, "return_pct": -0.01, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 1, "selected_bucketed": 0},
            {"review_date": "2026-04-21", "candidate_rank": 4, "return_pct": 0.08, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 0, "selected_bucketed": 0},
            {"review_date": "2026-04-21", "candidate_rank": 5, "return_pct": 0.06, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 0, "selected_bucketed": 0},
            {"review_date": "2026-04-22", "candidate_rank": 1, "return_pct": -0.02, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 1, "selected_bucketed": 0},
            {"review_date": "2026-04-22", "candidate_rank": 2, "return_pct": -0.01, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 1, "selected_bucketed": 0},
            {"review_date": "2026-04-22", "candidate_rank": 3, "return_pct": 0.00, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 1, "selected_bucketed": 0},
            {"review_date": "2026-04-22", "candidate_rank": 4, "return_pct": 0.09, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 0, "selected_bucketed": 0},
            {"review_date": "2026-04-22", "candidate_rank": 5, "return_pct": 0.07, "setup_penalty": 0.0, "technical": 0.0, "selected_score_ranked": 0, "selected_bucketed": 0},
        ]

        payload = rolling_candidate_diagnostics(rows)

        self.assertEqual(payload["cutoff_analysis"]["best_cutoff"], "top_5")
        self.assertEqual(payload["cutoff_analysis"]["cutoffs"][0]["cutoff"], "top_3")
        self.assertEqual(payload["cutoff_analysis"]["cutoffs"][1]["cutoff"], "top_5")
        self.assertGreater(
            payload["cutoff_analysis"]["cutoffs"][1]["avg_return"],
            payload["cutoff_analysis"]["cutoffs"][0]["avg_return"],
        )

    def test_picks_output_includes_adjustments_block(self) -> None:
        pick = PickRow(
            date=date(2026, 4, 21),
            ticker="AAA",
            score=0.95,
            momentum=0.8,
            volume=0.7,
            technical=0.03,
            fundamental=0.02,
            quality=0.01,
            setup_penalty=0.02,
            ma_trend=0.6,
            liquidity=0.9,
            risk="medium",
        )
        snapshot = MarketSnapshot(date=date(2026, 5, 21), ticker="AAA", company_name="AAA", last_price=10, high_price=10, low_price=9, daily_change_pct=-5.2, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Sat", technical_daily="Al", technical_weekly="Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15)
        with (
            patch("stock_expert.services.generate_picks", return_value=[pick]),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=[snapshot]),
        ):
            payload = json.loads(picks_output(self.settings, date(2026, 5, 21), dry_run=True))

        self.assertEqual(payload["market_context"]["tags"][0]["tag"], "political_shock_session")
        self.assertIn("adjustments", payload["picks"][0])
        self.assertEqual(payload["picks"][0]["adjustments"]["market_context_score_penalty"], 0.14)
        self.assertEqual(payload["picks"][0]["adjustments"]["total_boost"], 0.06)
        self.assertEqual(payload["picks"][0]["adjustments"]["net_adjustment"], 0.04)
        self.assertEqual(payload["picks"][0]["signals"]["setup_penalty"], 0.02)
        self.assertEqual(payload["picks"][0]["selection_bucket"], "score_ranked")

    def test_picks_output_explains_breadth_reduced_exposure(self) -> None:
        prices = [
            PriceBar(ticker=f"AAA{i}", date=date(2026, 4, 21), open_price=10.0, close_price=9.0 if i < 4 else 11.0, volume=1_000_000)
            for i in range(5)
        ]
        with (
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
        ):
            payload = json.loads(picks_output(self.settings, date(2026, 4, 21), dry_run=True))

        self.assertEqual(payload["exposure"]["advancer_ratio"], 0.2)
        self.assertEqual(payload["exposure"]["pick_count_cap"], 3)
        self.assertEqual(payload["exposure"]["policy"], "reduced_for_weak_breadth")

    def test_picks_output_exposes_active_pilot_strategy(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 21),
            weights=Weights(
                date=date(2026, 4, 21),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        pick = PickRow(
            date=date(2026, 4, 21),
            ticker="BUCKET",
            score=0.8,
            momentum=0.9,
            volume=0.9,
            risk="high",
            selection_bucket="core_momentum",
        )
        with (
            patch("stock_expert.services.generate_picks", return_value=[pick]),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=[]),
        ):
            payload = json.loads(
                picks_output(self.settings, date(2026, 4, 21), dry_run=True)
            )

        self.assertEqual(payload["strategy_pilot"]["status"], "active")
        self.assertEqual(
            payload["strategy_pilot"]["selected_strategy"],
            "bucketed",
        )

    def test_picks_output_explains_rolling_evidence_reduced_exposure(self) -> None:
        prices = [
            PriceBar(ticker=f"AAA{i}", date=date(2026, 4, 21), open_price=9.5, close_price=10, volume=1_000_000)
            for i in range(5)
        ]
        candidate_outcomes = []
        # #43: adaptive top 3 needs at least 10 complete review-owned sessions.
        for session in range(10):
            review_date = date(2026, 3, 1 + session)
            for rank in range(1, 6):
                candidate_outcomes.append(
                    {
                        "review_run_id": session + 1,
                        "review_date": review_date.isoformat(),
                        "candidate_rank": rank,
                        "return_pct": 0.05 if rank <= 3 else -0.15,
                        "setup_penalty": 0.0,
                        "technical": 0.0,
                        "selected_score_ranked": 1 if rank <= 5 else 0,
                        "selected_bucketed": 0,
                    }
                )
        with (
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_candidate_outcomes", return_value=candidate_outcomes),
        ):
            payload = json.loads(picks_output(self.settings, date(2026, 4, 21), dry_run=True))

        self.assertEqual(payload["exposure"]["advancer_ratio"], 1.0)
        self.assertEqual(payload["exposure"]["pick_count_cap"], 3)
        self.assertEqual(payload["exposure"]["policy"], "reduced_for_rolling_top_3")
        self.assertEqual(payload["exposure"]["evidence_cutoff"], "top_3")

    def test_downside_risk_output_flags_same_day_drop_and_hourly_sell(self) -> None:
        picks = [
            PickRow(date=date(2026, 4, 21), ticker="SARKY", score=1.04, momentum=0.93, volume=1.0, risk="high"),
            PickRow(date=date(2026, 4, 21), ticker="GOOD", score=1.0, momentum=0.9, volume=0.9, risk="high"),
        ]
        snapshots = [
            MarketSnapshot(date=date(2026, 4, 21), ticker="SARKY", company_name="SARKY", last_price=10, high_price=11, low_price=9, daily_change_pct=-7.71, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Sat", technical_daily="Güçlü Al", technical_weekly="Nötr", technical_monthly="Güçlü Al", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=20),
            MarketSnapshot(date=date(2026, 4, 21), ticker="GOOD", company_name="GOOD", last_price=10, high_price=11, low_price=9, daily_change_pct=2.0, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Al", technical_daily="Al", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=20),
        ]
        with (
            patch("stock_expert.services.generate_picks", return_value=picks) as generate_picks_mock,
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=snapshots),
        ):
            payload = json.loads(downside_risk_output(self.settings, date(2026, 4, 21)))

        generate_picks_mock.assert_called_once_with(
            self.settings,
            date(2026, 4, 21),
            dry_run=True,
            ranking_context=None,
        )
        self.assertEqual(payload["summary"]["pick_count"], 2)
        self.assertEqual(payload["summary"]["flagged_count"], 1)
        self.assertEqual(payload["summary"]["high_risk_count"], 1)
        self.assertEqual(payload["picks"][0]["ticker"], "SARKY")
        self.assertEqual(payload["picks"][0]["risk_level"], "high")
        self.assertEqual(
            payload["picks"][0]["downside_flags"],
            ["same_day_drop_below_5pct", "hourly_sell_signal"],
        )
        self.assertEqual(payload["picks"][1]["risk_level"], "low")
        self.assertIn("Reporting only", payload["selection_note"])

    def test_bucketed_strategy_comparison_evaluates_score_ranked_and_bucketed(self) -> None:
        score_ranked = [
            PickRow(date=date(2026, 4, 20), ticker="AAA", score=1.1, momentum=0.9, volume=0.8, risk="high", selection_bucket="score_ranked"),
            PickRow(date=date(2026, 4, 20), ticker="BBB", score=1.0, momentum=0.8, volume=0.7, risk="high", selection_bucket="score_ranked"),
        ]
        bucketed = [
            PickRow(date=date(2026, 4, 20), ticker="AAA", score=1.1, momentum=0.9, volume=0.8, risk="high", selection_bucket="core_momentum"),
            PickRow(date=date(2026, 4, 20), ticker="CCC", score=0.9, momentum=0.7, volume=0.9, risk="medium", selection_bucket="coverage_recovery"),
        ]
        prices = [
            PriceBar(ticker="AAA", date=date(2026, 4, 21), open_price=100.0, close_price=105.0, volume=1_000_000),
            PriceBar(ticker="BBB", date=date(2026, 4, 21), open_price=100.0, close_price=98.0, volume=1_000_000),
            PriceBar(ticker="CCC", date=date(2026, 4, 21), open_price=100.0, close_price=110.0, volume=1_000_000),
        ]
        with (
            patch("stock_expert.services.generate_picks", return_value=score_ranked),
            patch("stock_expert.services.generate_bucketed_picks", return_value=bucketed) as generate_bucketed_picks,
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
        ):
            payload = json.loads(bucketed_strategy_comparison_output(self.settings, date(2026, 4, 21)))

        self.assertEqual(payload["strategies"][0]["strategy"], "score_ranked")
        self.assertEqual(payload["strategies"][0]["wins"], 1)
        self.assertEqual(payload["strategies"][1]["strategy"], "bucketed")
        self.assertEqual(payload["strategies"][1]["wins"], 2)
        self.assertEqual(payload["overlap"]["bucketed_only"], ["CCC"])
        self.assertIn(
            "current strategy_pilot selected_strategy",
            payload["selection_note"],
        )
        generate_bucketed_picks.assert_called_once_with(
            self.settings,
            date(2026, 4, 20),
            pick_count=len(score_ranked),
            ranking_context=None,
        )

    def test_attribution_explains_breadth_cap_exclusion(self) -> None:
        candidate = (
            3,
            PickRow(
                date=date(2026, 4, 20),
                ticker="AAA",
                score=0.8,
                momentum=0.8,
                volume=0.8,
                risk="high",
            ),
        )

        attribution = _attribution_for_pick(self.settings, candidate, effective_pick_count=2)

        self.assertEqual(attribution["selection_note"], "excluded_by_breadth_cap")

    def test_next_review_weights_reacts_to_results(self) -> None:
        current = Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)

        strong = next_review_weights(current, avg_return=0.02, win_rate=0.8, missed_actionable_count=0)
        weak = next_review_weights(current, avg_return=-0.01, win_rate=0.2, missed_actionable_count=6)

        self.assertEqual(strong.momentum_weight, 0.63)
        self.assertEqual(strong.volume_weight, 0.37)
        self.assertEqual(weak.momentum_weight, 0.55)
        self.assertEqual(weak.volume_weight, 0.45)

    def test_rolling_review_weights_requires_multiple_sessions(self) -> None:
        current = Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)
        weak_session = {"avg_return": -0.05, "win_rate": 0.0}

        unchanged = rolling_review_weights(current, [weak_session] * 4)
        adjusted = rolling_review_weights(current, [weak_session] * 5)

        self.assertEqual(unchanged.momentum_weight, 0.6)
        self.assertEqual(adjusted.momentum_weight, 0.58)

    def test_active_pilot_freezes_review_weights_and_records_target_prices(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 20),
            weights=Weights(
                date=date(2026, 4, 20),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        recent_rows = [
            {
                "ticker": "AAA",
                "score": 1.0,
                "selection_bucket": "core_momentum",
                "open_price": 100.0,
                "close_price": 90.0,
            }
        ]
        target_prices = [
            PriceBar(
                ticker="AAA",
                date=date(2026, 4, 21),
                open_price=100.0,
                close_price=90.0,
                volume=1_000_000,
            )
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.rank_candidates", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_prices_for_date", return_value=target_prices),
            patch("stock_expert.services.get_top_movers", return_value=[]),
            patch(
                "stock_expert.services.get_weights_as_of",
                return_value=Weights(
                    date=date(2026, 4, 20),
                    momentum_weight=0.8,
                    volume_weight=0.2,
                ),
            ),
            patch(
                "stock_expert.services.get_recent_review_runs",
                return_value=[
                    {"avg_return": -0.10, "win_rate": 0.0}
                    for _ in range(19)
                ],
            ),
            patch(
                "stock_expert.services.persist_review_bundle",
                return_value=(7, True),
            ) as persist_review_bundle,
        ):
            payload = json.loads(
                review_output(self.settings, date(2026, 4, 21), dry_run=False)
            )

        persisted_weights = persist_review_bundle.call_args.kwargs["weights"]
        persisted_target_prices = persist_review_bundle.call_args.kwargs[
            "pilot_target_prices"
        ]
        persisted_strategy_version = persist_review_bundle.call_args.kwargs[
            "strategy_version"
        ]
        self.assertEqual(persisted_weights.momentum_weight, 0.4)
        self.assertEqual(persisted_weights.volume_weight, 0.6)
        self.assertEqual(persisted_target_prices["AAA"], target_prices[0])
        self.assertEqual(
            persisted_strategy_version,
            "bucketed-default-v1:bucketed",
        )
        self.assertEqual(payload["adjustments"]["momentum_weight"], 0.4)
        self.assertEqual(payload["strategy_pilot"]["status"], "active")


class ReviewEvidenceGuardTests(unittest.TestCase):
    EVIDENCE_TABLES = (
        "snapshot_runs",
        "stocks",
        "signals",
        "picks",
        "weights",
        "review_runs",
        "review_pick_results",
        "candidate_outcomes",
        "deep_candidate_outcomes",
        "review_missed_mover_results",
        "strategy_pilot_state",
        "strategy_pilot_picks",
        "strategy_pilot_sessions",
    )

    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"review_guard_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.settings)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def _table_state(self) -> dict[str, list[tuple[object, ...]]]:
        with connect(self.settings) as conn:
            return {
                table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in self.EVIDENCE_TABLES
            }

    @staticmethod
    def _candidate_outcome(ticker: str) -> dict[str, object]:
        return {
            "ticker": ticker,
            "candidate_rank": 1,
            "score": 1.0,
            "momentum": 0.9,
            "volume": 0.8,
            "technical": 0.0,
            "fundamental": 0.0,
            "quality": 0.0,
            "setup_penalty": 0.0,
            "selected_score_ranked": 1,
            "selected_bucketed": 0,
            "bucketed_bucket": None,
            "return_pct": 0.02,
            "won": 0,
        }

    def _seed_review(
        self,
        signal_date: date,
        review_date: date,
        momentum_weight: float = 0.55,
    ) -> int:
        review_id, created = persist_review_bundle(
            self.settings,
            as_of=signal_date,
            review_date=review_date,
            avg_return=0.02,
            win_rate=0.0,
            picks=[{"ticker": "CCC", "score": 1.0, "open_price": 100.0, "close_price": 102.0}],
            weights=Weights(
                date=review_date,
                momentum_weight=momentum_weight,
                volume_weight=round(1.0 - momentum_weight, 2),
            ),
            candidate_outcomes=[self._candidate_outcome("CCC")],
            signal_snapshot_id=None,
        )
        self.assertTrue(created)
        return review_id

    def _seed_signal_basket(
        self,
        signal_date: date,
        review_date: date | None,
        pilot_start: date,
    ) -> int:
        """Store a signal snapshot with one pick and both pilot baskets.

        With a review-date snapshot as well, a persisted review of the pair has
        pick results to write; without one it still closes the pilot baskets.
        Either way an unguarded persisted review would change the database.
        """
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
        if review_date is not None:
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
        ensure_strategy_pilot(
            self.settings,
            signal_date=pilot_start,
            weights=Weights(date=pilot_start, momentum_weight=0.4, volume_weight=0.6),
        )
        replace_picks_and_strategy_pilot_baskets(
            self.settings,
            rows=[
                PickRow(date=signal_date, ticker="AAA", score=1.0, momentum=0.9, volume=0.8, risk="high"),
            ],
            target_date=signal_date,
            snapshot_id=signal_snapshot_id,
            signal_date=signal_date,
            target_trade_date=next_trading_session(signal_date),
            basket_rows=[
                {
                    "strategy": "score_ranked",
                    "ticker": "AAA",
                    "selection_rank": 1,
                    "candidate_rank": 1,
                    "score": 1.0,
                    "selection_bucket": "score_ranked",
                },
                {
                    "strategy": "bucketed",
                    "ticker": "BBB",
                    "selection_rank": 1,
                    "candidate_rank": 2,
                    "score": 0.9,
                    "selection_bucket": "core_momentum",
                },
            ],
        )
        return signal_snapshot_id

    def _seed_review_18_scenario(self) -> int:
        # Review 18 was stored as 2026-04-23 -> 2026-04-24 before 2026-04-23
        # became a confirmed closure; review --date 2026-04-24 now resolves to
        # signal date 2026-04-22.
        self._seed_signal_basket(date(2026, 4, 22), date(2026, 4, 24), pilot_start=date(2026, 4, 20))
        return self._seed_review(date(2026, 4, 23), date(2026, 4, 24))

    def _review_without_guard(self, review_date: date) -> str:
        # Control run: proves the seeded evidence is enough for a persisted
        # review to write, so an unchanged database means the guard held.
        with patch("stock_expert.services.check_review_evidence"):
            return review_output(self.settings, review_date, dry_run=False)

    def _review_keys(self) -> list[tuple[str, str]]:
        with connect(self.settings) as conn:
            return [
                (row["as_of_date"], row["review_date"])
                for row in conn.execute("SELECT as_of_date, review_date FROM review_runs ORDER BY id")
            ]

    def test_persisted_review_refuses_a_review_date_already_reviewed_from_another_signal_date(self) -> None:
        review_id = self._seed_review_18_scenario()
        before = self._table_state()

        with self.assertRaises(ReviewEvidenceConflict) as raised:
            review_output(self.settings, date(2026, 4, 24), dry_run=False)

        self.assertEqual(self._table_state(), before)
        with connect(self.settings) as conn:
            weights = conn.execute(
                "SELECT momentum_weight, volume_weight FROM weights WHERE date = '2026-04-24'"
            ).fetchone()
        self.assertEqual((weights["momentum_weight"], weights["volume_weight"]), (0.55, 0.45))
        self.assertEqual(raised.exception.signal_date, date(2026, 4, 22))
        self.assertEqual(raised.exception.review_date, date(2026, 4, 24))
        self.assertEqual([row["id"] for row in raised.exception.conflicts], [review_id])
        message = str(raised.exception)
        self.assertTrue(message.isascii())
        self.assertIn("Refusing to persist review 2026-04-22 -> 2026-04-24", message)
        self.assertIn(
            f"existing review {review_id} (2026-04-23 -> 2026-04-24) already covers review date 2026-04-24",
            message,
        )
        self.assertIn("overwrite stored weights", message)
        self.assertIn("--dry-run", message)

    def test_dry_run_review_still_runs_when_evidence_conflicts(self) -> None:
        self._seed_review_18_scenario()
        before = self._table_state()

        payload = json.loads(review_output(self.settings, date(2026, 4, 24), dry_run=True))

        self.assertTrue(payload["dry_run"])
        self.assertIsNone(payload["review_run_id"])
        self.assertEqual(payload["signal_date"], "2026-04-22")
        self.assertEqual(payload["review_date"], "2026-04-24")
        self.assertEqual(self._table_state(), before)

    def test_persisted_review_refuses_a_signal_basket_already_reviewed_on_another_date(self) -> None:
        # Review 136 was stored as 2026-11-06 -> 2026-11-07 (a Saturday);
        # review --date 2026-11-09 resolves to the same Friday signal basket.
        # The Friday picks and both snapshots are stored, so the Monday review
        # has pick results to persist if nothing stops it.
        self._seed_signal_basket(date(2026, 11, 6), date(2026, 11, 9), pilot_start=date(2026, 11, 4))
        review_id = self._seed_review(date(2026, 11, 6), date(2026, 11, 7))
        before = self._table_state()

        with self.assertRaises(ReviewEvidenceConflict) as raised:
            review_output(self.settings, date(2026, 11, 9), dry_run=False)

        self.assertEqual(self._table_state(), before)
        message = str(raised.exception)
        self.assertTrue(message.isascii())
        self.assertIn("Refusing to persist review 2026-11-06 -> 2026-11-09", message)
        self.assertIn(
            f"existing review {review_id} (2026-11-06 -> 2026-11-07) already reviewed signal date 2026-11-06",
            message,
        )

        self._review_without_guard(date(2026, 11, 9))
        self.assertEqual(
            self._review_keys(),
            [("2026-11-06", "2026-11-07"), ("2026-11-06", "2026-11-09")],
        )

    def test_exact_key_persisted_rerun_passes_even_when_a_conflicting_row_exists(self) -> None:
        self._seed_signal_basket(date(2026, 4, 20), date(2026, 4, 21), pilot_start=date(2026, 4, 16))
        first = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))
        self.assertIsNotNone(first["review_run_id"])
        # One row shares the review date, one shares the signal basket.
        self._seed_review(date(2026, 4, 17), date(2026, 4, 21))
        self._seed_review(date(2026, 4, 20), date(2026, 4, 22))
        self.assertEqual(
            len(get_conflicting_review_runs(self.settings, date(2026, 4, 20), date(2026, 4, 21))),
            2,
        )
        before = self._table_state()

        check_review_evidence(self.settings, date(2026, 4, 21))
        rerun = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        self.assertEqual(self._table_state(), before)
        self.assertEqual(rerun["review_run_id"], first["review_run_id"])
        self.assertEqual(rerun["signal_date"], "2026-04-20")
        self.assertEqual(rerun["review_date"], "2026-04-21")

    def test_persisted_review_refuses_a_weekend_review_date(self) -> None:
        # 2026-11-14 is a Saturday. Unguarded, the review would close Friday's
        # pilot baskets with no outcomes, and Monday's real review would then
        # skip that basket.
        self._seed_signal_basket(date(2026, 11, 13), None, pilot_start=date(2026, 11, 11))
        before = self._table_state()

        with self.assertRaises(ReviewDateNotTradingSession) as raised:
            review_output(self.settings, date(2026, 11, 14), dry_run=False)

        self.assertIsInstance(raised.exception, ReviewEvidenceConflict)
        self.assertEqual(self._table_state(), before)
        self.assertEqual(raised.exception.signal_date, date(2026, 11, 13))
        self.assertEqual(raised.exception.review_date, date(2026, 11, 14))
        self.assertEqual(raised.exception.conflicts, [])
        message = str(raised.exception)
        self.assertTrue(message.isascii())
        self.assertEqual(
            message,
            "Refusing to persist a review for review date 2026-11-14: it is not an open trading session. "
            "Reviews are recorded only on trading sessions.",
        )
        self.assertEqual(raised.exception.message(cli_hint=False), message)

        self._review_without_guard(date(2026, 11, 14))
        with connect(self.settings) as conn:
            sessions = [
                (row["strategy"], row["review_date"], row["evaluated_count"])
                for row in conn.execute(
                    "SELECT strategy, review_date, evaluated_count FROM strategy_pilot_sessions ORDER BY strategy"
                )
            ]
        self.assertEqual(sessions, [("bucketed", "2026-11-14", 0), ("score_ranked", "2026-11-14", 0)])

    def test_persisted_review_refuses_a_holiday_review_date_with_a_stored_snapshot(self) -> None:
        # 2026-04-23 is a market holiday. A snapshot stored under it would let
        # an unguarded review write a review-136-style row for the holiday.
        self._seed_signal_basket(date(2026, 4, 22), date(2026, 4, 23), pilot_start=date(2026, 4, 20))
        before = self._table_state()

        with self.assertRaises(ReviewDateNotTradingSession):
            review_output(self.settings, date(2026, 4, 23), dry_run=False)

        self.assertEqual(self._table_state(), before)
        self._review_without_guard(date(2026, 4, 23))
        self.assertEqual(self._review_keys(), [("2026-04-22", "2026-04-23")])

    def test_non_session_review_date_is_refused_even_for_its_stored_key(self) -> None:
        self._seed_review(date(2026, 11, 6), date(2026, 11, 7))

        with self.assertRaises(ReviewDateNotTradingSession):
            check_review_evidence(self.settings, date(2026, 11, 7))

    def test_dry_run_review_still_runs_on_a_non_session_date(self) -> None:
        self._seed_signal_basket(date(2026, 11, 13), None, pilot_start=date(2026, 11, 11))
        before = self._table_state()

        payload = json.loads(review_output(self.settings, date(2026, 11, 14), dry_run=True))

        self.assertTrue(payload["dry_run"])
        self.assertIsNone(payload["review_run_id"])
        self.assertEqual(payload["signal_date"], "2026-11-13")
        self.assertEqual(payload["review_date"], "2026-11-14")
        self.assertEqual(self._table_state(), before)

    def test_check_review_evidence_passes_for_the_exact_key_and_empty_history(self) -> None:
        check_review_evidence(self.settings, date(2026, 4, 21))
        self._seed_review(date(2026, 4, 20), date(2026, 4, 21))

        check_review_evidence(self.settings, date(2026, 4, 21))
        check_review_evidence(self.settings, date(2026, 4, 22))

        self._seed_review(date(2026, 4, 23), date(2026, 4, 24))
        with self.assertRaises(ReviewEvidenceConflict):
            check_review_evidence(self.settings, date(2026, 4, 24))

    def test_conflict_message_names_each_collision_side(self) -> None:
        message = review_evidence_conflict_message(
            date(2026, 4, 22),
            date(2026, 4, 24),
            [
                {"id": 18, "as_of_date": "2026-04-23", "review_date": "2026-04-24"},
                {"id": 19, "as_of_date": "2026-04-22", "review_date": "2026-04-27"},
            ],
        )

        self.assertTrue(message.isascii())
        self.assertIn("existing review 18 (2026-04-23 -> 2026-04-24) already covers review date 2026-04-24", message)
        self.assertIn("existing review 19 (2026-04-22 -> 2026-04-27) already reviewed signal date 2026-04-22", message)
        self.assertIn("overwrite stored weights", message)
        self.assertIn("same signal basket", message)
        self.assertTrue(message.endswith(" Use review --date 2026-04-24 --dry-run to inspect."))

    def test_conflict_message_can_omit_the_cli_hint(self) -> None:
        conflicts = [{"id": 18, "as_of_date": "2026-04-23", "review_date": "2026-04-24"}]
        with_hint = review_evidence_conflict_message(date(2026, 4, 22), date(2026, 4, 24), conflicts)
        without_hint = review_evidence_conflict_message(
            date(2026, 4, 22),
            date(2026, 4, 24),
            conflicts,
            cli_hint=False,
        )

        self.assertNotIn("--dry-run", without_hint)
        self.assertNotIn("review --date", without_hint)
        self.assertTrue(without_hint.endswith("overwrite stored weights."))
        self.assertEqual(with_hint, without_hint + " Use review --date 2026-04-24 --dry-run to inspect.")
        conflict = ReviewEvidenceConflict(date(2026, 4, 22), date(2026, 4, 24), conflicts)
        self.assertEqual(str(conflict), with_hint)
        self.assertEqual(conflict.message(cli_hint=False), without_hint)

    def test_exact_key_persisted_rerun_stays_idempotent(self) -> None:
        review_id = self._seed_review(date(2026, 4, 20), date(2026, 4, 21), momentum_weight=0.63)
        recent_rows = [{"ticker": "CCC", "score": 1.0, "open_price": 100.0, "close_price": 102.0}]
        with (
            patch("stock_expert.services.generate_picks", return_value=[]),
            patch("stock_expert.services.generate_bucketed_picks", return_value=[]),
            patch("stock_expert.services.rank_candidates", return_value=[]),
            patch("stock_expert.services.get_pick_results", return_value=recent_rows),
            patch("stock_expert.services.get_top_movers", return_value=[]),
        ):
            payload = json.loads(review_output(self.settings, date(2026, 4, 21), dry_run=False))

        with connect(self.settings) as conn:
            review_count = conn.execute("SELECT COUNT(*) FROM review_runs").fetchone()[0]
        self.assertEqual(review_count, 1)
        self.assertEqual(payload["review_run_id"], review_id)
        self.assertEqual(payload["adjustments"]["momentum_weight"], 0.63)


class OutputAndOrderingTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"ordering_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.settings)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def test_ranking_context_reuses_signal_date_ranking(self) -> None:
        context = RankingContext()
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=[]) as build_signals,
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
        ):
            generate_picks(
                self.settings,
                date(2026, 4, 21),
                dry_run=True,
                ranking_context=context,
            )
            rank_candidates(
                self.settings,
                date(2026, 4, 21),
                ranking_context=context,
            )

        build_signals.assert_called_once()

    def test_enrichment_reorders_close_candidates_but_not_strong_base_signal(self) -> None:
        signals = [
            SignalRow(ticker="AAA", date=date(2026, 4, 21), momentum=0.70, volume_spike=0.70),
            SignalRow(ticker="BBB", date=date(2026, 4, 21), momentum=0.69, volume_spike=0.69),
            SignalRow(ticker="CCC", date=date(2026, 4, 21), momentum=0.95, volume_spike=0.95),
        ]
        snapshots = [
            MarketSnapshot(date=date(2026, 4, 21), ticker="AAA", company_name="AAA", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=4, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Nötr", technical_daily="Nötr", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=100_000_000, pe_ratio=15),
            MarketSnapshot(date=date(2026, 4, 21), ticker="BBB", company_name="BBB", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=4, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Güçlü Al", technical_daily="Güçlü Al", technical_weekly="Al", technical_monthly="Nötr", avg_volume_3m=500_000, market_cap=12_000_000_000, beta=0.9, revenue=2_000_000_000, pe_ratio=12),
            MarketSnapshot(date=date(2026, 4, 21), ticker="CCC", company_name="CCC", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=4, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Nötr", technical_daily="Nötr", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=100_000_000, pe_ratio=15),
        ]
        prices = [PriceBar(ticker=item.ticker, date=date(2026, 4, 21), open_price=9.5, close_price=10, volume=1_000_000) for item in snapshots]

        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=signals),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=snapshots),
            patch("stock_expert.services.passes_risk_filter", return_value=True),
        ):
            picks = generate_picks(self.settings, date(2026, 4, 21), dry_run=True)

        order = [pick.ticker for pick in picks[:3]]
        self.assertEqual(order[0], "CCC")
        self.assertLess(order.index("BBB"), order.index("AAA"))

    def test_bucketed_pick_selection_is_available_for_comparison(self) -> None:
        signals = [
            SignalRow(ticker="CORE1", date=date(2026, 4, 21), momentum=0.95, volume_spike=0.95, liquidity=1.0),
            SignalRow(ticker="CORE2", date=date(2026, 4, 21), momentum=0.93, volume_spike=0.94, liquidity=1.0),
            SignalRow(ticker="BREAK1", date=date(2026, 4, 21), momentum=0.9, volume_spike=0.65, liquidity=1.0),
            SignalRow(ticker="BREAK2", date=date(2026, 4, 21), momentum=0.88, volume_spike=0.62, liquidity=1.0),
            SignalRow(ticker="RECOV", date=date(2026, 4, 21), momentum=0.76, volume_spike=0.55, liquidity=1.0),
            SignalRow(ticker="FILL", date=date(2026, 4, 21), momentum=0.75, volume_spike=0.95, liquidity=1.0),
        ]
        snapshots = [
            MarketSnapshot(date=date(2026, 4, 21), ticker="CORE1", company_name="CORE1", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=3, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Nötr", technical_daily="Nötr", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
            MarketSnapshot(date=date(2026, 4, 21), ticker="CORE2", company_name="CORE2", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=2, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Nötr", technical_daily="Nötr", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
            MarketSnapshot(date=date(2026, 4, 21), ticker="BREAK1", company_name="BREAK1", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=10, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Güçlü Al", technical_daily="Güçlü Al", technical_weekly="Güçlü Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
            MarketSnapshot(date=date(2026, 4, 21), ticker="BREAK2", company_name="BREAK2", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=9, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Güçlü Al", technical_daily="Güçlü Al", technical_weekly="Güçlü Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
            MarketSnapshot(date=date(2026, 4, 21), ticker="RECOV", company_name="RECOV", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=8, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Al", technical_daily="Al", technical_weekly="Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
            MarketSnapshot(date=date(2026, 4, 21), ticker="FILL", company_name="FILL", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=1, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Nötr", technical_daily="Nötr", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
        ]
        prices = [PriceBar(ticker=item.ticker, date=date(2026, 4, 21), open_price=9.5, close_price=10, volume=1_000_000) for item in snapshots]

        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=signals),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=snapshots),
            patch("stock_expert.services.passes_risk_filter", return_value=True),
        ):
            picks = generate_bucketed_picks(self.settings, date(2026, 4, 21))

        self.assertEqual([pick.selection_bucket for pick in picks], ["core_momentum", "core_momentum", "breakout_technical", "breakout_technical", "coverage_recovery"])
        self.assertIn("BREAK1", [pick.ticker for pick in picks])
        self.assertIn("RECOV", [pick.ticker for pick in picks])

    def test_unstarted_pilot_dry_run_uses_bucketed_selection(self) -> None:
        signals = [
            SignalRow(ticker="AAA", date=date(2026, 4, 21), momentum=0.95, volume_spike=0.95, liquidity=1.0),
            SignalRow(ticker="BBB", date=date(2026, 4, 21), momentum=0.9, volume_spike=0.65, liquidity=1.0),
            SignalRow(ticker="CCC", date=date(2026, 4, 21), momentum=0.76, volume_spike=0.55, liquidity=1.0),
        ]
        snapshots = [
            MarketSnapshot(date=date(2026, 4, 21), ticker=item.ticker, company_name=item.ticker, last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=1, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Güçlü Al", technical_daily="Güçlü Al", technical_weekly="Güçlü Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15)
            for item in signals
        ]
        prices = [PriceBar(ticker=item.ticker, date=date(2026, 4, 21), open_price=9.5, close_price=10, volume=1_000_000) for item in snapshots]

        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=signals),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=snapshots),
            patch("stock_expert.services.passes_risk_filter", return_value=True),
        ):
            picks = generate_picks(self.settings, date(2026, 4, 21), dry_run=True)

        self.assertEqual(
            [pick.selection_bucket for pick in picks],
            ["core_momentum", "breakout_technical", "coverage_recovery"],
        )

    def test_active_pilot_persists_bucketed_default_and_both_baskets(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 21),
            weights=Weights(
                date=date(2026, 4, 21),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        ranked = [
            PickRow(
                date=date(2026, 4, 21),
                ticker="SCORE",
                score=1.0,
                momentum=0.7,
                volume=0.95,
                risk="high",
            ),
            PickRow(
                date=date(2026, 4, 21),
                ticker="BUCKET",
                score=0.9,
                momentum=0.9,
                volume=0.9,
                risk="high",
            ),
        ]
        signals = [
            SignalRow(
                ticker=pick.ticker,
                date=pick.date,
                momentum=pick.momentum,
                volume_spike=pick.volume,
            )
            for pick in ranked
        ]
        with (
            patch(
                "stock_expert.services._ranked_candidate_rows",
                return_value=(ranked, signals, 1),
            ),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch(
                "stock_expert.services.get_market_snapshots_for_date",
                return_value=[],
            ),
        ):
            actual = generate_picks(
                self.settings,
                date(2026, 4, 21),
                pick_count=1,
                dry_run=False,
            )

        baskets = get_strategy_pilot_baskets(self.settings, snapshot_id=1)
        with connect(self.settings) as conn:
            persisted = conn.execute(
                "SELECT ticker, selection_bucket FROM picks"
            ).fetchall()

        self.assertEqual([pick.ticker for pick in actual], ["BUCKET"])
        self.assertEqual(
            [(row["ticker"], row["selection_bucket"]) for row in persisted],
            [("BUCKET", "core_momentum")],
        )
        self.assertEqual(
            [
                (
                    row["strategy"],
                    row["ticker"],
                    row["selection_rank"],
                    row["candidate_rank"],
                )
                for row in baskets
            ],
            [
                ("bucketed", "BUCKET", 1, 2),
                ("score_ranked", "SCORE", 1, 1),
            ],
        )

    def test_rolled_back_pilot_persists_score_ranked_default(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 21),
            weights=Weights(
                date=date(2026, 4, 21),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        with connect(self.settings) as conn:
            conn.execute(
                """
                UPDATE strategy_pilot_state
                SET status = 'rolled_back',
                    decision_reason = 'bucketed_trailing_guardrail'
                """
            )
        ranked = [
            PickRow(
                date=date(2026, 4, 21),
                ticker="SCORE",
                score=1.0,
                momentum=0.7,
                volume=0.95,
                risk="high",
            ),
            PickRow(
                date=date(2026, 4, 21),
                ticker="BUCKET",
                score=0.9,
                momentum=0.9,
                volume=0.9,
                risk="high",
            ),
        ]
        signals = [
            SignalRow(
                ticker=pick.ticker,
                date=pick.date,
                momentum=pick.momentum,
                volume_spike=pick.volume,
            )
            for pick in ranked
        ]
        with (
            patch(
                "stock_expert.services._ranked_candidate_rows",
                return_value=(ranked, signals, 1),
            ),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch(
                "stock_expert.services.get_market_snapshots_for_date",
                return_value=[],
            ),
        ):
            actual = generate_picks(
                self.settings,
                date(2026, 4, 21),
                pick_count=1,
                dry_run=False,
            )

        self.assertEqual([pick.ticker for pick in actual], ["SCORE"])
        self.assertEqual(actual[0].selection_bucket, "score_ranked")
        self.assertEqual(
            len(get_strategy_pilot_baskets(self.settings, snapshot_id=1)),
            2,
        )

    def test_pre_start_historical_picks_stay_score_ranked_and_outside_pilot(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 21),
            weights=Weights(
                date=date(2026, 4, 21),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        ranked = [
            PickRow(
                date=date(2026, 4, 20),
                ticker="SCORE",
                score=1.0,
                momentum=0.7,
                volume=0.95,
                risk="high",
            ),
            PickRow(
                date=date(2026, 4, 20),
                ticker="BUCKET",
                score=0.9,
                momentum=0.9,
                volume=0.9,
                risk="high",
            ),
        ]
        signals = [
            SignalRow(
                ticker=pick.ticker,
                date=pick.date,
                momentum=pick.momentum,
                volume_spike=pick.volume,
            )
            for pick in ranked
        ]
        with (
            patch(
                "stock_expert.services._ranked_candidate_rows",
                return_value=(ranked, signals, 1),
            ),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch(
                "stock_expert.services.get_market_snapshots_for_date",
                return_value=[],
            ),
        ):
            actual = generate_picks(
                self.settings,
                date(2026, 4, 20),
                pick_count=1,
                dry_run=False,
            )

        self.assertEqual([pick.ticker for pick in actual], ["SCORE"])
        self.assertEqual(actual[0].selection_bucket, "score_ranked")
        self.assertEqual(
            get_strategy_pilot_baskets(self.settings, snapshot_id=1),
            [],
        )
        pilot_payload = strategy_pilot_payload(
            self.settings,
            signal_date=date(2026, 4, 20),
        )
        self.assertFalse(pilot_payload["signal_date_eligible"])
        self.assertEqual(
            pilot_payload["selected_strategy"],
            "score_ranked",
        )

    def test_active_pilot_dry_run_does_not_write_picks_or_baskets(self) -> None:
        ensure_strategy_pilot(
            self.settings,
            signal_date=date(2026, 4, 21),
            weights=Weights(
                date=date(2026, 4, 21),
                momentum_weight=0.4,
                volume_weight=0.6,
            ),
        )
        ranked = [
            PickRow(
                date=date(2026, 4, 21),
                ticker="BUCKET",
                score=0.9,
                momentum=0.9,
                volume=0.9,
                risk="high",
            )
        ]
        signals = [
            SignalRow(
                ticker="BUCKET",
                date=date(2026, 4, 21),
                momentum=0.9,
                volume_spike=0.9,
            )
        ]
        with (
            patch(
                "stock_expert.services._ranked_candidate_rows",
                return_value=(ranked, signals, 1),
            ),
            patch("stock_expert.services.get_prices_for_date", return_value=[]),
            patch(
                "stock_expert.services.get_market_snapshots_for_date",
                return_value=[],
            ),
        ):
            actual = generate_picks(
                self.settings,
                date(2026, 4, 21),
                pick_count=1,
                dry_run=True,
            )

        with connect(self.settings) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0], 0)
        self.assertEqual(
            get_strategy_pilot_baskets(self.settings, snapshot_id=1),
            [],
        )
        self.assertEqual([pick.ticker for pick in actual], ["BUCKET"])

    def test_rolling_top_three_evidence_reduces_default_pick_count(self) -> None:
        signals = [
            SignalRow(ticker=f"AAA{i}", date=date(2026, 4, 21), momentum=0.95 - (i * 0.01), volume_spike=0.95, liquidity=1.0)
            for i in range(5)
        ]
        prices = [
            PriceBar(ticker=item.ticker, date=date(2026, 4, 21), open_price=9.5, close_price=10, volume=1_000_000)
            for item in signals
        ]
        candidate_outcomes = []
        # #43: adaptive top 3 needs at least 10 complete review-owned sessions.
        for session in range(10):
            review_date = date(2026, 3, 1 + session)
            for rank in range(1, 6):
                candidate_outcomes.append(
                    {
                        "review_run_id": session + 1,
                        "review_date": review_date.isoformat(),
                        "candidate_rank": rank,
                        "return_pct": 0.05 if rank <= 3 else -0.15,
                        "setup_penalty": 0.0,
                        "technical": 0.0,
                        "selected_score_ranked": 1 if rank <= 5 else 0,
                        "selected_bucketed": 0,
                    }
                )

        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=signals),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=[]),
            patch("stock_expert.services.passes_risk_filter", return_value=True),
            patch("stock_expert.services.get_candidate_outcomes", return_value=candidate_outcomes),
        ):
            picks = generate_picks(self.settings, date(2026, 4, 21), dry_run=True)

        self.assertEqual(len(picks), 3)
        self.assertEqual(len(picks), 3)
        self.assertEqual(
            [pick.selection_bucket for pick in picks],
            ["core_momentum", "core_momentum", "score_fill"],
        )

    def test_weak_market_breadth_reduces_default_pick_count(self) -> None:
        signals = [
            SignalRow(ticker=f"AAA{i}", date=date(2026, 4, 21), momentum=0.9, volume_spike=0.9, liquidity=1.0)
            for i in range(6)
        ]
        prices = [
            PriceBar(ticker=item.ticker, date=date(2026, 4, 21), open_price=10.0, close_price=9.0 if i < 5 else 11.0, volume=1_000_000)
            for i, item in enumerate(signals)
        ]
        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=signals),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=[]),
            patch("stock_expert.services.passes_risk_filter", return_value=True),
        ):
            picks = generate_picks(self.settings, date(2026, 4, 21), dry_run=True)

        self.assertEqual(len(picks), 2)

    def test_weak_snapshot_context_can_demote_close_candidate(self) -> None:
        signals = [
            SignalRow(ticker="AAA", date=date(2026, 4, 21), momentum=0.80, volume_spike=0.80),
            SignalRow(ticker="BBB", date=date(2026, 4, 21), momentum=0.79, volume_spike=0.79),
        ]
        snapshots = [
            MarketSnapshot(date=date(2026, 4, 21), ticker="AAA", company_name="AAA", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=2, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Sat", technical_daily="Güçlü Sat", technical_weekly="Sat", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=0, pe_ratio=-5),
            MarketSnapshot(date=date(2026, 4, 21), ticker="BBB", company_name="BBB", last_price=10, high_price=10.5, low_price=9.8, daily_change_pct=2, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Nötr", technical_daily="Nötr", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
        ]
        prices = [PriceBar(ticker=item.ticker, date=date(2026, 4, 21), open_price=9.5, close_price=10, volume=1_000_000) for item in snapshots]

        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=signals),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 4, 21), momentum_weight=0.6, volume_weight=0.4)),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=snapshots),
            patch("stock_expert.services.passes_risk_filter", return_value=True),
        ):
            picks = generate_picks(self.settings, date(2026, 4, 21), dry_run=True)

        self.assertEqual([pick.ticker for pick in picks[:2]], ["BBB", "AAA"])
        self.assertGreater(picks[1].setup_penalty, 0.08)

    def test_shock_mode_demotes_bearish_intraday_candidate(self) -> None:
        signals = [
            SignalRow(ticker="WEAK", date=date(2026, 5, 21), momentum=0.95, volume_spike=0.95, liquidity=1.0),
            SignalRow(ticker="CALM", date=date(2026, 5, 21), momentum=0.9, volume_spike=0.9, liquidity=1.0),
        ]
        snapshots = [
            MarketSnapshot(date=date(2026, 5, 21), ticker="WEAK", company_name="WEAK", last_price=10, high_price=11, low_price=9, daily_change_pct=-5.5, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Sat", technical_daily="Al", technical_weekly="Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
            MarketSnapshot(date=date(2026, 5, 21), ticker="CALM", company_name="CALM", last_price=10, high_price=11, low_price=9, daily_change_pct=1, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Nötr", technical_daily="Al", technical_weekly="Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=15),
        ]
        prices = [PriceBar(ticker=item.ticker, date=date(2026, 5, 21), open_price=9.5, close_price=10, volume=1_000_000) for item in snapshots]

        with (
            patch("stock_expert.services.ensure_base_state"),
            patch("stock_expert.services.build_signals", return_value=signals),
            patch("stock_expert.services.get_latest_snapshot_id", return_value=1),
            patch("stock_expert.services.get_latest_weights", return_value=Weights(date=date(2026, 5, 21), momentum_weight=0.6, volume_weight=0.4)),
            patch("stock_expert.services.get_prices_for_date", return_value=prices),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=snapshots),
            patch("stock_expert.services.passes_risk_filter", return_value=True),
        ):
            picks = generate_picks(self.settings, date(2026, 5, 21), dry_run=True)

        self.assertEqual([pick.ticker for pick in picks[:2]], ["CALM", "WEAK"])

    def test_daily_summary_signal_ready_section_is_short(self) -> None:
        bars = [
            PriceBar(ticker="AAA", date=date(2026, 4, 21), open_price=9.0, close_price=10.0, volume=1_000_000),
            PriceBar(ticker="BBB", date=date(2026, 4, 21), open_price=8.0, close_price=9.0, volume=1_000_000),
        ]
        snapshots = [
            MarketSnapshot(date=date(2026, 4, 21), ticker="AAA", company_name="AAA", last_price=10, high_price=10.5, low_price=9.5, daily_change_pct=5, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Güçlü Al", technical_daily="Güçlü Al", technical_weekly="Al", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=12),
            MarketSnapshot(date=date(2026, 4, 21), ticker="BBB", company_name="BBB", last_price=9, high_price=9.2, low_price=8.8, daily_change_pct=4, volume=1_000_000, weekly_perf_pct=1, monthly_perf_pct=1, ytd_perf_pct=1, yearly_perf_pct=1, technical_hourly="Al", technical_daily="Al", technical_weekly="Nötr", technical_monthly="Nötr", avg_volume_3m=1_000_000, market_cap=1_000_000_000, beta=1.0, revenue=1_000_000_000, pe_ratio=12),
        ]
        picks = [
            PickRow(date=date(2026, 4, 21), ticker="AAA", score=1.0, momentum=0.8, volume=0.8, risk="high", technical=0.06, quality=0.01, fundamental=0.01),
            PickRow(date=date(2026, 4, 21), ticker="BBB", score=0.9, momentum=0.7, volume=0.7, risk="medium", technical=0.03, quality=0.01, fundamental=0.0),
        ]
        with (
            patch("stock_expert.services.get_prices_for_date", return_value=bars),
            patch("stock_expert.services.get_market_snapshots_for_date", return_value=snapshots),
            patch("stock_expert.services.generate_picks", return_value=picks),
        ):
            output = daily_summary(self.settings, date(2026, 4, 21))

        self.assertIn("Signal-Ready Leaders:", output)
        self.assertLessEqual(output.count("Adj"), 3)


class SignalWindowPublicationTests(unittest.TestCase):
    SIGNAL_DATE = date(2026, 11, 18)
    # Live DB has no 2026-11-16 snapshot; the control holds the same bars by
    # position over six consecutive sessions.
    GAP_DAYS = [date(2026, 11, day) for day in (10, 11, 12, 13, 17, 18)]
    CONTIGUOUS_DAYS = [date(2026, 11, day) for day in (11, 12, 13, 16, 17, 18)]

    def _settings(self, name: str) -> Settings:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"signal_window_{name}_{uuid.uuid4().hex}"
        settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(settings)
        return settings

    def _seed(self, settings: Settings, days: list[date], with_prices: bool = True) -> None:
        for position, day in enumerate(days):
            price_rows = []
            if with_prices:
                for index in range(8):
                    close = 10.0 + position * (0.15 + 0.05 * index) + (0.4 if index % 3 == 0 and position == 5 else 0.0)
                    price_rows.append(
                        (
                            f"T{index}",
                            day,
                            close - 0.05 * (index % 4),
                            close,
                            1_000_000.0 * (1 + (position * index) % 5),
                        )
                    )
            persist_daily_snapshot(settings, day, "daily_csv", "data", [], price_rows)

    def _persisted(self, settings: Settings) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
        snapshot_id = get_latest_snapshot_id(settings, self.SIGNAL_DATE)
        with connect(settings) as conn:
            picks = [
                tuple(row)
                for row in conn.execute(
                    "SELECT ticker, score, momentum, volume, risk, selection_bucket FROM picks WHERE snapshot_id = ? ORDER BY ticker",
                    (snapshot_id,),
                )
            ]
        baskets = [
            (row["strategy"], row["ticker"], row["selection_rank"], row["candidate_rank"], row["score"])
            for row in get_strategy_pilot_baskets(settings, snapshot_id=snapshot_id)
        ]
        return picks, baskets

    def _coverage_row_count(self, settings: Settings) -> int:
        with connect(settings) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM signal_window_coverage").fetchone()[0])

    def test_persisted_picks_record_the_gap_without_changing_scores(self) -> None:
        gap = self._settings("gap")
        control = self._settings("control")
        self._seed(gap, self.GAP_DAYS)
        self._seed(control, self.CONTIGUOUS_DAYS)

        gap_picks = generate_picks(gap, self.SIGNAL_DATE)
        control_picks = generate_picks(control, self.SIGNAL_DATE)

        self.assertTrue(gap_picks)
        self.assertEqual(gap_picks, control_picks)
        self.assertEqual(rank_candidates(gap, self.SIGNAL_DATE), rank_candidates(control, self.SIGNAL_DATE))
        self.assertEqual(self._persisted(gap), self._persisted(control))
        self.assertTrue(self._persisted(gap)[1])

        gap_window = get_signal_window_coverage(gap, get_latest_snapshot_id(gap, self.SIGNAL_DATE))
        control_window = get_signal_window_coverage(control, get_latest_snapshot_id(control, self.SIGNAL_DATE))
        assert gap_window is not None and control_window is not None
        self.assertEqual(gap_window["status"], "gap")
        self.assertEqual(gap_window["window_start"], "2026-11-10")
        self.assertEqual(gap_window["missing_sessions"], ["2026-11-16"])
        self.assertEqual(gap_window["affected_components"], ["momentum", "volume", "fade_then_rechase"])
        self.assertEqual(control_window["status"], "contiguous")
        self.assertEqual(control_window["missing_sessions"], [])

    def test_disabling_the_record_leaves_the_basket_unchanged(self) -> None:
        recorded = self._settings("recorded")
        unrecorded = self._settings("unrecorded")
        self._seed(recorded, self.GAP_DAYS)
        self._seed(unrecorded, self.GAP_DAYS)

        recorded_picks = generate_picks(recorded, self.SIGNAL_DATE)
        with patch("stock_expert.services.signal_window_coverage", return_value=None):
            unrecorded_picks = generate_picks(unrecorded, self.SIGNAL_DATE)

        self.assertEqual(recorded_picks, unrecorded_picks)
        self.assertEqual(self._persisted(recorded), self._persisted(unrecorded))
        self.assertEqual(self._coverage_row_count(recorded), 1)
        self.assertEqual(self._coverage_row_count(unrecorded), 0)

    def test_pre_pilot_publication_records_the_gap(self) -> None:
        settings = self._settings("pre_pilot")
        self._seed(settings, self.GAP_DAYS)
        ensure_strategy_pilot(
            settings,
            signal_date=date(2026, 11, 19),
            weights=Weights(date=date(2026, 11, 19), momentum_weight=0.6, volume_weight=0.4),
        )

        picks = generate_picks(settings, self.SIGNAL_DATE)

        snapshot_id = get_latest_snapshot_id(settings, self.SIGNAL_DATE)
        stored = get_signal_window_coverage(settings, snapshot_id)
        assert stored is not None
        self.assertTrue(picks)
        self.assertEqual(self._persisted(settings)[1], [])
        self.assertEqual(stored["status"], "gap")
        self.assertEqual(stored["missing_sessions"], ["2026-11-16"])

    def test_empty_basket_publication_records_the_gap(self) -> None:
        settings = self._settings("empty")
        self._seed(settings, self.GAP_DAYS, with_prices=False)

        self.assertEqual(generate_picks(settings, self.SIGNAL_DATE), [])

        stored = get_signal_window_coverage(settings, get_latest_snapshot_id(settings, self.SIGNAL_DATE))
        assert stored is not None
        self.assertEqual(stored["status"], "gap")
        self.assertEqual(stored["missing_sessions"], ["2026-11-16"])

    def test_dry_run_records_nothing(self) -> None:
        settings = self._settings("dry_run")
        self._seed(settings, self.GAP_DAYS)

        picks = generate_picks(settings, self.SIGNAL_DATE, dry_run=True)

        self.assertTrue(picks)
        self.assertEqual(self._coverage_row_count(settings), 0)
        with connect(settings) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0], 0)

    def test_picks_output_reports_the_live_signal_window(self) -> None:
        settings = self._settings("output")
        self._seed(settings, self.GAP_DAYS)

        payload = json.loads(picks_output(settings, self.SIGNAL_DATE, dry_run=True))
        missing = json.loads(picks_output(settings, date(2026, 11, 16), dry_run=True))

        self.assertEqual(
            payload["signal_window"],
            {
                "status": "gap",
                "window_bars": 6,
                "window_start": "2026-11-10",
                "window_end": "2026-11-18",
                "missing_sessions": ["2026-11-16"],
                "non_session_dates": [],
                "affected_components": ["momentum", "volume", "fade_then_rechase"],
            },
        )
        self.assertEqual(missing["signal_window"], {"status": "not_available"})
        self.assertEqual(self._coverage_row_count(settings), 0)
        for key in ("dry_run", "signal_date", "target_trade_date", "market_context", "strategy_pilot", "exposure", "picks"):
            self.assertIn(key, payload)


if __name__ == "__main__":
    unittest.main()
