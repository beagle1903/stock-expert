from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import unittest
import unittest.mock
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from stock_expert.config import Settings
from stock_expert.database import (
    _insert_llm_strategy_run_conn,
    connect,
    create_snapshot_run,
    get_llm_strategy_run,
    init_db,
)
from stock_expert.llm_strategy import (
    PROMPT_VERSION,
    build_rerank_prompt,
    prompt_hash,
    response_schema,
    run_rerank,
    validate_rerank_response,
)
from stock_expert.models import PickRow

API_KEY = "sk-or-v1-llm-strategy-secret-9876543210"
SIGNAL_DATE = date(2026, 4, 20)
TRADE_DATE = date(2026, 4, 21)


def pick(ticker: str, score: float, **overrides: object) -> PickRow:
    row = PickRow(
        date=SIGNAL_DATE,
        ticker=ticker,
        score=score,
        momentum=0.61234567,
        volume=0.4,
        risk="medium",
        technical=0.04,
        fundamental=0.01,
        quality=0.02,
        setup_penalty=-0.0,
        ma_trend=0.75,
        liquidity=1.0,
    )
    return replace(row, **overrides)


# prompt_hash of one fixed input per PROMPT_VERSION. Stored evidence is grouped by
# version, so never edit an entry: a prompt change needs a new version and entry.
PINNED_PROMPT_HASHES = {
    "rerank-v1": "773e7874c199cda0c446b740078ff28038cabdb2735ca69321ca0ac0925336c2",
}

CANDIDATES = [pick("AAA", 0.9), pick("BBB", 0.8), pick("CCC", 0.7), pick("DDD", 0.6)]
TICKERS = ["AAA", "BBB", "CCC", "DDD"]


def answer(picks: list[dict], reasoning: str = "volume leaders") -> str:
    return json.dumps({"picks": picks, "reasoning": reasoning})


def chat_body(content: str) -> str:
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"content": content, "reasoning": "model chain of thought"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 900, "completion_tokens": 120, "cost": 0},
        }
    )


class FakeTransport:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, url, headers, body, timeout):
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


GOOD_PICKS = [
    {"ticker": "ccc", "rank": 2, "rationale": "trend"},
    {"ticker": "AAA", "rank": 1, "rationale": "volume spike"},
]


class PromptTests(unittest.TestCase):
    def test_prompt_contains_rules_and_point_in_time_features(self) -> None:
        messages = build_rerank_prompt(CANDIDATES, 2, SIGNAL_DATE, TRADE_DATE)

        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        system = messages[0]["content"]
        self.assertIn("exactly 2 distinct tickers", system)
        self.assertIn("Do not use web search", system)
        self.assertIn("buy at the open and sell at the close", system)
        payload = json.loads(messages[1]["content"])
        self.assertEqual(payload["signal_date"], "2026-04-20")
        self.assertEqual(payload["target_trade_date"], "2026-04-21")
        self.assertEqual(payload["basket_size"], 2)
        self.assertEqual([c["ticker"] for c in payload["candidates"]], TICKERS)
        self.assertEqual([c["quant_rank"] for c in payload["candidates"]], [1, 2, 3, 4])
        first = payload["candidates"][0]
        self.assertEqual(first["momentum"], 0.6123)
        self.assertEqual(first["setup_penalty"], 0.0)
        self.assertEqual(first["risk"], "medium")
        self.assertNotIn("selection_bucket", first)
        self.assertNotIn("horizon", first)

    def test_hash_is_stable_and_changes_with_candidates(self) -> None:
        schema = response_schema(2)
        first = prompt_hash(build_rerank_prompt(CANDIDATES, 2, SIGNAL_DATE, TRADE_DATE), schema)
        again = prompt_hash(build_rerank_prompt(list(CANDIDATES), 2, SIGNAL_DATE, TRADE_DATE), schema)
        self.assertEqual(first, again)
        self.assertRegex(first, r"^[0-9a-f]{64}$")

        changed_value = [replace(CANDIDATES[0], volume=0.41), *CANDIDATES[1:]]
        reordered = [CANDIDATES[1], CANDIDATES[0], *CANDIDATES[2:]]
        for variant in (changed_value, reordered, CANDIDATES[:3]):
            self.assertNotEqual(
                prompt_hash(build_rerank_prompt(variant, 2, SIGNAL_DATE, TRADE_DATE), schema),
                first,
            )
        self.assertNotEqual(
            prompt_hash(build_rerank_prompt(CANDIDATES, 3, SIGNAL_DATE, TRADE_DATE), response_schema(3)),
            first,
        )

    def test_prompt_change_needs_a_new_prompt_version(self) -> None:
        shared = {
            "momentum": 0.61234567, "volume": 0.4, "risk": "medium", "technical": 0.04, "fundamental": 0.01,
            "quality": None, "setup_penalty": -0.0, "ma_trend": 0.75, "liquidity": 1.0,
        }
        candidates = [{"ticker": "AAA", "score": 0.9, **shared}, {"ticker": "BBB", "score": 0.8, **shared}]
        current = prompt_hash(
            build_rerank_prompt(candidates, 2, date(2026, 4, 20), date(2026, 4, 21)), response_schema(2)
        )

        self.assertIn(
            PROMPT_VERSION, PINNED_PROMPT_HASHES, f"add the new PROMPT_VERSION with its prompt hash {current}"
        )
        self.assertEqual(
            current,
            PINNED_PROMPT_HASHES[PROMPT_VERSION],
            "the prompt or response schema changed: bump PROMPT_VERSION and add a new entry, "
            "do not edit the existing one",
        )

    def test_schema_is_strict(self) -> None:
        schema = response_schema(3)
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["required"], ["picks", "reasoning"])
        items = schema["properties"]["picks"]
        self.assertEqual((items["minItems"], items["maxItems"]), (3, 3))
        self.assertFalse(items["items"]["additionalProperties"])
        self.assertEqual(items["items"]["required"], ["ticker", "rank", "rationale"])

    def test_bad_inputs_raise(self) -> None:
        with self.assertRaises(ValueError):
            build_rerank_prompt(CANDIDATES, 5, SIGNAL_DATE, TRADE_DATE)
        with self.assertRaises(ValueError):
            build_rerank_prompt(CANDIDATES, 0, SIGNAL_DATE, TRADE_DATE)
        with self.assertRaises(ValueError):
            build_rerank_prompt([CANDIDATES[0], CANDIDATES[0]], 1, SIGNAL_DATE, TRADE_DATE)
        with self.assertRaises(ValueError):
            build_rerank_prompt([pick("AAA", float("nan"))], 1, SIGNAL_DATE, TRADE_DATE)
        for trade_date in (SIGNAL_DATE, date(2026, 4, 17)):
            with self.assertRaisesRegex(ValueError, "forward-only"):
                build_rerank_prompt(CANDIDATES, 2, SIGNAL_DATE, trade_date)


