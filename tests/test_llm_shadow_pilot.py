"""LLM shadow pilot wiring (GitHub issue #66 step 3).

Real temporary SQLite databases under .test_tmp, seeded like
SignalWindowPublicationTests. No test touches the network: the runner is a
fake, or run_rerank gets a fake transport.
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from stock_expert import cli, services
from stock_expert.config import Settings
from stock_expert.constants import STRATEGY_FAMILY_LLM, STRATEGY_FAMILY_QUANT
from stock_expert.database import (
    connect,
    ensure_strategy_pilot,
    get_latest_snapshot_id,
    get_llm_strategy_run,
    get_strategy_pilot_baskets,
    get_strategy_pilot_state,
    init_db,
    persist_daily_snapshot,
    replace_picks_for_date,
)
from stock_expert.llm_strategy import PROMPT_VERSION, build_rerank_prompt, prompt_hash, response_schema
from stock_expert.models import LlmStrategyRunRecord, Weights
from stock_expert.pilot import (
    LLM_CONTROL_STRATEGY,
    LLM_RERANK_STRATEGY,
    LLM_SHORTLIST_SIZE,
    PILOT_NAME,
    evaluate_llm_shadow_sessions,
    llm_pilot_name,
)
from stock_expert.services import (
    LlmShadowRun,
    daily_summary,
    generate_picks,
    llm_shadow_pilot_output,
    picks_output,
    rank_candidates,
    review_output,
)

API_KEY = "sk-or-v1-shadow-pilot-test-key-0123456789"
MODEL_A = "test/model-a:free"
MODEL_B = "test/model-b:free"
SIGNAL_DATE = date(2026, 11, 18)
TRADE_DATE = date(2026, 11, 19)
SEED_DAYS = [date(2026, 11, day) for day in (11, 12, 13, 16, 17, 18)]


class FakeRunner:
    """Stands in for run_rerank; picks the weakest shortlist names, best last."""

    def __init__(self, status: str = "ok", exc: BaseException | None = None, duplicate: bool = False) -> None:
        self.status = status
        self.exc = exc
        self.duplicate = duplicate
        self.calls: list[dict[str, object]] = []

    def __call__(
        self,
        settings,
        candidates,
        basket_size,
        signal_snapshot_id,
        signal_date,
        target_trade_date,
        pilot_name=None,
        transport=None,
    ) -> LlmStrategyRunRecord:
        tickers = [candidate.ticker for candidate in candidates]
        self.calls.append(
            {
                "tickers": tickers,
                "basket_size": basket_size,
                "signal_date": signal_date,
                "target_trade_date": target_trade_date,
                "pilot_name": pilot_name,
            }
        )
        if self.exc is not None:
            raise self.exc
        messages = build_rerank_prompt(candidates, basket_size, signal_date, target_trade_date)
        chosen = list(reversed(tickers[-basket_size:]))
        if self.duplicate:
            chosen = [chosen[0]] * basket_size
        parsed = (
            [{"ticker": ticker, "rank": rank, "rationale": "fits"} for rank, ticker in enumerate(chosen, start=1)]
            if self.status == "ok"
            else None
        )
        return LlmStrategyRunRecord(
            signal_snapshot_id=signal_snapshot_id,
            signal_date=signal_date,
            target_trade_date=target_trade_date,
            model_id=settings.llm_model,
            prompt_version=PROMPT_VERSION,
            prompt_hash=prompt_hash(messages, response_schema(basket_size)),
            request_params={
                "messages": messages,
                "client": {"finish_reason": "stop" if self.status != "error" else None},
            },
            candidate_tickers=tickers,
            status=self.status,
            pilot_name=pilot_name,
            raw_response="{}" if self.status != "error" else None,
            parsed_picks=parsed,
            reasoning_text="PRIVATE REASONING TEXT",
            error_message=None if self.status == "ok" else f"{self.status} answer",
            prompt_tokens=900,
            completion_tokens=120,
            cost_usd=0.0015,
            latency_ms=2100,
        )


class ChoosingTransport:
    """Fake OpenRouter transport that answers with the last N shortlist names."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, url, headers, body, timeout):
        self.calls += 1
        request = json.loads(body)
        payload = json.loads(request["messages"][1]["content"])
        tickers = [row["ticker"] for row in payload["candidates"]]
        size = payload["basket_size"]
        picks = [
            {"ticker": ticker, "rank": rank, "rationale": "fits"}
            for rank, ticker in enumerate(reversed(tickers[-size:]), start=1)
        ]
        content = json.dumps({"picks": picks, "reasoning": "weakest first"})
        response = {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 800, "completion_tokens": 90, "cost": 0},
        }
        return 200, {}, json.dumps(response)


