from __future__ import annotations

import http.client
import json
import unittest
import urllib.error

from stock_expert.openrouter import (
    DEFAULT_SEED,
    MAX_RETRY_AFTER_SECONDS,
    OPENROUTER_CHAT_COMPLETIONS_URL,
    _read_bounded,
    call_chat_completion,
    json_schema_response_format,
)

API_KEY = "sk-or-v1-test-secret-key-0123456789"
MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "{}"}]
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


def success_body(content: str = '{"picks": [], "reasoning": "r"}') -> str:
    return json.dumps(
        {
            "id": "gen-1",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": content,
                        "reasoning": "thinking about volume",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 321, "completion_tokens": 45, "cost": 0.0012},
        }
    )


class FakeTransport:
    """Replays scripted responses; an Exception entry is raised instead."""

    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "body": json.loads(body), "timeout": timeout})
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class FakeClock:
    """Each read advances 0.25s; ``advance`` simulates sleeping."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        self.now += 0.25
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def call(
    transport,
    *,
    api_key=API_KEY,
    model="vendor/model:free",
    max_attempts=3,
    sleeps=None,
    deadline=None,
    timeout=60.0,
    clock=None,
):
    sleeps = [] if sleeps is None else sleeps
    clock = clock or FakeClock()

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    return call_chat_completion(
        api_key,
        model,
        MESSAGES,
        json_schema_response_format("rerank_picks", SCHEMA),
        max_tokens=4000,
        timeout=timeout,
        max_attempts=max_attempts,
        deadline=deadline,
        transport=transport,
        sleep=sleep,
        clock=clock,
    )


class CallChatCompletionTests(unittest.TestCase):
    def test_success_parses_content_usage_cost_and_reasoning(self) -> None:
        transport = FakeTransport([(200, {}, success_body())])
        result = call(transport)

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.content, '{"picks": [], "reasoning": "r"}')
        self.assertEqual(result.reasoning_text, "thinking about volume")
        self.assertEqual(result.prompt_tokens, 321)
        self.assertEqual(result.completion_tokens, 45)
        self.assertAlmostEqual(result.cost_usd, 0.0012)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.latency_ms, 250)
        self.assertIsNone(result.error_message)
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual(result.raw_response, success_body())

    def test_request_body_headers_and_params(self) -> None:
        transport = FakeTransport([(200, {}, success_body())])
        result = call(transport)

        sent = transport.calls[0]
        self.assertEqual(sent["url"], OPENROUTER_CHAT_COMPLETIONS_URL)
        self.assertEqual(sent["timeout"], 60.0)
        self.assertEqual(sent["headers"]["Authorization"], f"Bearer {API_KEY}")
        self.assertEqual(sent["headers"]["Content-Type"], "application/json")
        self.assertEqual(sent["headers"]["X-OpenRouter-Title"], "stock-expert")
        body = sent["body"]
        self.assertEqual(body["model"], "vendor/model:free")
        self.assertEqual(body["messages"], MESSAGES)
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["seed"], DEFAULT_SEED)
        self.assertEqual(body["max_tokens"], 4000)
        self.assertEqual(body["reasoning"], {})
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
        self.assertEqual(body["response_format"]["json_schema"]["schema"], SCHEMA)
        self.assertNotIn("plugins", body)
        self.assertNotIn("web_search_options", body)
        self.assertFalse(body["model"].endswith(":online"))

        self.assertNotIn("messages", result.request_params)
        self.assertEqual(
            result.request_params,
            {key: value for key, value in body.items() if key != "messages"},
        )

    def test_429_with_retry_after_then_success(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            [
                (429, {"retry-after": "7"}, '{"error": {"message": "rate limited"}}'),
                (200, {}, success_body()),
            ]
        )
        result = call(transport, sleeps=sleeps)

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(sleeps, [7.0])
        self.assertEqual(len(transport.calls), 2)

    def test_retry_after_is_capped_and_missing_header_uses_backoff(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            [
                (503, {"Retry-After": "9999"}, "unavailable"),
                (502, {}, "bad gateway"),
                (200, {}, success_body()),
            ]
        )
        result = call(transport, sleeps=sleeps)

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.attempts, 3)
        self.assertEqual(sleeps, [MAX_RETRY_AFTER_SECONDS, 4.0])

    def test_500_is_not_retried(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport([(500, {}, "internal error"), (200, {}, success_body())])
        result = call(transport, sleeps=sleeps)

        self.assertEqual(result.status, "error")
        self.assertEqual(result.attempts, 1)
        self.assertIn("HTTP 500", result.error_message)
        self.assertEqual(result.raw_response, "internal error")
        self.assertEqual(sleeps, [])
        self.assertEqual(len(transport.calls), 1)

    def test_other_4xx_is_not_retried(self) -> None:
        transport = FakeTransport([(401, {}, '{"error": "bad key"}')])
        result = call(transport)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.attempts, 1)
        self.assertIn("HTTP 401", result.error_message)

    def test_network_errors_exhaust_attempts(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            [
                urllib.error.URLError("unreachable"),
                TimeoutError("timed out"),
                urllib.error.URLError("unreachable"),
            ]
        )
        result = call(transport, sleeps=sleeps)

        self.assertEqual(result.status, "error")
        self.assertEqual(result.attempts, 3)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(sleeps, [2.0, 4.0])
        self.assertIn("gave up after 3 attempt(s)", result.error_message)
        self.assertIsNone(result.content)

    def test_missing_key_returns_error_without_network(self) -> None:
        for key in (None, ""):
            transport = FakeTransport([])
            result = call(transport, api_key=key)
            self.assertEqual(result.status, "error")
            self.assertIn("OPENROUTER_API_KEY", result.error_message)
            self.assertEqual(result.attempts, 0)
            self.assertEqual(transport.calls, [])

    def test_online_model_is_rejected_without_network(self) -> None:
        for model in ("vendor/model:online", "vendor/model:ONLINE", "vendor/model:online:free"):
            transport = FakeTransport([])
            result = call(transport, model=model)
            self.assertEqual(result.status, "error")
            self.assertIn(":online", result.error_message)
            self.assertEqual(transport.calls, [])

    def test_incomplete_read_is_retried_as_network_error(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            [http.client.IncompleteRead(b"partial"), (200, {}, success_body())]
        )
        result = call(transport, sleeps=sleeps)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(sleeps, [2.0])

    def test_unexpected_transport_exception_returns_error_without_retry(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport([RuntimeError(f"boom {API_KEY}"), (200, {}, success_body())])
        result = call(transport, sleeps=sleeps)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.attempts, 1)
        self.assertIn("RuntimeError", result.error_message)
        self.assertNotIn(API_KEY, result.error_message)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(sleeps, [])

    def test_failing_sleep_or_clock_never_raises(self) -> None:
        def broken_clock() -> float:
            raise RuntimeError("clock broke")

        result = call_chat_completion(
            API_KEY,
            "vendor/model:free",
            MESSAGES,
            json_schema_response_format("rerank_picks", SCHEMA),
            max_tokens=10,
            timeout=5.0,
            max_attempts=1,
            transport=FakeTransport([]),
            clock=broken_clock,
        )
        self.assertEqual(result.status, "error")
        self.assertIn("unexpected client error", result.error_message)

    def test_deadline_caps_attempt_timeout_and_skips_sleep_past_deadline(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            [
                (429, {"Retry-After": "3"}, "slow down"),
                (503, {"Retry-After": "30"}, "unavailable"),
                (200, {}, success_body()),
            ]
        )
        result = call(transport, sleeps=sleeps, deadline=10.0, timeout=60.0)

        self.assertEqual(result.status, "error")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(sleeps, [3.0])
        self.assertEqual(len(transport.calls), 2)
        self.assertLessEqual(transport.calls[0]["timeout"], 10.0)
        self.assertLess(transport.calls[1]["timeout"], transport.calls[0]["timeout"])
        self.assertIn("deadline", result.error_message)

    def test_deadline_reached_before_next_attempt(self) -> None:
        clock = FakeClock()
        sleeps: list[float] = []

        def slow_transport(url, headers, body, timeout):
            clock.advance(timeout)
            raise TimeoutError("timed out")

        result = call(slow_transport, sleeps=sleeps, deadline=5.0, timeout=60.0, clock=clock)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.attempts, 1)
        self.assertEqual(sleeps, [])
        self.assertIn("deadline", result.error_message)

    def test_success_received_after_deadline_is_error(self) -> None:
        clock = FakeClock()

        def trickling_transport(url, headers, body, timeout):
            clock.advance(timeout + 1.0)  # ignored its timeout while reading the body
            return 200, {}, success_body()

        result = call(trickling_transport, deadline=5.0, timeout=60.0, clock=clock)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.attempts, 1)
        self.assertIn("while receiving the response", result.error_message)

    def test_bounded_read_stops_slow_chunked_body(self) -> None:
        now = [0.0]

        def clock() -> float:
            return now[0]

        class SlowStream:
            def read1(self, size: int) -> bytes:
                now[0] += 0.03  # a chunk every 30 ms, never idle long enough to trip the socket timeout
                return b"x"

        with self.assertRaises(TimeoutError):
            _read_bounded(SlowStream(), ends_at=0.1, clock=clock)

        class FastStream:
            def __init__(self) -> None:
                self.parts = [b"ab", b"cd", b""]

            def read1(self, size: int) -> bytes:
                return self.parts.pop(0)

        self.assertEqual(_read_bounded(FastStream(), ends_at=10.0, clock=clock), b"abcd")

    def test_attempts_and_timeout_are_clamped(self) -> None:
        transport = FakeTransport([urllib.error.URLError("down")] * 9)
        result = call(transport, max_attempts=9, timeout=999.0)
        self.assertEqual(result.attempts, 5)
        self.assertEqual(len(transport.calls), 5)
        self.assertEqual(transport.calls[0]["timeout"], 300.0)

    def test_deadline_is_clamped_for_directly_constructed_settings(self) -> None:
        clock = FakeClock()

        def slow_transport(url, headers, body, timeout):
            clock.advance(timeout)
            raise TimeoutError("timed out")

        result = call(slow_transport, max_attempts=5, deadline=10_000.0, timeout=999.0, clock=clock)
        self.assertEqual(result.status, "error")
        # 300 s first attempt, then the clamped 420 s deadline leaves ~120 s minus the backoff.
        self.assertEqual(result.attempts, 2)
        self.assertIn("deadline of 420s", result.error_message)
        self.assertLessEqual(clock.now - 100.0, 420.0 + 1.0)

    def test_deadline_within_cap_is_unchanged(self) -> None:
        clock = FakeClock()

        def slow_transport(url, headers, body, timeout):
            clock.advance(timeout)
            raise TimeoutError("timed out")

        result = call(slow_transport, deadline=50.0, timeout=999.0, clock=clock)
        self.assertEqual(result.status, "error")
        self.assertIn("deadline of 50s", result.error_message)

    def test_provider_error_in_200_body_is_error(self) -> None:
        transport = FakeTransport([(200, {}, '{"error": {"code": 400, "message": "nope"}}')])
        result = call(transport)
        self.assertEqual(result.status, "error")
        self.assertIn("provider error", result.error_message)

    def test_api_key_never_appears_in_result(self) -> None:
        echoed = f"invalid key {API_KEY} (Authorization: Bearer {API_KEY})"
        cases = [
            [(401, {}, echoed)],
            [urllib.error.URLError(f"proxy said {API_KEY}")] * 3,
            [(200, {}, success_body(content=f'{{"echo": "{API_KEY}"}}'))],
        ]
        for responses in cases:
            result = call(FakeTransport(responses))
            text = repr(result) + json.dumps(result.request_params) + str(result.error_message)
            text += str(result.raw_response) + str(result.content) + str(result.reasoning_text)
            self.assertNotIn(API_KEY, text)
            self.assertNotIn("test-secret-key", text)


if __name__ == "__main__":
    unittest.main()