class ValidatorTests(unittest.TestCase):
    def test_ok_orders_by_rank_and_normalizes_tickers(self) -> None:
        status, picks, reasoning, error = validate_rerank_response(answer(GOOD_PICKS), TICKERS, 2)
        self.assertEqual(status, "ok")
        self.assertIsNone(error)
        self.assertEqual(reasoning, "volume leaders")
        self.assertEqual(
            picks,
            [
                {"ticker": "AAA", "rank": 1, "rationale": "volume spike"},
                {"ticker": "CCC", "rank": 2, "rationale": "trend"},
            ],
        )

    def test_code_fenced_json_is_accepted(self) -> None:
        status, _, _, _ = validate_rerank_response(f"```json\n{answer(GOOD_PICKS)}\n```", TICKERS, 2)
        self.assertEqual(status, "ok")

    def test_invalid_cases(self) -> None:
        cases = {
            "wrong count": answer(GOOD_PICKS[:1]),
            "unknown ticker": answer([GOOD_PICKS[1], {"ticker": "ZZZ", "rank": 2, "rationale": "x"}]),
            "duplicate ticker": answer([GOOD_PICKS[1], {"ticker": "aaa", "rank": 2, "rationale": "x"}]),
            "duplicate rank": answer([GOOD_PICKS[1], {"ticker": "BBB", "rank": 1, "rationale": "x"}]),
            "rank out of range": answer([GOOD_PICKS[1], {"ticker": "BBB", "rank": 3, "rationale": "x"}]),
            "bool rank": answer([GOOD_PICKS[1], {"ticker": "BBB", "rank": True, "rationale": "x"}]),
            "missing rationale": answer([GOOD_PICKS[1], {"ticker": "BBB", "rank": 2}]),
            "extra key": json.dumps({"picks": GOOD_PICKS, "reasoning": "r", "extra": 1}),
            "missing reasoning": json.dumps({"picks": GOOD_PICKS}),
            "non json": "I pick AAA and CCC",
            "empty": "",
            "array": json.dumps(GOOD_PICKS),
        }
        for label, content in cases.items():
            with self.subTest(label):
                status, picks, reasoning, error = validate_rerank_response(content, TICKERS, 2)
                self.assertEqual(status, "invalid")
                self.assertIsNone(picks)
                self.assertIsNone(reasoning)
                self.assertTrue(error)
        self.assertEqual(validate_rerank_response(None, TICKERS, 2)[0], "invalid")


class RunRerankTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"llm_strategy_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
            llm_model="vendor/model:free",
            llm_max_attempts=1,
            openrouter_api_key=API_KEY,
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def _run(self, transport, settings=None, snapshot_id=1):
        return run_rerank(
            settings or self.settings,
            CANDIDATES,
            2,
            snapshot_id,
            SIGNAL_DATE,
            TRADE_DATE,
            pilot_name="llm-shadow-v1",
            transport=transport,
        )

    def test_ok_record_inserts_through_publication_helper(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, SIGNAL_DATE, "daily_csv", "data")
        record = self._run(FakeTransport([(200, {}, chat_body(answer(GOOD_PICKS)))]), snapshot_id=snapshot_id)

        self.assertEqual(record.status, "ok")
        self.assertEqual(record.prompt_version, PROMPT_VERSION)
        self.assertEqual(record.model_id, "vendor/model:free")
        self.assertEqual(record.candidate_tickers, TICKERS)
        self.assertEqual([p["ticker"] for p in record.parsed_picks], ["AAA", "CCC"])
        self.assertEqual(
            record.reasoning_text,
            "## Answer reasoning\nvolume leaders\n\n## Model reasoning\nmodel chain of thought",
        )
        self.assertEqual((record.prompt_tokens, record.completion_tokens, record.cost_usd), (900, 120, 0.0))
        self.assertEqual(record.request_params["temperature"], 0)
        client = record.request_params["client"]
        self.assertEqual(client["attempts"], 1)
        self.assertEqual(client["finish_reason"], "stop")
        self.assertEqual(client["deadline_seconds"], 360.0)
        stored_messages = record.request_params["messages"]
        self.assertEqual(stored_messages, build_rerank_prompt(CANDIDATES, 2, SIGNAL_DATE, TRADE_DATE))
        self.assertEqual(datetime.fromisoformat(record.created_at).utcoffset().total_seconds(), 0)
        expected_hash = prompt_hash(build_rerank_prompt(CANDIDATES, 2, SIGNAL_DATE, TRADE_DATE), response_schema(2))
        self.assertEqual(record.prompt_hash, expected_hash)

        with connect(self.settings) as conn:
            run_id = _insert_llm_strategy_run_conn(conn, record)
        stored = get_llm_strategy_run(self.settings, snapshot_id, "vendor/model:free", PROMPT_VERSION)
        assert stored is not None
        self.assertEqual(stored["id"], run_id)
        self.assertEqual(stored["status"], "ok")
        self.assertEqual(stored["parsed_picks"], record.parsed_picks)
        self.assertEqual(stored["pilot_name"], "llm-shadow-v1")
        # The immutable row alone is enough to re-check the prompt hash.
        stored_params = stored["request_params"]
        rechecked = hashlib.sha256(
            json.dumps(
                {
                    "messages": stored_params["messages"],
                    "response_schema": stored_params["response_format"]["json_schema"]["schema"],
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(rechecked, stored["prompt_hash"])
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            dump = "\n".join(conn.iterdump())
        self.assertNotIn(API_KEY, dump)

    def test_invalid_and_error_records_are_insertable(self) -> None:
        init_db(self.settings)
        invalid = self._run(FakeTransport([(200, {}, chat_body("not json"))]))
        self.assertEqual(invalid.status, "invalid")
        self.assertIsNone(invalid.parsed_picks)
        self.assertIn("not JSON", invalid.error_message)
        self.assertEqual(invalid.reasoning_text, "## Model reasoning\nmodel chain of thought")

        transport = FakeTransport([])
        missing_key = self._run(transport, settings=replace(self.settings, openrouter_api_key=None))
        self.assertEqual(missing_key.status, "error")
        self.assertEqual(transport.calls, 0)
        self.assertIsNone(missing_key.raw_response)

        failed = self._run(FakeTransport([(500, {}, f"boom {API_KEY}")]))
        self.assertEqual(failed.status, "error")
        self.assertNotIn(API_KEY, repr(failed))

        for snapshot_id, record in enumerate((invalid, missing_key, failed), start=1):
            snapshot = create_snapshot_run(self.settings, SIGNAL_DATE, "daily_csv", f"data{snapshot_id}")
            with connect(self.settings) as conn:
                _insert_llm_strategy_run_conn(conn, replace(record, signal_snapshot_id=snapshot))

    def test_runtime_failures_still_return_records(self) -> None:
        crashed = self._run(FakeTransport([RuntimeError(f"socket exploded {API_KEY}")]))
        self.assertEqual(crashed.status, "error")
        self.assertIn("RuntimeError", crashed.error_message)
        self.assertNotIn(API_KEY, repr(crashed))
        self.assertIsNone(crashed.request_params["client"]["finish_reason"])

        with unittest.mock.patch(
            "stock_expert.llm_strategy.call_chat_completion", side_effect=RuntimeError("client bug")
        ):
            record = self._run(FakeTransport([]))
        self.assertEqual(record.status, "error")
        self.assertIn("client bug", record.error_message)
        self.assertIn("messages", record.request_params)

        init_db(self.settings)
        for index, item in enumerate((crashed, record), start=1):
            snapshot = create_snapshot_run(self.settings, SIGNAL_DATE, "daily_csv", f"crash{index}")
            with connect(self.settings) as conn:
                _insert_llm_strategy_run_conn(conn, replace(item, signal_snapshot_id=snapshot))

    def test_settings_repr_hides_api_key(self) -> None:
        self.assertNotIn(API_KEY, repr(self.settings))


if __name__ == "__main__":
    unittest.main()