class LlmShadowPilotTestCase(unittest.TestCase):
    def _settings(self, name: str, api_key: str | None = API_KEY, model: str = MODEL_A) -> Settings:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"llm_shadow_{name}_{uuid.uuid4().hex}"
        settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
            llm_model=model,
            openrouter_api_key=api_key,
        )
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base_dir, True)
        init_db(settings)
        return settings

    def _seed(self, settings: Settings, with_prices: bool = True) -> None:
        for position, day in enumerate(SEED_DAYS):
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

    def _reimport_signal_day(self, settings: Settings, bump: float = 0.0) -> int:
        """A same-day re-import: a new snapshot for SIGNAL_DATE, optionally with T7 moved."""
        position = len(SEED_DAYS) - 1
        rows = []
        for index in range(8):
            close = 10.0 + position * (0.15 + 0.05 * index) + (0.4 if index % 3 == 0 else 0.0)
            if index == 7:
                close += bump
            rows.append((f"T{index}", SIGNAL_DATE, close - 0.05 * (index % 4), close, 1_000_000.0 * (1 + (position * index) % 5)))
        return persist_daily_snapshot(settings, SIGNAL_DATE, "daily_csv", "data", [], rows)

    def _runs(self, settings: Settings) -> list[dict[str, object]]:
        with connect(settings) as conn:
            ids = [
                (int(row["signal_snapshot_id"]))
                for row in conn.execute("SELECT signal_snapshot_id FROM llm_strategy_runs ORDER BY id")
            ]
        return [get_llm_strategy_run(settings, snapshot, MODEL_A, PROMPT_VERSION) for snapshot in ids]

    def _seed_review_day(self, settings: Settings) -> dict[str, float]:
        returns = {f"T{index}": round(0.01 * (index - 3), 4) for index in range(8)}
        persist_daily_snapshot(
            settings,
            TRADE_DATE,
            "daily_csv",
            "data",
            [],
            [
                (ticker, TRADE_DATE, 10.0, 10.0 * (1.0 + value), 2_000_000.0)
                for ticker, value in returns.items()
            ],
        )
        return returns

    def _publish(
        self,
        settings: Settings,
        runner=None,
        transport=None,
        today: date | None = SIGNAL_DATE,
    ) -> tuple[list, LlmShadowRun]:
        llm_shadow = LlmShadowRun(today=today, runner=runner, transport=transport)
        picks = generate_picks(settings, SIGNAL_DATE, llm_shadow=llm_shadow)
        return picks, llm_shadow

    def _snapshot_id(self, settings: Settings) -> int:
        snapshot_id = get_latest_snapshot_id(settings, SIGNAL_DATE)
        assert snapshot_id is not None
        return snapshot_id

    def _llm_counts(self, settings: Settings) -> dict[str, int]:
        with connect(settings) as conn:
            return {
                "runs": int(conn.execute("SELECT COUNT(*) FROM llm_strategy_runs").fetchone()[0]),
                "pilot_picks": int(
                    conn.execute(
                        "SELECT COUNT(*) FROM strategy_pilot_picks WHERE pilot_name LIKE 'llm-rerank:%'"
                    ).fetchone()[0]
                ),
                "pilot_state": int(
                    conn.execute(
                        "SELECT COUNT(*) FROM strategy_pilot_state WHERE pilot_name LIKE 'llm-rerank:%'"
                    ).fetchone()[0]
                ),
                "llm_family_picks": int(
                    conn.execute("SELECT COUNT(*) FROM picks WHERE strategy_family = 'llm'").fetchone()[0]
                ),
            }

    def _persisted_picks(self, settings: Settings) -> list[tuple]:
        with connect(settings) as conn:
            return [
                tuple(row)
                for row in conn.execute(
                    """
                    SELECT ticker, score, momentum, volume, risk, selection_bucket, strategy_family
                    FROM picks WHERE snapshot_id = ? ORDER BY ticker
                    """,
                    (self._snapshot_id(settings),),
                )
            ]

    def _llm_baskets(self, settings: Settings, model: str = MODEL_A) -> list:
        return get_strategy_pilot_baskets(
            settings,
            snapshot_id=self._snapshot_id(settings),
            pilot_name=llm_pilot_name(model, PROMPT_VERSION),
        )

    def _no_llm_rows(self, settings: Settings) -> None:
        self.assertEqual(
            self._llm_counts(settings),
            {"runs": 0, "pilot_picks": 0, "pilot_state": 0, "llm_family_picks": 0},
        )


