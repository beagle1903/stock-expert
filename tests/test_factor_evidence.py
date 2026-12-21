from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from stock_expert.config import Settings
from stock_expert.factor_evidence import (
    FACTOR_FIELDS,
    TOP_THREE_MIN_COMPLETE_SESSIONS,
    factor_evidence,
    mean_t_stat,
    rank_band,
    spearman_ic,
    top_three_evidence_gate,
)
from stock_expert.models import PriceBar
from stock_expert.services import adaptive_pick_exposure


def candidate(owner: object, rank: int, return_pct: float, **fields: float) -> dict[str, object]:
    row: dict[str, object] = {
        "review_run_id": owner,
        "review_date": f"2026-03-{owner if isinstance(owner, int) else 28:02d}",
        "ticker": f"T{rank:02d}",
        "candidate_rank": rank,
        "return_pct": return_pct,
        "setup_penalty": 0.0,
        "technical": 0.0,
        "selected_score_ranked": 1 if rank <= 5 else 0,
        "selected_bucketed": 0,
    }
    for field in FACTOR_FIELDS:
        row.setdefault(field, 0.0)
    row.update(fields)
    return row


def ordered_session(owner: object, size: int, *, reverse: bool = False) -> list[dict[str, object]]:
    """Score falls with rank; return falls with rank (or rises when reverse)."""
    rows = []
    for rank in range(1, size + 1):
        value = (size - rank) / 100
        rows.append(candidate(owner, rank, -value if reverse else value, score=1.0 - rank / 100))
    return rows


