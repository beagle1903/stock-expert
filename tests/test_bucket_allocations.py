"""Reporting-only bucket slot allocations (GitHub issue #91).

Real temporary SQLite databases under .test_tmp, seeded with daily_csv
snapshots. No network.
"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from stock_expert import services
from stock_expert.config import Settings
from stock_expert.database import connect, get_latest_snapshot_id, init_db, persist_daily_snapshot
from stock_expert.models import PickRow
from stock_expert.services import (
    OPERATIONAL_BUCKET_SLOTS,
    BucketSlots,
    bucketed_strategy_comparison_output,
    cap_comparison,
    generate_picks,
    review_output,
    variant_comparison,
)
from tests.test_comparison_variants import NEXT_DATE, SEED_DAYS, SIGNAL_DATE, TICKERS, TRADE_DATE, market_row

CURRENT, ONE_TWO_TWO, ZERO_THREE_TWO = "bucket_slots_current", "bucket_slots_1_2_2", "bucket_slots_0_3_2"


def candidate(ticker: str, **fields: object) -> PickRow:
    values = {"momentum": 0.0, "volume": 0.0, "technical": 0.0, "liquidity": 1.0, "setup_penalty": 0.0, **fields}
    return PickRow(date=SIGNAL_DATE, ticker=ticker, score=1.0, risk="high", **values)


def core(ticker: str) -> PickRow:
    return candidate(ticker, momentum=0.9, volume=0.9)


def breakout(ticker: str, **fields: object) -> PickRow:
    return candidate(ticker, **{"momentum": 0.9, "technical": 0.06, **fields})


def recovery(ticker: str) -> PickRow:
    return candidate(ticker, momentum=0.7, volume=0.5, technical=0.03)


RANKED = [
    candidate("FILL1"),
    core("CORE1"),
    core("CORE2"),
    core("CORE3"),
    *(breakout(f"BRK{index}") for index in range(1, 5)),
    *(recovery(f"REC{index}") for index in range(1, 4)),
    candidate("FILL2"),
    candidate("FILL3"),
]
# Breakout and recovery order by signal-day change, so the highest number goes first.
SNAPSHOTS = {
    pick.ticker: SimpleNamespace(daily_change_pct=float(pick.ticker[-1]) + (5 if pick.ticker.startswith("BRK") else 0))
    for pick in RANKED
}


def select(slots: BucketSlots | None, size: int = 5, ranked: list[PickRow] = RANKED) -> list[tuple[str, str]]:
    extra = () if slots is None else (slots,)
    return [(p.ticker, p.selection_bucket) for p in services._select_bucketed_picks(ranked, SNAPSHOTS, size, *extra)]


class BucketSlotSelectionTests(unittest.TestCase):
    def test_operational_selection_is_still_two_two_one(self) -> None:
        self.assertEqual(OPERATIONAL_BUCKET_SLOTS, BucketSlots(2, 2, 1))
        expected = [
            ("CORE1", "core_momentum"),
            ("CORE2", "core_momentum"),
            ("BRK4", "breakout_technical"),
            ("BRK3", "breakout_technical"),
            ("REC3", "coverage_recovery"),
        ]
        self.assertEqual(select(None), expected)
        self.assertEqual(
            [(p.ticker, p.selection_bucket) for p in services._strategy_baskets(RANKED, SNAPSHOTS, 5)["bucketed"]],
            expected,
        )

    def test_each_allocation_fills_its_own_slot_counts(self) -> None:
        self.assertEqual(
            select(BucketSlots(1, 2, 2)),
            [
                ("CORE1", "core_momentum"),
                ("BRK4", "breakout_technical"),
                ("BRK3", "breakout_technical"),
                ("REC3", "coverage_recovery"),
                ("REC2", "coverage_recovery"),
            ],
        )
        self.assertEqual(
            select(BucketSlots(0, 3, 2)),
            [
                ("BRK4", "breakout_technical"),
                ("BRK3", "breakout_technical"),
                ("BRK2", "breakout_technical"),
                ("REC3", "coverage_recovery"),
                ("REC2", "coverage_recovery"),
            ],
        )

    def test_registered_variants_use_the_issue_allocations(self) -> None:
        variants = {variant.name: variant for variant in services.COMPARISON_VARIANTS}
        inputs = SimpleNamespace(snapshots=SNAPSHOTS)
        for name, slots, base in (
            (CURRENT, None, None),
            (ONE_TWO_TWO, BucketSlots(1, 2, 2), CURRENT),
            (ZERO_THREE_TWO, BucketSlots(0, 3, 2), CURRENT),
        ):
            with self.subTest(name=name):
                picks = variants[name].build_basket(None, inputs, RANKED, 5)
                self.assertEqual([(p.ticker, p.selection_bucket) for p in picks], select(slots))
                self.assertEqual(variants[name].paired_with, base)

    def test_short_buckets_fall_back_to_score_order(self) -> None:
        # Two of the breakout names fail the bucket conditions, and nothing qualifies for recovery.
        ranked = [
            candidate("FILL1"),
            core("CORE1"),
            breakout("BRK1"),
            breakout("BRK2", liquidity=0.9),
            breakout("BRK3", momentum=0.6),
            candidate("FILL2"),
        ]
        self.assertEqual(
            select(BucketSlots(0, 3, 2), ranked=ranked),
            [
                ("BRK1", "breakout_technical"),
                ("FILL1", "score_fill"),
                # No core slot, but a core name can still come back through score fill.
                ("CORE1", "score_fill"),
                ("BRK2", "score_fill"),
                ("BRK3", "score_fill"),
            ],
        )
        self.assertEqual(
            [bucket for _, bucket in select(BucketSlots(1, 2, 2), ranked=ranked)],
            ["core_momentum", "breakout_technical", "score_fill", "score_fill", "score_fill"],
        )

    def test_a_capped_basket_stops_the_same_fill_order_early(self) -> None:
        for slots in (OPERATIONAL_BUCKET_SLOTS, BucketSlots(1, 2, 2), BucketSlots(0, 3, 2)):
            for size in (2, 3):
                with self.subTest(slots=slots, size=size):
                    self.assertEqual(select(slots, size), select(slots)[:size])
        self.assertEqual([bucket for _, bucket in select(None, 2)], ["core_momentum"] * 2)
        self.assertEqual([ticker for ticker, _ in select(BucketSlots(1, 2, 2), 2)], ["CORE1", "BRK4"])
        self.assertEqual([ticker for ticker, _ in select(BucketSlots(0, 3, 2), 2)], ["BRK4", "BRK3"])


class AllocationComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = self._settings()

    def _settings(self) -> Settings:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"slots_{uuid.uuid4().hex}"
        settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(settings)
        return settings

    def _seed_day(self, settings: Settings, day: date, position: int, advancers: int = 10) -> None:
        rows = []
        for index, ticker in enumerate(TICKERS):
            close = 10.0 + position * (0.20 + 0.002 * index)
            # A signal-day volume spike qualifies four tickers for core_momentum.
            volume = 3_000_000.0 if day == SIGNAL_DATE and index in (3, 4, 5, 6) else 1_000_000.0
            rows.append((ticker, day, close - 0.05 if index < advancers else close + 0.05, close, volume))
        # Strong daily and weekly labels qualify T5-T8 for breakout_technical.
        market = [market_row(t, day, **({"technical_weekly": "Güçlü Al"} if t in TICKERS[5:9] else {})) for t in TICKERS]
        persist_daily_snapshot(settings, day, "daily_csv", "data", market, rows)

    def _seed_review_day(self, settings: Settings, day: date = TRADE_DATE) -> None:
        rows = [(t, day, 10.0, round(10.0 + 0.1 * index, 2), 1_000_000.0) for index, t in enumerate(TICKERS)]
        persist_daily_snapshot(settings, day, "daily_csv", "data", [market_row(t, day) for t in TICKERS], rows)

    def _reviewed(self, settings: Settings, advancers: int = 10) -> list[PickRow]:
        for position, day in enumerate(SEED_DAYS):
            self._seed_day(settings, day, position, advancers if day == SIGNAL_DATE else 10)
        picks = generate_picks(settings, SIGNAL_DATE)
        self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)
        return picks

    def _variants(self, settings: Settings, review_date: date = TRADE_DATE) -> dict[str, dict[str, object]]:
        return {row["name"]: row for row in variant_comparison(settings, review_date, 5)["variants"]}

    def _dump(self, settings: Settings) -> dict[str, list[tuple]]:
        with connect(settings) as conn:
            names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return {name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name}")] for name in names}

    def test_full_and_capped_baskets_are_compared_at_the_same_size(self) -> None:
        for advancers, size in ((10, 5), (2, 3), (1, 2)):
            with self.subTest(size=size):
                settings = self._settings()
                published = self._reviewed(settings, advancers)
                self.assertEqual(len(published), size)
                variants = self._variants(settings)
                self.assertEqual(
                    [(row["ticker"], row["selection_bucket"]) for row in variants[CURRENT]["basket"]],
                    [(pick.ticker, pick.selection_bucket) for pick in published],
                )
                self.assertNotIn("paired", variants[CURRENT])
                for name, core_limit in ((ONE_TWO_TWO, 1), (ZERO_THREE_TWO, 0)):
                    basket = variants[name]["basket"]
                    buckets = Counter(row["selection_bucket"] for row in basket)
                    self.assertEqual((len(basket), buckets["core_momentum"]), (size, core_limit))
                    paired = variants[name]["paired"]
                    self.assertEqual(paired["base"], CURRENT)
                    used, unused = ("full_size", "capped") if size == 5 else ("capped", "full_size")
                    self.assertEqual((paired[used]["sessions"], paired[unused]["sessions"]), (1, 0))
                    self.assertEqual(paired["all_sizes"], paired[used])
                    self.assertEqual((paired[used]["base"]["picks"], paired[used]["alternative"]["picks"]), (size, size))
                    # T<n> returned n%.
                    expected = sum(TICKERS.index(row["ticker"]) for row in basket) / size / 100
                    self.assertAlmostEqual(paired[used]["alternative"]["avg_session_return"], expected, places=4)
                    changed = {r["ticker"] for r in basket} != {p.ticker for p in published}
                    self.assertEqual(paired["sessions_with_different_picks"], int(changed))

    def test_a_missing_outcome_is_reported_and_leaves_the_pair_out(self) -> None:
        published = {pick.ticker for pick in self._reviewed(self.settings, 2)}
        before = self._variants(self.settings)[ZERO_THREE_TWO]
        only_variant = next(row for row in before["basket"] if row["ticker"] not in published)
        with connect(self.settings) as conn:
            conn.execute("DELETE FROM candidate_outcomes WHERE ticker = ?", (only_variant["ticker"],))
        after = self._variants(self.settings)[ZERO_THREE_TWO]
        history = after["history"]
        self.assertEqual((history["picks"], history["evaluated_picks"], history["missing_outcomes"]), (3, 2, 1))
        self.assertEqual(history["wins"], before["history"]["wins"] - int(only_variant["won"]))
        self.assertEqual([row["ticker"] for row in after["missing_outcome_picks"]], [only_variant["ticker"]])
        self.assertEqual(after["paired"]["all_sizes"]["sessions"], 0)
        self.assertEqual(
            after["paired"]["left_out_sessions"],
            [{"signal_date": "2026-11-18", "missing_outcomes": [only_variant["ticker"]]}],
        )

    def test_later_data_never_changes_an_earlier_comparison(self) -> None:
        self._reviewed(self.settings, 2)
        before = self._variants(self.settings)
        self._seed_day(self.settings, SIGNAL_DATE, 1)
        self._seed_day(self.settings, SEED_DAYS[2], 30)
        generate_picks(self.settings, TRADE_DATE)
        self._seed_review_day(self.settings, NEXT_DATE)
        review_output(self.settings, NEXT_DATE)
        self.assertEqual(self._variants(self.settings), before)
        self.assertEqual(self._variants(self.settings, NEXT_DATE)[ONE_TWO_TWO]["history"]["sessions"], 2)

    def test_printed_in_both_outputs_without_writes(self) -> None:
        self._reviewed(self.settings, 2)
        before = self._dump(self.settings)
        comparison = json.loads(bucketed_strategy_comparison_output(self.settings, TRADE_DATE))["variant_comparison"]
        dry_run = json.loads(review_output(self.settings, TRADE_DATE, dry_run=True))["variant_comparison"]
        self.assertEqual(self._dump(self.settings), before)
        self.assertEqual(comparison, dry_run)
        names = [row["name"] for row in comparison["variants"]]
        self.assertEqual(names[1:], [CURRENT, ONE_TWO_TWO, ZERO_THREE_TWO])
        self.assertIn("overnight gap", comparison["note"])
        self.assertIn("in-sample", comparison["note"])

    def test_one_report_replays_each_snapshot_once_with_the_same_result(self) -> None:
        self._reviewed(self.settings, 2)
        separate = (variant_comparison(self.settings, TRADE_DATE, 5), cap_comparison(self.settings, TRADE_DATE))
        for report in (
            lambda: bucketed_strategy_comparison_output(self.settings, TRADE_DATE),
            lambda: review_output(self.settings, TRADE_DATE, dry_run=True),
        ):
            with patch("stock_expert.services._replay_inputs", wraps=services._replay_inputs) as replay:
                payload = json.loads(report())
            self.assertEqual(replay.call_count, 1)
            self.assertEqual((payload["variant_comparison"], payload["cap_comparison"]), separate)

    def test_shared_replays_keep_two_snapshots_of_one_date_apart(self) -> None:
        self._reviewed(self.settings)
        first = get_latest_snapshot_id(self.settings, SIGNAL_DATE)
        self._seed_day(self.settings, SIGNAL_DATE, 1)
        second = get_latest_snapshot_id(self.settings, SIGNAL_DATE)
        self.assertNotEqual(first, second)
        replays = services.SnapshotReplays(self.settings)
        for snapshot_id in (first, second):
            inputs = services._replay_inputs(self.settings, SIGNAL_DATE, snapshot_id)
            self.assertEqual(replays.inputs(SIGNAL_DATE, snapshot_id), inputs)
            self.assertEqual(replays.ranked(SIGNAL_DATE, snapshot_id), services._rank_inputs(self.settings, inputs))
        self.assertNotEqual(replays.ranked(SIGNAL_DATE, first), replays.ranked(SIGNAL_DATE, second))


if __name__ == "__main__":
    unittest.main()