class LlmShadowPublicationTests(LlmShadowPilotTestCase):
    def test_pilot_name_tracks_model_and_prompt_version(self) -> None:
        self.assertEqual(llm_pilot_name(MODEL_A, "rerank-v1"), f"llm-rerank:{MODEL_A}:rerank-v1")
        self.assertNotEqual(llm_pilot_name(MODEL_A, "rerank-v1"), llm_pilot_name(MODEL_B, "rerank-v1"))
        self.assertNotEqual(llm_pilot_name(MODEL_A, "rerank-v1"), llm_pilot_name(MODEL_A, "rerank-v2"))
        self.assertEqual(LLM_SHORTLIST_SIZE, 30)

    def test_ok_run_persists_run_and_both_baskets_while_picks_stay_quant(self) -> None:
        settings = self._settings("ok")
        self._seed(settings)
        runner = FakeRunner("ok")

        picks, llm_shadow = self._publish(settings, runner=runner)

        self.assertTrue(picks)
        ranked = rank_candidates(settings, SIGNAL_DATE)
        self.assertEqual(len(runner.calls), 1)
        call = runner.calls[0]
        self.assertEqual(call["tickers"], [pick.ticker for pick in ranked[:LLM_SHORTLIST_SIZE]])
        self.assertEqual(call["basket_size"], len(picks))
        self.assertEqual(call["target_trade_date"], TRADE_DATE)
        self.assertEqual(call["pilot_name"], llm_pilot_name(MODEL_A, PROMPT_VERSION))
        self.assertEqual(llm_shadow.outcome, "called")
        self.assertIsNone(llm_shadow.skip_reason)

        stored = get_llm_strategy_run(settings, self._snapshot_id(settings), MODEL_A, PROMPT_VERSION)
        assert stored is not None
        self.assertEqual(stored["status"], "ok")
        self.assertEqual(stored["pilot_name"], llm_pilot_name(MODEL_A, PROMPT_VERSION))

        baskets = self._llm_baskets(settings)
        quant_rows = [row for row in baskets if row["strategy"] == LLM_CONTROL_STRATEGY]
        llm_rows = [row for row in baskets if row["strategy"] == LLM_RERANK_STRATEGY]
        self.assertEqual([row["ticker"] for row in quant_rows], [pick.ticker for pick in picks])
        self.assertEqual({row["strategy_family"] for row in quant_rows}, {STRATEGY_FAMILY_QUANT})
        expected_llm = list(reversed(call["tickers"][-len(picks):]))
        self.assertEqual([row["ticker"] for row in llm_rows], expected_llm)
        self.assertEqual([row["selection_rank"] for row in llm_rows], list(range(1, len(picks) + 1)))
        self.assertEqual({row["strategy_family"] for row in llm_rows}, {STRATEGY_FAMILY_LLM})
        self.assertEqual({row["selection_bucket"] for row in llm_rows}, {LLM_RERANK_STRATEGY})
        positions = {pick.ticker: rank for rank, pick in enumerate(ranked, start=1)}
        scores = {pick.ticker: pick.score for pick in ranked}
        for row in llm_rows:
            self.assertEqual(row["candidate_rank"], positions[row["ticker"]])
            self.assertEqual(row["score"], scores[row["ticker"]])

        state = services.get_strategy_pilot_state_named(settings, llm_pilot_name(MODEL_A, PROMPT_VERSION))
        self.assertEqual(state["status"], "active")
        self.assertEqual(state["started_signal_date"], SIGNAL_DATE.isoformat())
        self.assertEqual(state["decision_reason"], "shadow_pilot")

        # LLM rows never enter the operational picks table.
        persisted = self._persisted_picks(settings)
        self.assertEqual(sorted(row[0] for row in persisted), sorted(pick.ticker for pick in picks))
        self.assertEqual({row[6] for row in persisted}, {STRATEGY_FAMILY_QUANT})
        self.assertEqual(self._llm_counts(settings)["llm_family_picks"], 0)

    def test_real_run_rerank_with_fake_transport_publishes_llm_basket(self) -> None:
        settings = self._settings("transport")
        self._seed(settings)
        transport = ChoosingTransport()

        picks, llm_shadow = self._publish(settings, transport=transport)

        self.assertEqual(transport.calls, 1)
        self.assertEqual(llm_shadow.outcome, "called")
        llm_rows = [row for row in self._llm_baskets(settings) if row["strategy"] == LLM_RERANK_STRATEGY]
        self.assertEqual(len(llm_rows), len(picks))
        stored = get_llm_strategy_run(settings, self._snapshot_id(settings), MODEL_A, PROMPT_VERSION)
        self.assertEqual(stored["status"], "ok")
        self.assertNotIn(API_KEY, json.dumps(stored))

    def test_invalid_and_error_runs_store_the_run_and_quant_control_only(self) -> None:
        for status in ("invalid", "error"):
            with self.subTest(status=status):
                settings = self._settings(status)
                self._seed(settings)

                picks, llm_shadow = self._publish(settings, runner=FakeRunner(status))

                self.assertEqual(llm_shadow.outcome, "called")
                stored = get_llm_strategy_run(settings, self._snapshot_id(settings), MODEL_A, PROMPT_VERSION)
                self.assertEqual(stored["status"], status)
                baskets = self._llm_baskets(settings)
                self.assertEqual({row["strategy"] for row in baskets}, {LLM_CONTROL_STRATEGY})
                self.assertEqual([row["ticker"] for row in baskets], [pick.ticker for pick in picks])
                self.assertEqual(self._llm_counts(settings)["llm_family_picks"], 0)

    def test_rerun_reuses_the_stored_run_without_calling(self) -> None:
        settings = self._settings("rerun")
        self._seed(settings)
        first = FakeRunner("ok")
        self._publish(settings, runner=first)
        before = get_llm_strategy_run(settings, self._snapshot_id(settings), MODEL_A, PROMPT_VERSION)
        baskets_before = [tuple(row) for row in self._llm_baskets(settings)]

        second = FakeRunner("error")
        # Reuse needs no key and no network.
        _, llm_shadow = self._publish(
            replace(settings, openrouter_api_key=None), runner=second, today=date(2026, 12, 1)
        )

        self.assertEqual(second.calls, [])
        self.assertEqual(llm_shadow.outcome, "reused")
        self.assertEqual(
            get_llm_strategy_run(settings, self._snapshot_id(settings), MODEL_A, PROMPT_VERSION),
            before,
        )
        self.assertEqual([tuple(row) for row in self._llm_baskets(settings)], baskets_before)
        self.assertEqual(self._llm_counts(settings)["runs"], 1)

    def test_rerun_with_a_changed_prompt_skips_instead_of_reusing_the_stored_run(self) -> None:
        settings = self._settings("prompt_mismatch")
        self._seed(settings)
        first_picks, _ = self._publish(settings, runner=FakeRunner("ok"))
        before = get_llm_strategy_run(settings, self._snapshot_id(settings), MODEL_A, PROMPT_VERSION)
        assert before is not None
        persisted_before = self._persisted_picks(settings)
        self.assertTrue(self._llm_baskets(settings))
        changed_hashes: list[str] = []

        def changed_prompt(candidates, basket_size, signal_date, target_trade_date):
            messages = build_rerank_prompt(candidates, basket_size, signal_date, target_trade_date)
            messages[0] = {**messages[0], "content": messages[0]["content"] + " Changed."}
            changed_hashes.append(prompt_hash(messages, response_schema(basket_size)))
            return messages

        second = FakeRunner("ok")
        with patch("stock_expert.services.build_rerank_prompt", side_effect=changed_prompt):
            picks, llm_shadow = self._publish(settings, runner=second)

        self.assertEqual(second.calls, [])
        self.assertEqual(llm_shadow.outcome, "skipped")
        self.assertEqual(llm_shadow.skip_reason, "prompt_mismatch")
        self.assertIsNone(llm_shadow.reuse_reason)
        for text in (f"run {before['id']} ", before["prompt_hash"][:12], changed_hashes[0][:12], "PROMPT_VERSION"):
            self.assertIn(text, llm_shadow.skip_detail)
        self.assertEqual(
            get_llm_strategy_run(settings, self._snapshot_id(settings), MODEL_A, PROMPT_VERSION),
            before,
        )
        self.assertEqual(self._llm_counts(settings)["runs"], 1)
        self.assertEqual(picks, first_picks)
        self.assertEqual(self._persisted_picks(settings), persisted_before)
        self.assertEqual(self._llm_baskets(settings), [])
        report = json.loads(llm_shadow_pilot_output(settings, SIGNAL_DATE, llm_shadow=llm_shadow))
        self.assertEqual(report["run"]["skip_reason"], "prompt_mismatch")
        self.assertEqual(report["run"]["skip_detail"], llm_shadow.skip_detail)
        self.assertFalse(report["run"]["reused"])

    def test_prompt_build_failure_with_a_stored_run_is_a_runner_exception_skip(self) -> None:
        settings = self._settings("prompt_failure")
        self._seed(settings)
        first_picks, _ = self._publish(settings, runner=FakeRunner("ok"))

        second = FakeRunner("ok")
        with patch("stock_expert.services.build_rerank_prompt", side_effect=ValueError("bad prompt")):
            picks, llm_shadow = self._publish(settings, runner=second)

        self.assertEqual(second.calls, [])
        self.assertEqual(llm_shadow.skip_reason, "runner_exception")
        self.assertEqual(picks, first_picks)
        self.assertEqual(self._llm_counts(settings)["runs"], 1)

    def test_same_day_reimport_with_identical_prompt_copies_the_answer(self) -> None:
        settings = self._settings("reimport_same")
        self._seed(settings)
        runner = FakeRunner("ok")
        self._publish(settings, runner=runner)
        first_snapshot = self._snapshot_id(settings)
        first_llm = [
            (row["ticker"], row["selection_rank"])
            for row in self._llm_baskets(settings)
            if row["strategy"] == LLM_RERANK_STRATEGY
        ]

        second_snapshot = self._reimport_signal_day(settings)
        self.assertNotEqual(second_snapshot, first_snapshot)
        self.assertEqual(self._snapshot_id(settings), second_snapshot)
        _, llm_shadow = self._publish(settings, runner=runner)

        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(llm_shadow.outcome, "reused")
        self.assertEqual(llm_shadow.reuse_reason, "reused_identical_prompt")
        first, second = self._runs(settings)
        self.assertEqual(second["signal_snapshot_id"], second_snapshot)
        self.assertEqual(second["request_params"]["client"]["reused_from_run_id"], first["id"])
        self.assertEqual(llm_shadow.reused_from_run_id, first["id"])
        for key in (
            "status", "prompt_hash", "raw_response", "parsed_picks", "reasoning_text",
            "prompt_tokens", "completion_tokens", "cost_usd", "latency_ms", "created_at",
            "candidate_tickers",
        ):
            self.assertEqual(second[key], first[key], key)
        self.assertEqual(second["request_params"]["messages"], first["request_params"]["messages"])
        second_llm = [
            (row["ticker"], row["selection_rank"])
            for row in self._llm_baskets(settings)
            if row["strategy"] == LLM_RERANK_STRATEGY
        ]
        self.assertEqual(second_llm, first_llm)
        report = json.loads(llm_shadow_pilot_output(settings, SIGNAL_DATE, llm_shadow=llm_shadow))
        self.assertTrue(report["run"]["reused"])
        self.assertEqual(report["run"]["reuse_reason"], "reused_identical_prompt")
        self.assertEqual(report["run"]["reused_from_run_id"], first["id"])

        # The copy is itself insert-once for its snapshot: a third run reuses it.
        _, third = self._publish(settings, runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(third.reuse_reason, "reused_stored_run")
        self.assertEqual(len(self._runs(settings)), 2)

    def test_same_day_reimport_with_changed_data_calls_again(self) -> None:
        settings = self._settings("reimport_changed")
        self._seed(settings)
        runner = FakeRunner("ok")
        self._publish(settings, runner=runner)

        self._reimport_signal_day(settings, bump=0.9)
        _, llm_shadow = self._publish(settings, runner=runner)

        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(llm_shadow.outcome, "called")
        first, second = self._runs(settings)
        self.assertNotEqual(first["prompt_hash"], second["prompt_hash"])
        self.assertNotIn("reused_from_run_id", second["request_params"]["client"])

    def test_same_day_reimport_after_an_error_run_calls_again(self) -> None:
        settings = self._settings("reimport_error")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("error"))

        self._reimport_signal_day(settings)
        retry = FakeRunner("ok")
        _, llm_shadow = self._publish(settings, runner=retry)

        self.assertEqual(len(retry.calls), 1)
        self.assertEqual(llm_shadow.outcome, "called")
        first, second = self._runs(settings)
        self.assertEqual(first["prompt_hash"], second["prompt_hash"])
        self.assertEqual((first["status"], second["status"]), ("error", "ok"))
        self.assertNotIn("reused_from_run_id", second["request_params"]["client"])

    def test_identical_prompt_copy_needs_no_key(self) -> None:
        settings = self._settings("reimport_nokey")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("invalid"))
        self._reimport_signal_day(settings)
        runner = FakeRunner("ok")

        _, llm_shadow = self._publish(replace(settings, openrouter_api_key=None), runner=runner)

        self.assertEqual(runner.calls, [])
        self.assertEqual(llm_shadow.reuse_reason, "reused_identical_prompt")
        self.assertEqual([run["status"] for run in self._runs(settings)], ["invalid", "invalid"])
        self.assertEqual({row["strategy"] for row in self._llm_baskets(settings)}, {LLM_CONTROL_STRATEGY})

    def test_skips_never_call_the_runner_or_store_llm_rows(self) -> None:
        cases = {
            "missing_api_key": {"api_key": None, "today": SIGNAL_DATE, "with_prices": True},
            "historical_signal_date": {"api_key": API_KEY, "today": date(2026, 11, 20), "with_prices": True},
            "empty_basket": {"api_key": API_KEY, "today": SIGNAL_DATE, "with_prices": False},
        }
        for reason, case in cases.items():
            with self.subTest(reason=reason):
                settings = self._settings(reason, api_key=case["api_key"])
                self._seed(settings, with_prices=case["with_prices"])
                runner = FakeRunner("ok")

                _, llm_shadow = self._publish(settings, runner=runner, today=case["today"])

                self.assertEqual(runner.calls, [])
                self.assertEqual(llm_shadow.outcome, "skipped")
                self.assertEqual(llm_shadow.skip_reason, reason)
                self._no_llm_rows(settings)
                report = json.loads(llm_shadow_pilot_output(settings, SIGNAL_DATE, llm_shadow=llm_shadow))
                self.assertEqual(report["run"], {"status": "skipped", "skip_reason": reason})

    def test_target_trade_day_itself_is_not_forward(self) -> None:
        # An evening `routine --date <signal date>` on the target day could
        # see that session's outcome, so it must not call the model.
        settings = self._settings("same_day")
        self._seed(settings)
        runner = FakeRunner("ok")

        _, llm_shadow = self._publish(settings, runner=runner, today=TRADE_DATE)

        self.assertEqual(runner.calls, [])
        self.assertEqual(llm_shadow.skip_reason, "historical_signal_date")
        self._no_llm_rows(settings)

    def _publish_at(self, settings: Settings, utc_now: datetime, host_today: date, runner) -> LlmShadowRun:
        """Publish with the default ``today``: a fixed instant on a host whose local date is ``host_today``."""

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return utc_now.astimezone(tz)

        class HostDate(date):
            @classmethod
            def today(cls):
                return host_today

        with (
            patch("stock_expert.investing_csv.datetime", FixedClock),
            patch("stock_expert.services.date", HostDate),
        ):
            _, llm_shadow = self._publish(settings, runner=runner, today=None)
        return llm_shadow

    def test_default_today_skips_once_the_target_day_starts_in_istanbul(self) -> None:
        # Hosts west of Istanbul still show the signal date at these instants (#109).
        for name, hour, minute in (("istanbul_midnight", 21, 0), ("istanbul_night", 22, 30)):
            with self.subTest(name):
                settings = self._settings(name)
                self._seed(settings)
                runner = FakeRunner("ok")

                llm_shadow = self._publish_at(
                    settings,
                    datetime(2026, 11, 18, hour, minute, tzinfo=timezone.utc),
                    host_today=SIGNAL_DATE,
                    runner=runner,
                )

                self.assertEqual(runner.calls, [])
                self.assertEqual(llm_shadow.skip_reason, "historical_signal_date")
                self._no_llm_rows(settings)

    def test_default_today_still_calls_just_before_istanbul_midnight(self) -> None:
        # A host east of Istanbul already shows the target day at 23:59 Istanbul.
        settings = self._settings("before_istanbul_midnight")
        self._seed(settings)
        runner = FakeRunner("ok")

        llm_shadow = self._publish_at(
            settings,
            datetime(2026, 11, 18, 20, 59, tzinfo=timezone.utc),
            host_today=TRADE_DATE,
            runner=runner,
        )

        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(llm_shadow.outcome, "called")

    def test_target_day_rerun_only_copies_a_run_made_before_the_target_day(self) -> None:
        settings = self._settings("same_day_copy")
        self._seed(settings)
        runner = FakeRunner("ok")
        self._publish(settings, runner=runner, today=SIGNAL_DATE)
        self._reimport_signal_day(settings)

        _, llm_shadow = self._publish(settings, runner=runner, today=TRADE_DATE)

        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(llm_shadow.reuse_reason, "reused_identical_prompt")
        first, second = self._runs(settings)
        self.assertEqual(second["request_params"]["client"]["reused_from_run_id"], first["id"])
        self.assertEqual(second["created_at"], first["created_at"])

        # With changed data the target-day rerun cannot call: nothing new is stored.
        self._reimport_signal_day(settings, bump=0.9)
        _, changed = self._publish(settings, runner=runner, today=TRADE_DATE)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(changed.skip_reason, "historical_signal_date")
        self.assertEqual(len(self._runs(settings)), 2)
        self.assertEqual(self._llm_baskets(settings), [])

    def test_dry_run_picks_and_daily_never_run_the_arm(self) -> None:
        settings = self._settings("paths")
        self._seed(settings)
        runner = FakeRunner("ok")

        with patch("stock_expert.services.run_rerank", side_effect=AssertionError("network")) as default_runner:
            llm_shadow = LlmShadowRun(today=SIGNAL_DATE, runner=runner)
            generate_picks(settings, SIGNAL_DATE, dry_run=True, llm_shadow=llm_shadow)
            self.assertEqual(llm_shadow.skip_reason, "dry_run")
            picks_output(settings, SIGNAL_DATE, dry_run=True)
            picks_output(settings, SIGNAL_DATE)
            daily_summary(settings, SIGNAL_DATE)
            generate_picks(settings, SIGNAL_DATE)

        default_runner.assert_not_called()
        self.assertEqual(runner.calls, [])
        self._no_llm_rows(settings)
        self.assertTrue(self._persisted_picks(settings))

    def test_runner_exception_still_publishes_quant_picks(self) -> None:
        settings = self._settings("raises")
        control = self._settings("raises_control")
        self._seed(settings)
        self._seed(control)

        picks, llm_shadow = self._publish(settings, runner=FakeRunner(exc=RuntimeError(f"boom {API_KEY}")))
        control_picks = generate_picks(control, SIGNAL_DATE)

        self.assertEqual(picks, control_picks)
        self.assertEqual(self._persisted_picks(settings), self._persisted_picks(control))
        self.assertEqual(llm_shadow.skip_reason, "runner_exception")
        self.assertNotIn(API_KEY, llm_shadow.skip_detail)
        self._no_llm_rows(settings)

    def test_publication_failure_rolls_back_llm_rows_and_publishes_quant_alone(self) -> None:
        settings = self._settings("dup")
        control = self._settings("dup_control")
        self._seed(settings)
        self._seed(control)

        picks, llm_shadow = self._publish(settings, runner=FakeRunner("ok", duplicate=True))
        generate_picks(control, SIGNAL_DATE)

        self.assertEqual(llm_shadow.skip_reason, "publication_failed")
        self.assertIn("IntegrityError", llm_shadow.skip_detail)
        self.assertIn("run record saved", llm_shadow.skip_detail)
        self.assertEqual(self._persisted_picks(settings), self._persisted_picks(control))
        # The paid answer is kept as a run row; no pilot state or baskets.
        self.assertEqual(
            self._llm_counts(settings),
            {"runs": 1, "pilot_picks": 0, "pilot_state": 0, "llm_family_picks": 0},
        )
        report = json.loads(llm_shadow_pilot_output(settings, SIGNAL_DATE, llm_shadow=llm_shadow))
        self.assertEqual(report["run"]["status"], "ok")
        self.assertEqual(report["run"]["skip_reason"], "publication_failed")

    def test_run_only_fallback_failure_is_reported_not_raised(self) -> None:
        settings = self._settings("dup_locked")
        self._seed(settings)

        with patch(
            "stock_expert.services.insert_llm_strategy_run",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            picks, llm_shadow = self._publish(settings, runner=FakeRunner("ok", duplicate=True))

        self.assertTrue(picks)
        self.assertTrue(self._persisted_picks(settings))
        self.assertEqual(llm_shadow.skip_reason, "publication_failed")
        self.assertIn("run record not saved: OperationalError: database is locked", llm_shadow.skip_detail)
        self._no_llm_rows(settings)

    def test_republish_without_llm_drops_unreviewed_llm_baskets(self) -> None:
        settings = self._settings("cleanup")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self.assertTrue(self._llm_baskets(settings))

        # The `picks` command path: same snapshot, no LLM publication.
        generate_picks(settings, SIGNAL_DATE)

        self.assertEqual(self._llm_baskets(settings), [])
        counts = self._llm_counts(settings)
        self.assertEqual((counts["runs"], counts["pilot_state"], counts["pilot_picks"]), (1, 1, 0))
        self.assertTrue(self._persisted_picks(settings))

    def test_republish_without_llm_keeps_reviewed_llm_baskets(self) -> None:
        settings = self._settings("cleanup_reviewed")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)
        before = [tuple(row) for row in self._llm_baskets(settings)]
        self.assertTrue(before)

        replace_picks_for_date(settings, [], SIGNAL_DATE, snapshot_id=self._snapshot_id(settings))

        self.assertEqual([tuple(row) for row in self._llm_baskets(settings)], before)

    def test_changed_prompt_after_review_keeps_the_reviewed_llm_baskets(self) -> None:
        settings = self._settings("mismatch_reviewed")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)
        before = [tuple(row) for row in self._llm_baskets(settings)]
        self.assertTrue(before)

        second = FakeRunner("ok")
        changed = [{"role": "user", "content": "changed prompt"}]
        llm_shadow = LlmShadowRun(today=SIGNAL_DATE, runner=second)
        # The bucketed pilot's own guard refuses to republish a reviewed snapshot.
        with patch("stock_expert.services.build_rerank_prompt", return_value=changed):
            with self.assertRaisesRegex(ValueError, "reviewed pilot basket is immutable"):
                generate_picks(settings, SIGNAL_DATE, llm_shadow=llm_shadow)

        self.assertEqual(second.calls, [])
        self.assertEqual(llm_shadow.skip_reason, "reviewed_session")
        self.assertEqual([tuple(row) for row in self._llm_baskets(settings)], before)

    def test_llm_rows_publish_when_the_bucketed_pilot_does_not_apply(self) -> None:
        settings = self._settings("no_bucketed")
        self._seed(settings)
        ensure_strategy_pilot(
            settings,
            date(2026, 11, 30),
            Weights(date=date(2026, 11, 30), momentum_weight=0.6, volume_weight=0.4),
        )

        picks, llm_shadow = self._publish(settings, runner=FakeRunner("ok"))

        self.assertEqual(llm_shadow.outcome, "called")
        self.assertEqual(get_strategy_pilot_baskets(settings, snapshot_id=self._snapshot_id(settings)), [])
        strategies = {row["strategy"] for row in self._llm_baskets(settings)}
        self.assertEqual(strategies, {LLM_CONTROL_STRATEGY, LLM_RERANK_STRATEGY})
        self.assertEqual(len(self._persisted_picks(settings)), len(picks))