class RankStatisticTests(unittest.TestCase):
    def test_spearman_perfect_and_inverse(self) -> None:
        self.assertAlmostEqual(spearman_ic([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
        self.assertAlmostEqual(spearman_ic([1, 2, 3, 4], [40, 30, 20, 10]), -1.0)

    def test_spearman_uses_average_ranks_for_ties(self) -> None:
        # x ranks [1.5, 1.5, 3, 4]; cov 4.5, var_x 4.5, var_y 5 -> 4.5 / sqrt(22.5)
        self.assertAlmostEqual(spearman_ic([1, 1, 2, 3], [1, 2, 3, 4]), 4.5 / 22.5**0.5)

    def test_spearman_is_undefined_for_constant_input(self) -> None:
        self.assertIsNone(spearman_ic([0, 0, 0], [1, 2, 3]))
        self.assertIsNone(spearman_ic([1], [1]))

    def test_mean_t_stat(self) -> None:
        mean, t_stat = mean_t_stat([0.1, 0.3])
        self.assertAlmostEqual(mean, 0.2)
        self.assertAlmostEqual(t_stat, 2.0)
        self.assertEqual(mean_t_stat([0.5, 0.5]), (0.5, None))
        self.assertEqual(mean_t_stat([]), (None, None))

    def test_rank_band_boundaries(self) -> None:
        expected = {1: "1-3", 3: "1-3", 4: "4-5", 5: "4-5", 6: "6-10", 10: "6-10", 11: "11-20", 20: "11-20", 21: "21-50", 50: "21-50"}
        for rank, band in expected.items():
            self.assertEqual(rank_band(rank), band, rank)
        self.assertIsNone(rank_band(51))
        self.assertIsNone(rank_band(0))


class FactorEvidenceTests(unittest.TestCase):
    def build_rows(self) -> list[dict[str, object]]:
        rows = ordered_session(1, 10) + ordered_session(2, 10) + ordered_session(3, 10, reverse=True)
        rows += ordered_session(4, 9)  # below the 10-candidate minimum
        rows += [candidate(None, rank, 0.5, score=5.0) for rank in range(1, 11)]  # not review-owned
        return rows

    def field(self, payload: dict[str, object], name: str) -> dict[str, object]:
        return next(row for row in payload["fields"] if row["field"] == name)

    def test_session_filter_and_owner_exclusion(self) -> None:
        payload = factor_evidence(self.build_rows())
        self.assertEqual(payload["status"], "available")
        self.assertEqual(payload["sessionCount"], 3)
        self.assertEqual(payload["skippedSessionCount"], 1)
        self.assertEqual(payload["candidateCount"], 30)
        self.assertEqual(payload["minimumCandidatesPerSession"], 10)
        self.assertEqual([row["field"] for row in payload["fields"]], list(FACTOR_FIELDS))

    def test_score_ic_t_stat_and_positive_share(self) -> None:
        score = self.field(factor_evidence(self.build_rows()), "score")
        # Session ICs are +1, +1, -1: mean 1/3, sd sqrt(4/3), t = 0.5.
        self.assertEqual(score["icSessionCount"], 3)
        self.assertAlmostEqual(score["meanRankIc"], 0.3333)
        self.assertAlmostEqual(score["tStat"], 0.5)
        self.assertAlmostEqual(score["positiveIcShare"], 0.6667)

    def test_constant_field_has_no_ic(self) -> None:
        momentum = self.field(factor_evidence(self.build_rows()), "momentum")
        self.assertEqual(momentum["icSessionCount"], 0)
        self.assertIsNone(momentum["meanRankIc"])
        self.assertIsNone(momentum["tStat"])
        self.assertIsNone(momentum["positiveIcShare"])

    def test_bands_rank_each_session_by_the_field(self) -> None:
        score = self.field(factor_evidence(self.build_rows()), "score")
        bands = {row["band"]: row for row in score["rankBands"]}
        self.assertEqual([row["band"] for row in score["rankBands"]], ["1-3", "4-5", "6-10", "11-20", "21-50"])
        self.assertEqual(bands["1-3"]["count"], 9)
        self.assertEqual(bands["4-5"]["count"], 6)
        self.assertEqual(bands["6-10"]["count"], 15)
        self.assertEqual(bands["11-20"]["count"], 0)
        self.assertIsNone(bands["11-20"]["avgReturn"])
        # Two sessions give +0.09/+0.08/+0.07, the reversed one the negatives: mean 0.08 / 3.
        self.assertAlmostEqual(bands["1-3"]["avgReturn"], round(0.08 / 3, 4))

    def test_top_hit_rate_uses_win_threshold(self) -> None:
        rows = []
        for owner in (1, 2):
            for rank in range(1, 11):
                rows.append(candidate(owner, rank, 0.05 if rank in (1, 6) else 0.0, technical=float(11 - rank)))
        payload = factor_evidence(rows)
        technical = self.field(payload, "technical")
        self.assertEqual(technical["topHitCount"], 10)
        self.assertAlmostEqual(technical["topHitRate"], 0.2)
        self.assertAlmostEqual(payload["baseWinRate"], 0.2)

    def test_empty_and_null_owned_only_is_unavailable(self) -> None:
        for rows in ([], [candidate(None, rank, 0.1) for rank in range(1, 20)]):
            payload = factor_evidence(rows)
            self.assertEqual(payload["status"], "unavailable")
            self.assertEqual(payload["sessionCount"], 0)
            self.assertIsNone(payload["baseWinRate"])


def gate_rows(sessions: int, *, ahead: int | None = None, top3: float = 0.05, rest: float = -0.15) -> list[dict[str, object]]:
    """Complete sessions; the first `ahead` have top 3 ahead, the rest are flipped."""
    ahead = sessions if ahead is None else ahead
    rows = []
    for owner in range(1, sessions + 1):
        lead = owner <= ahead
        for rank in range(1, 6):
            high = rank <= 3
            rows.append(candidate(owner, rank, (top3 if high else rest) if lead else (rest if high else top3)))
    return rows


class TopThreeEvidenceGateTests(unittest.TestCase):
    def test_session_minimum_boundary(self) -> None:
        self.assertEqual(top_three_evidence_gate(gate_rows(TOP_THREE_MIN_COMPLETE_SESSIONS - 1))["reason"], "insufficient_sessions")
        gate = top_three_evidence_gate(gate_rows(TOP_THREE_MIN_COMPLETE_SESSIONS))
        self.assertTrue(gate["passed"])
        self.assertEqual(gate["complete_session_count"], 10)

    def test_incomplete_and_null_owned_sessions_do_not_count(self) -> None:
        rows = gate_rows(9)
        rows += [candidate(99, rank, 0.05) for rank in (1, 2, 3, 4)]  # rank 5 missing
        rows += [candidate(None, rank, 0.05 if rank <= 3 else -0.15) for rank in range(1, 6)]
        gate = top_three_evidence_gate(rows)
        self.assertEqual(gate["complete_session_count"], 9)
        self.assertFalse(gate["passed"])

    def test_stability_boundary(self) -> None:
        # Big leads keep the mean edge positive, so only the ahead share decides.
        self.assertTrue(top_three_evidence_gate(gate_rows(10, ahead=6, top3=0.5, rest=-0.1))["passed"])
        gate = top_three_evidence_gate(gate_rows(10, ahead=5, top3=0.5, rest=-0.1))
        self.assertEqual(gate["reason"], "unstable_edge")
        self.assertAlmostEqual(gate["top_3_ahead_share"], 0.5)

    def test_tied_sessions_are_not_counted_ahead(self) -> None:
        # Five equal +5% returns give means that differ only by float noise.
        rows = gate_rows(4, top3=-0.05, rest=-0.25)
        for owner in range(5, 11):
            rows += [candidate(owner, rank, 0.05) for rank in range(1, 6)]
        gate = top_three_evidence_gate(rows)
        self.assertEqual(gate["complete_session_count"], 10)
        self.assertEqual(gate["top_3_ahead_sessions"], 4)
        self.assertEqual(gate["reason"], "unstable_edge")
        self.assertFalse(gate["passed"])

    def test_effect_size_boundary(self) -> None:
        # edge = top3 - (3 * top3 + 2 * rest) / 5 = 2 * (top3 - rest) / 5
        self.assertTrue(top_three_evidence_gate(gate_rows(10, top3=0.0125, rest=0.0))["passed"])
        gate = top_three_evidence_gate(gate_rows(10, top3=0.0120, rest=0.0))
        self.assertEqual(gate["reason"], "small_edge")
        self.assertAlmostEqual(gate["mean_top_3_edge"], 0.0048)


class AdaptivePickExposureGateTests(unittest.TestCase):
    # get_candidate_outcomes is patched, so this database path is never opened.
    _base = Path(__file__).resolve().parent.parent / ".test_tmp" / "factor_evidence_unused"
    settings = Settings(base_dir=_base, data_dir=_base / "data", db_path=_base / "data" / "unused.db")
    prices = [
        PriceBar(ticker=f"AAA{i}", date=date(2026, 4, 21), open_price=9.5, close_price=10, volume=1_000_000)
        for i in range(5)
    ]

    def exposure(self, rows: list[dict[str, object]]) -> dict[str, object]:
        with patch("stock_expert.services.get_candidate_outcomes", return_value=rows):
            return adaptive_pick_exposure(self.settings, self.prices, before_review_date=date(2026, 4, 21))

    def test_noise_level_evidence_keeps_default_exposure(self) -> None:
        exposure = self.exposure(gate_rows(9))
        self.assertEqual(exposure["pick_count_cap"], self.settings.default_pick_count)
        self.assertEqual(exposure["policy"], "normal")
        self.assertNotIn("evidence_cutoff", exposure)
        self.assertEqual(exposure["top_3_evidence_gate"]["reason"], "insufficient_sessions")

    def test_gate_passing_evidence_switches_to_top_three(self) -> None:
        exposure = self.exposure(gate_rows(10))
        self.assertEqual(exposure["pick_count_cap"], 3)
        self.assertEqual(exposure["policy"], "reduced_for_rolling_top_3")
        self.assertTrue(exposure["top_3_evidence_gate"]["passed"])

    def test_no_top_three_signal_has_no_gate_payload(self) -> None:
        exposure = self.exposure(gate_rows(10, top3=-0.15, rest=0.05))
        self.assertEqual(exposure["pick_count_cap"], self.settings.default_pick_count)
        self.assertNotIn("top_3_evidence_gate", exposure)


if __name__ == "__main__":
    unittest.main()
