"""Minimal OpenRouter chat-completions client (stdlib only, issue #66 step 2).

The client never raises for HTTP or network failures: it returns an
``OpenRouterResult`` with ``status="error"``. Retries happen inside one call, so
the caller can persist exactly one evidence row afterwards. The API key is only
placed in the Authorization header and is scrubbed from every returned string.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Mapping

from stock_expert.constants import MAX_LLM_DEADLINE_SECONDS, MAX_LLM_MAX_ATTEMPTS, MAX_LLM_TIMEOUT_SECONDS

OPENROUTER_CHAT_COMPLETIONS_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_APP_TITLE = "stock-expert"
DEFAULT_SEED = 66
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
MAX_RETRY_AFTER_SECONDS = 60.0
BACKOFF_BASE_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 30.0
_ERROR_BODY_SNIPPET_CHARS = 500
_REDACTED = "[REDACTED]"
_KEY_PATTERN = re.compile(r"sk-or-[A-Za-z0-9_\-]+")
_BEARER_PATTERN = re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-\.]+")

# (url, headers, body_bytes, timeout_seconds) -> (status_code, headers, body_text)
Transport = Callable[[str, Mapping[str, str], bytes, float], tuple[int, Mapping[str, str], str]]


@dataclass(frozen=True)
class OpenRouterResult:
    status: str  # "ok" | "error"
    request_params: dict = field(default_factory=dict)
    raw_response: str | None = None
    content: str | None = None
    reasoning_text: str | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: float | None = None
    latency_ms: int | None = None
    error_message: str | None = None
    attempts: int = 0


def json_schema_response_format(name: str, schema: dict) -> dict:
    """Wrap a JSON schema as an OpenRouter strict structured-output request."""
    return {
        "type": "json_schema",
        "json_schema": {"name": name, "strict": True, "schema": schema},
    }


def scrub_secret(text: str | None, api_key: str | None) -> str | None:
    """Remove the API key (and anything shaped like one) from ``text``."""
    if text is None:
        return None
    if api_key:
        text = text.replace(api_key, _REDACTED)
    text = _BEARER_PATTERN.sub(f"Bearer {_REDACTED}", text)
    return _KEY_PATTERN.sub(_REDACTED, text)


_READ_CHUNK_BYTES = 64 * 1024


def _read_bounded(stream, ends_at: float, clock: Callable[[], float] = time.monotonic) -> bytes:
    """Read ``stream`` to EOF, raising TimeoutError once ``ends_at`` passes.

    ``urlopen(timeout=...)`` only bounds socket inactivity, so a body delivered
    in slow chunks could otherwise outlive the attempt timeout and deadline.
    """
    chunks: list[bytes] = []
    while True:
        if clock() >= ends_at:
            raise TimeoutError("response body not received before the attempt timeout")
        chunk = stream.read1(_READ_CHUNK_BYTES) if hasattr(stream, "read1") else stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def urllib_transport(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, Mapping[str, str], str]:
    """Default transport. HTTP error statuses are returned, network errors raise.

    ``timeout`` bounds the whole attempt (connect plus reading the body), not
    only socket inactivity.
    """
    ends_at = time.monotonic() + timeout
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = _read_bounded(response, ends_at).decode("utf-8", errors="replace")
            return int(response.status), dict(response.headers.items()), text
    except urllib.error.HTTPError as exc:
        try:
            text = _read_bounded(exc, ends_at).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - body is best effort
            text = ""
        response_headers = dict(exc.headers.items()) if exc.headers is not None else {}
        return int(exc.code), response_headers, text


def _header(headers: Mapping[str, str], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return None


def _retry_delay(headers: Mapping[str, str], attempt: int) -> float:
    retry_after = _header(headers, "Retry-After")
    if retry_after is not None:
        try:
            seconds = float(retry_after.strip())
        except ValueError:
            seconds = None
        if seconds is not None and seconds >= 0 and seconds != float("inf"):
            return min(seconds, MAX_RETRY_AFTER_SECONDS)
    return min(BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _snippet(text: str) -> str:
    text = text.strip()
    if len(text) > _ERROR_BODY_SNIPPET_CHARS:
        return text[:_ERROR_BODY_SNIPPET_CHARS] + "..."
    return text


def call_chat_completion(
    api_key: str | None,
    model: str,
    messages: list[dict],
    response_format: dict,
    *,
    temperature: float = 0,
    seed: int = DEFAULT_SEED,
    max_tokens: int,
    timeout: float,
    max_attempts: int,
    deadline: float | None = None,
    transport: Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> OpenRouterResult:
    """POST one chat completion, retrying transient failures before returning.

    Never raises: every runtime failure becomes a scrubbed ``error`` result.
    ``deadline`` bounds the whole call (attempts plus sleeps) in seconds.
    """
    request_params = {
        "model": model,
        "temperature": temperature,
        "seed": seed,
        "max_tokens": max_tokens,
        "response_format": response_format,
        "reasoning": {},
    }
    try:
        return _call_chat_completion(
            api_key,
            model,
            messages,
            request_params,
            timeout=timeout,
            max_attempts=max_attempts,
            deadline=deadline,
            transport=transport,
            sleep=sleep,
            clock=clock,
        )
    except Exception as exc:  # noqa: BLE001 - the client contract is "never raises"
        return OpenRouterResult(
            status="error",
            request_params=request_params,
            error_message=scrub_secret(f"unexpected client error: {type(exc).__name__}: {exc}", api_key),
        )


def _call_chat_completion(
    api_key: str | None,
    model: str,
    messages: list[dict],
    request_params: dict,
    *,
    timeout: float,
    max_attempts: int,
    deadline: float | None,
    transport: Transport | None,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> OpenRouterResult:
    def error(message: str, *, attempts: int = 0, raw: str | None = None, latency: int | None = None) -> OpenRouterResult:
        return OpenRouterResult(
            status="error",
            request_params=request_params,
            raw_response=scrub_secret(raw, api_key),
            error_message=scrub_secret(message, api_key),
            attempts=attempts,
            latency_ms=latency,
        )

    if not model or not model.strip():
        return error("no LLM model configured")
    if ":online" in model.lower():
        return error(f"model {model!r} enables web search (':online'); the LLM arm must use only the provided data")
    if not api_key:
        return error("OPENROUTER_API_KEY is not configured; the LLM arm is unavailable")
    if max_attempts < 1:
        return error("max_attempts must be at least 1")
    if not timeout > 0:
        return error("timeout must be positive")
    # Defensive bounds for directly constructed settings; config already warns on these.
    max_attempts = min(max_attempts, MAX_LLM_MAX_ATTEMPTS)
    timeout = min(timeout, MAX_LLM_TIMEOUT_SECONDS)
    if deadline is not None:
        deadline = min(deadline, MAX_LLM_DEADLINE_SECONDS)

    send = transport or urllib_transport
    body = json.dumps({**request_params, "messages": messages}, sort_keys=True).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-OpenRouter-Title": OPENROUTER_APP_TITLE,
    }

    call_started = clock()

    def remaining() -> float | None:
        return None if deadline is None else deadline - (clock() - call_started)

    last_message = "no attempt made"
    last_raw: str | None = None
    last_latency: int | None = None
    attempts_made = 0
    for attempt in range(1, max_attempts + 1):
        left = remaining()
        if left is not None and left <= 0:
            last_message = f"deadline of {deadline:g}s reached before attempt {attempt}; last: {last_message}"
            break
        attempt_timeout = timeout if left is None else min(timeout, left)
        attempts_made = attempt
        started = clock()
        delay: float | None = None
        try:
            status_code, response_headers, text = send(
                OPENROUTER_CHAT_COMPLETIONS_URL, headers, body, attempt_timeout
            )
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            last_latency = int(round((clock() - started) * 1000))
            last_message = f"network error on attempt {attempt}: {type(exc).__name__}: {exc}"
            last_raw = None
            delay = _retry_delay({}, attempt)
        except Exception as exc:  # noqa: BLE001 - unexpected transport failure, not retried
            return error(
                f"unexpected transport error on attempt {attempt}: {type(exc).__name__}: {exc}",
                attempts=attempt,
                latency=int(round((clock() - started) * 1000)),
            )
        else:
            last_latency = int(round((clock() - started) * 1000))
            last_raw = text
            left = remaining()
            if left is not None and left <= 0:
                # A transport that ignored its timeout must not stretch the call past the deadline.
                return error(
                    f"deadline of {deadline:g}s passed while receiving the response on attempt {attempt}",
                    attempts=attempt,
                    raw=text,
                    latency=last_latency,
                )
            if status_code in RETRYABLE_STATUS_CODES:
                last_message = f"HTTP {status_code} on attempt {attempt}: {_snippet(text)}"
                delay = _retry_delay(response_headers, attempt)
            elif status_code != 200:
                return error(
                    f"HTTP {status_code}: {_snippet(text)}",
                    attempts=attempt,
                    raw=text,
                    latency=last_latency,
                )
            else:
                return _parse_success(text, request_params, api_key, attempt, last_latency, error)

        if attempt >= max_attempts:
            break
        left = remaining()
        if left is not None and delay >= left:
            last_message = (
                f"deadline of {deadline:g}s would pass during the {delay:g}s retry wait; last: {last_message}"
            )
            break
        sleep(delay)

    return error(
        f"gave up after {attempts_made} attempt(s); last: {last_message}",
        attempts=attempts_made,
        raw=last_raw,
        latency=last_latency,
    )


def _parse_success(
    text: str,
    request_params: dict,
    api_key: str | None,
    attempt: int,
    latency: int | None,
    error: Callable[..., OpenRouterResult],
) -> OpenRouterResult:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return error(f"response body is not JSON: {exc}", attempts=attempt, raw=text, latency=latency)
    if not isinstance(payload, dict):
        return error("response body is not a JSON object", attempts=attempt, raw=text, latency=latency)
    if "error" in payload and "choices" not in payload:
        return error(
            f"provider error: {_snippet(json.dumps(payload['error'], sort_keys=True))}",
            attempts=attempt,
            raw=text,
            latency=latency,
        )
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return error("response has no choices", attempts=attempt, raw=text, latency=latency)
    choice = choices[0]
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        message = {}
    content = message.get("content")
    reasoning = message.get("reasoning")
    finish_reason = choice.get("finish_reason")
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return OpenRouterResult(
        status="ok",
        request_params=request_params,
        raw_response=scrub_secret(text, api_key),
        content=scrub_secret(content, api_key) if isinstance(content, str) else None,
        reasoning_text=scrub_secret(reasoning, api_key) if isinstance(reasoning, str) and reasoning.strip() else None,
        finish_reason=finish_reason if isinstance(finish_reason, str) else None,
        prompt_tokens=_optional_int(usage.get("prompt_tokens")),
        completion_tokens=_optional_int(usage.get("completion_tokens")),
        cost_usd=_optional_float(usage.get("cost")),
        latency_ms=latency,
        attempts=attempt,
    )