class SignalPublicationTests(LlmShadowPilotTestCase):
    """Signals commit with the picks they rank, or not at all (GitHub issue #107)."""

    def _seeded(self, name: str, pilot_applies: bool) -> Settings:
        settings = self._settings(name)
        self._seed(settings)
        if not pilot_applies:
            ensure_strategy_pilot(
                settings,
                date(2026, 11, 30),
                Weights(date=date(2026, 11, 30), momentum_weight=0.6, volume_weight=0.4),
            )
        return settings

    def _signals(self, settings: Settings) -> list[tuple]:
        with connect(settings) as conn:
            return [
                tuple(row)
                for row in conn.execute(
                    "SELECT snapshot_id, ticker, date, momentum, volume_spike FROM signals ORDER BY snapshot_id, ticker"
                )
            ]

    def _bucketed_baskets(self, settings: Settings) -> list:
        return get_strategy_pilot_baskets(settings, snapshot_id=self._snapshot_id(settings))

    def test_interrupted_model_call_stores_neither_signals_nor_picks(self) -> None:
        for pilot_applies in (True, False):
            with self.subTest(pilot_applies=pilot_applies):
                settings = self._seeded("interrupted", pilot_applies)
                locks: list[bool] = []

                def interrupt(*args, **kwargs):
                    # A second writer gets the lock at once: no write transaction is open here.
                    conn = sqlite3.connect(settings.db_path, timeout=0)
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        locks.append(True)
                        conn.rollback()
                    finally:
                        conn.close()
                    raise KeyboardInterrupt

                with self.assertRaises(KeyboardInterrupt):
                    self._publish(settings, runner=interrupt)

                self.assertEqual(locks, [True])
                self.assertEqual(self._signals(settings), [])
                self.assertEqual(self._persisted_picks(settings), [])
                self.assertEqual(self._bucketed_baskets(settings), [])

    def test_failed_publication_rolls_back_signals_and_picks(self) -> None:
        for pilot_applies in (True, False):
            with self.subTest(pilot_applies=pilot_applies):
                settings = self._seeded("failed", pilot_applies)

                # Coverage is written after the signals and the picks.
                with patch(
                    "stock_expert.database._replace_signal_window_coverage_conn",
                    side_effect=RuntimeError("coverage failure"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "coverage failure"):
                        generate_picks(settings, SIGNAL_DATE)

                self.assertEqual(self._signals(settings), [])
                self.assertEqual(self._persisted_picks(settings), [])
                self.assertEqual(self._bucketed_baskets(settings), [])

    def test_llm_publication_failure_still_stores_signals_and_picks(self) -> None:
        for pilot_applies in (True, False):
            with self.subTest(pilot_applies=pilot_applies):
                settings = self._seeded("fallback", pilot_applies)
                control = self._seeded("fallback_control", pilot_applies)

                picks, llm_shadow = self._publish(settings, runner=FakeRunner("ok", duplicate=True))

                self.assertEqual(picks, generate_picks(control, SIGNAL_DATE))
                self.assertEqual(llm_shadow.skip_reason, "publication_failed")
                self.assertEqual(len(self._signals(settings)), 8)
                self.assertEqual(self._signals(settings), self._signals(control))
                self.assertTrue(self._persisted_picks(settings))
                self.assertEqual(self._persisted_picks(settings), self._persisted_picks(control))


class LlmShadowReviewTests(LlmShadowPilotTestCase):
    def _sessions(self, settings: Settings, pilot_name: str) -> list[dict[str, object]]:
        with connect(settings) as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM strategy_pilot_sessions WHERE pilot_name = ? ORDER BY strategy",
                    (pilot_name,),
                )
            ]

    def _bucketed_evidence(self, settings: Settings) -> tuple:
        with connect(settings) as conn:
            sessions = [
                tuple(row)
                for row in conn.execute(
                    "SELECT * FROM strategy_pilot_sessions WHERE pilot_name = ? ORDER BY strategy",
                    (PILOT_NAME,),
                )
            ]
            baskets = [
                tuple(row)
                for row in conn.execute(
                    "SELECT * FROM strategy_pilot_picks WHERE pilot_name = ? ORDER BY strategy, selection_rank",
                    (PILOT_NAME,),
                )
            ]
        state = dict(get_strategy_pilot_state(settings))
        state.pop("updated_at")
        return self._persisted_picks(settings), baskets, sessions, state

    def test_review_writes_llm_sessions_once_in_the_review_transaction(self) -> None:
        settings = self._settings("review")
        self._seed(settings)
        picks, _ = self._publish(settings, runner=FakeRunner("ok"))
        returns = self._seed_review_day(settings)

        review_output(settings, TRADE_DATE)

        pilot_name = llm_pilot_name(MODEL_A, PROMPT_VERSION)
        sessions = self._sessions(settings, pilot_name)
        self.assertEqual([row["strategy"] for row in sessions], [LLM_RERANK_STRATEGY, LLM_CONTROL_STRATEGY])
        by_strategy = {row["strategy"]: row for row in sessions}
        self.assertEqual(by_strategy[LLM_CONTROL_STRATEGY]["strategy_family"], STRATEGY_FAMILY_QUANT)
        self.assertEqual(by_strategy[LLM_RERANK_STRATEGY]["strategy_family"], STRATEGY_FAMILY_LLM)
        self.assertEqual({row["is_complete"] for row in sessions}, {1})
        self.assertEqual({row["review_date"] for row in sessions}, {TRADE_DATE.isoformat()})
        quant_expected = round(sum(returns[pick.ticker] for pick in picks) / len(picks), 6)
        self.assertAlmostEqual(by_strategy[LLM_CONTROL_STRATEGY]["avg_return"], quant_expected, places=6)
        llm_tickers = [row["ticker"] for row in self._llm_baskets(settings) if row["strategy"] == LLM_RERANK_STRATEGY]
        llm_expected = round(sum(returns[ticker] for ticker in llm_tickers) / len(llm_tickers), 6)
        self.assertAlmostEqual(by_strategy[LLM_RERANK_STRATEGY]["avg_return"], llm_expected, places=6)
        # Shadow: no promotion logic, status stays active, stats untouched.
        state = services.get_strategy_pilot_state_named(settings, pilot_name)
        self.assertEqual(state["status"], "active")
        self.assertEqual(state["completed_sessions"], 0)

        before = self._sessions(settings, pilot_name)
        baskets_before = [tuple(row) for row in self._llm_baskets(settings)]
        review_output(settings, TRADE_DATE)
        self.assertEqual(self._sessions(settings, pilot_name), before)
        self.assertEqual([tuple(row) for row in self._llm_baskets(settings)], baskets_before)

    def test_llm_review_failure_rolls_back_the_whole_review(self) -> None:
        settings = self._settings("review_fail")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self._seed_review_day(settings)

        with patch(
            "stock_expert.database._insert_llm_shadow_pilot_results_conn",
            side_effect=RuntimeError("llm review failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "llm review failure"):
                review_output(settings, TRADE_DATE)

        with connect(settings) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM review_runs").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM strategy_pilot_sessions").fetchone()[0], 0)

    def test_bucketed_pilot_evidence_is_unchanged_by_the_shadow_arm(self) -> None:
        shadow = self._settings("bucketed_shadow")
        control = self._settings("bucketed_control")
        for settings in (shadow, control):
            self._seed(settings)
        self._publish(shadow, runner=FakeRunner("ok"))
        generate_picks(control, SIGNAL_DATE)
        for settings in (shadow, control):
            self._seed_review_day(settings)
            review_output(settings, TRADE_DATE)

        self.assertEqual(self._bucketed_evidence(shadow), self._bucketed_evidence(control))
        self.assertTrue(self._bucketed_evidence(shadow)[2])

    def test_model_change_starts_an_independent_pilot(self) -> None:
        settings_a = self._settings("models")
        settings_b = replace(settings_a, llm_model=MODEL_B)
        self._seed(settings_a)
        runner_a = FakeRunner("ok")
        runner_b = FakeRunner("invalid")

        self._publish(settings_a, runner=runner_a)
        _, shadow_b = self._publish(settings_b, runner=runner_b)

        self.assertEqual(len(runner_b.calls), 1)
        self.assertEqual(shadow_b.outcome, "called")
        self.assertEqual(shadow_b.pilot_name, llm_pilot_name(MODEL_B, PROMPT_VERSION))
        self.assertEqual(self._llm_counts(settings_a)["runs"], 2)
        self.assertEqual(
            {row["strategy"] for row in self._llm_baskets(settings_a, MODEL_A)},
            {LLM_CONTROL_STRATEGY, LLM_RERANK_STRATEGY},
        )
        self.assertEqual({row["strategy"] for row in self._llm_baskets(settings_a, MODEL_B)}, {LLM_CONTROL_STRATEGY})

        self._seed_review_day(settings_a)
        review_output(settings_a, TRADE_DATE)

        report_a = json.loads(llm_shadow_pilot_output(settings_a, SIGNAL_DATE))
        report_b = json.loads(llm_shadow_pilot_output(settings_b, SIGNAL_DATE))
        self.assertEqual(report_a["pilot_name"], llm_pilot_name(MODEL_A, PROMPT_VERSION))
        self.assertEqual(report_b["pilot_name"], llm_pilot_name(MODEL_B, PROMPT_VERSION))
        self.assertEqual(report_a["run"]["status"], "ok")
        self.assertEqual(report_b["run"]["status"], "invalid")
        self.assertEqual(report_a["evidence"]["sessions"], 1)
        self.assertEqual(report_a["evidence"]["unpaired_sessions"], 0)
        self.assertEqual(report_b["evidence"]["sessions"], 0)
        self.assertEqual(report_b["evidence"]["unpaired_sessions"], 1)


class LlmShadowOutputTests(LlmShadowPilotTestCase):
    def _seed_history(self, settings: Settings, pilot_name: str) -> None:
        with connect(settings) as conn:
            conn.execute(
                """
                INSERT INTO strategy_pilot_state (
                    pilot_name, status, started_signal_date, momentum_weight, volume_weight, decision_reason
                ) VALUES (?, 'active', '2026-11-16', 0.6, 0.4, 'shadow_pilot')
                """,
                (pilot_name,),
            )
            sessions = [
                # (snapshot, signal_date, strategy, family, avg_return, is_complete)
                (90, "2026-11-13", "quant", "quant", 0.50, 1),  # before the start: ignored
                (90, "2026-11-13", "llm_rerank", "llm", -0.50, 1),
                (101, "2026-11-16", "quant", "quant", 0.01, 1),
                (101, "2026-11-16", "llm_rerank", "llm", 0.03, 1),
                (102, "2026-11-17", "quant", "quant", 0.02, 1),
                (102, "2026-11-17", "llm_rerank", "llm", -0.01, 1),
                (103, "2026-11-18", "quant", "quant", 0.05, 1),
                (103, "2026-11-18", "llm_rerank", "llm", 0.07, 0),
                (104, "2026-11-19", "quant", "quant", 0.04, 1),
            ]
            conn.executemany(
                """
                INSERT INTO strategy_pilot_sessions (
                    pilot_name, signal_snapshot_id, signal_date, review_date, strategy,
                    pick_count, evaluated_count, wins, avg_return, is_complete, strategy_family
                ) VALUES (?, ?, ?, ?, ?, 3, 3, 0, ?, ?, ?)
                """,
                [
                    (pilot_name, snapshot, signal_date, signal_date, strategy, avg_return, complete, family)
                    for snapshot, signal_date, strategy, family, avg_return, complete in sessions
                ],
            )

    def test_cumulative_evidence_over_complete_paired_sessions(self) -> None:
        settings = self._settings("history")
        self._seed(settings)
        pilot_name = llm_pilot_name(MODEL_A, PROMPT_VERSION)
        self._seed_history(settings, pilot_name)

        report = json.loads(llm_shadow_pilot_output(settings, SIGNAL_DATE))

        evidence = report["evidence"]
        self.assertEqual(evidence["started_signal_date"], "2026-11-16")
        self.assertEqual(evidence["sessions"], 2)
        self.assertEqual(evidence["llm_session_wins"], 1)
        self.assertAlmostEqual(evidence["quant_compounded_return"], 1.01 * 1.02 - 1.0, places=6)
        self.assertAlmostEqual(evidence["llm_compounded_return"], 1.03 * 0.99 - 1.0, places=6)
        self.assertAlmostEqual(evidence["compounded_edge"], (1.03 * 0.99) - (1.01 * 1.02), places=6)
        self.assertEqual(evidence["incomplete_sessions"], 1)
        self.assertEqual(evidence["unpaired_sessions"], 1)
        self.assertEqual(report["pilot_name"], pilot_name)
        self.assertEqual(report["model_id"], MODEL_A)
        self.assertEqual(report["prompt_version"], PROMPT_VERSION)
        self.assertEqual(report["run"]["status"], "skipped")
        self.assertEqual(report["run"]["skip_reason"], "not_run")

    def test_report_shows_the_stored_run_without_reasoning_text(self) -> None:
        settings = self._settings("report")
        self._seed(settings)
        _, llm_shadow = self._publish(settings, runner=FakeRunner("ok"))

        text = llm_shadow_pilot_output(settings, SIGNAL_DATE, llm_shadow=llm_shadow)
        report = json.loads(text)

        run = report["run"]
        self.assertEqual(run["status"], "ok")
        self.assertFalse(run["reused"])
        self.assertEqual([pick["rank"] for pick in run["picks"]], list(range(1, len(run["picks"]) + 1)))
        self.assertEqual(set(run["picks"][0]), {"ticker", "rank"})
        self.assertEqual(run["prompt_tokens"], 900)
        self.assertEqual(run["completion_tokens"], 120)
        self.assertEqual(run["cost_usd"], 0.0015)
        self.assertEqual(run["latency_ms"], 2100)
        self.assertEqual(run["finish_reason"], "stop")
        self.assertIsNone(run["error_message"])
        self.assertNotIn("PRIVATE REASONING TEXT", text)
        self.assertNotIn("rationale", text)
        self.assertEqual(report["evidence"]["sessions"], 0)

    def test_evaluation_skips_unpaired_and_incomplete_sessions(self) -> None:
        evaluation = evaluate_llm_shadow_sessions(
            [
                {"signal_snapshot_id": 1, "signal_date": "2026-11-16", "strategy": "quant", "avg_return": 0.01, "is_complete": 1},
                {"signal_snapshot_id": 1, "signal_date": "2026-11-16", "strategy": "llm_rerank", "avg_return": 0.01, "is_complete": 1},
            ]
        )
        self.assertEqual(evaluation.sessions, 1)
        self.assertEqual(evaluation.llm_session_wins, 0)  # a tie is not a win
        self.assertEqual(evaluation.compounded_edge, 0.0)


class CliLlmShadowRoutineTests(LlmShadowPilotTestCase):
    def _run_routine(self, settings: Settings, llm_shadow_factory) -> str:
        with (
            patch("stock_expert.cli.get_settings", return_value=settings),
            patch("stock_expert.cli.check_review_evidence"),
            patch("stock_expert.cli.import_daily_csv_command", return_value=json.dumps({"ok": True})),
            patch("stock_expert.cli.daily_summary", return_value="daily"),
            patch("stock_expert.cli.market_context_output", return_value="market"),
            patch("stock_expert.cli.review_output", return_value="review"),
            patch("stock_expert.cli.bucketed_strategy_comparison_output", return_value="bucketed"),
            patch("stock_expert.cli.downside_risk_output", return_value="downside"),
            patch("stock_expert.cli.LlmShadowRun", side_effect=llm_shadow_factory),
            patch("stock_expert.services.run_rerank", side_effect=AssertionError("network")),
            patch("sys.argv", ["stocks", "routine", "--date", SIGNAL_DATE.isoformat()]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()),
        ):
            exit_code = cli.main()
        self.assertEqual(exit_code, 0)
        return stdout.getvalue()

    def _shadow_section(self, output: str) -> dict[str, object]:
        section = output.split("LLM Shadow Pilot:\n", 1)[1].split("\n\nDownside Risk Diagnostic:", 1)[0]
        return json.loads(section)

    def test_routine_runs_the_arm_and_prints_the_section(self) -> None:
        settings = self._settings("cli_ok")
        self._seed(settings)
        runner = FakeRunner("ok")

        output = self._run_routine(settings, lambda: LlmShadowRun(today=SIGNAL_DATE, runner=runner))

        self.assertEqual(len(runner.calls), 1)
        report = self._shadow_section(output)
        self.assertEqual(report["run"]["status"], "ok")
        self.assertNotIn("PRIVATE REASONING TEXT", output)
        self.assertEqual(self._llm_counts(settings)["runs"], 1)

    def test_routine_reports_a_skip_reason_with_nothing_stored(self) -> None:
        settings = self._settings("cli_hist")
        self._seed(settings)
        runner = FakeRunner("ok")

        output = self._run_routine(settings, lambda: LlmShadowRun(today=date(2026, 12, 6), runner=runner))

        self.assertEqual(runner.calls, [])
        report = self._shadow_section(output)
        self.assertEqual(report["run"], {"status": "skipped", "skip_reason": "historical_signal_date"})
        self._no_llm_rows(settings)


class UniverseBenchmarkReviewTransactionTests(LlmShadowPilotTestCase):
    """Issue #42: the universe benchmark rides in the review transaction that
    also writes the LLM shadow pilot sessions."""

    def _counts(self, settings: Settings) -> dict[str, int]:
        with connect(settings) as conn:
            return {
                "reviews": int(conn.execute("SELECT COUNT(*) FROM review_runs").fetchone()[0]),
                "benchmarks": int(conn.execute("SELECT COUNT(*) FROM review_universe_benchmarks").fetchone()[0]),
                "sessions": int(conn.execute("SELECT COUNT(*) FROM strategy_pilot_sessions").fetchone()[0]),
            }

    def test_review_with_llm_baskets_stores_benchmark_with_llm_sessions(self) -> None:
        settings = self._settings("benchmark_ok")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        returns = self._seed_review_day(settings)
        picks_before = self._persisted_picks(settings)

        review_output(settings, TRADE_DATE)

        with connect(settings) as conn:
            benchmark = dict(conn.execute("SELECT * FROM review_universe_benchmarks").fetchone())
            review = dict(conn.execute("SELECT id FROM review_runs").fetchone())
            llm_sessions = int(
                conn.execute(
                    "SELECT COUNT(*) FROM strategy_pilot_sessions WHERE pilot_name LIKE 'llm-rerank:%'"
                ).fetchone()[0]
            )
        values = sorted(returns.values())
        self.assertEqual(benchmark["review_run_id"], review["id"])
        self.assertEqual(benchmark["review_date"], TRADE_DATE.isoformat())
        self.assertEqual(benchmark["universe_size"], 8)
        self.assertAlmostEqual(benchmark["mean_return"], sum(values) / len(values), places=6)
        self.assertAlmostEqual(benchmark["median_return"], (values[3] + values[4]) / 2, places=6)
        self.assertEqual(benchmark["review_snapshot_id"], get_latest_snapshot_id(settings, TRADE_DATE))
        self.assertEqual(llm_sessions, 2)
        # Picks and baskets are untouched by the benchmark.
        self.assertEqual(self._persisted_picks(settings), picks_before)

        # A rerun of the same review never rewrites the stored benchmark.
        review_output(settings, TRADE_DATE)
        with connect(settings) as conn:
            self.assertEqual(dict(conn.execute("SELECT * FROM review_universe_benchmarks").fetchone()), benchmark)

    def test_llm_session_failure_rolls_back_review_and_benchmark(self) -> None:
        settings = self._settings("benchmark_atomic")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self._seed_review_day(settings)
        before = self._counts(settings)

        with patch(
            "stock_expert.database._insert_llm_shadow_pilot_results_conn",
            side_effect=sqlite3.OperationalError("llm session write failed"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                review_output(settings, TRADE_DATE)
        self.assertEqual(self._counts(settings), before)
        self.assertEqual(before["benchmarks"], 0)

        review_output(settings, TRADE_DATE)
        after = self._counts(settings)
        self.assertEqual(after["reviews"], 1)
        self.assertEqual(after["benchmarks"], 1)
        self.assertGreater(after["sessions"], before["sessions"])

    def test_dry_run_review_writes_no_benchmark(self) -> None:
        settings = self._settings("benchmark_dry")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self._seed_review_day(settings)
        before = self._counts(settings)

        review_output(settings, TRADE_DATE, dry_run=True)

        self.assertEqual(self._counts(settings), before)


if __name__ == "__main__":
    unittest.main()
