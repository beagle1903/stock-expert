# Feature: LLM Strategy (shadow re-rank)

GitHub issue #66. The LLM arm is a forward-only shadow pilot: a model re-ranks
the quant shortlist and its basket is recorded as immutable evidence. It never
replaces operational picks.

Status: step 1 (schema, `llm_strategy_runs`) is on `main`. Step 2 (this page:
client, settings, prompt, validation) is on `llm-openrouter-client`. Nothing
calls the LLM yet; routine, review, picks, CLI, and API behavior are unchanged.
Step 3 wires `run_rerank` into the signal-publication transaction.

## Configuration

Read by `stock_expert/config.py` from the environment, then `.env` (the
environment wins). See `.env.example`.

| Key | Default | Notes |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | unset | Optional. Unset or blank means the LLM arm is unavailable: `run_rerank` returns an `error` record and makes no network call. Held only in `Settings.openrouter_api_key` (`repr=False`). |
| `STOCK_EXPERT_LLM_MODEL` | `nvidia/nemotron-3.5-super-vl:free` (`DEFAULT_LLM_MODEL` in `constants.py`) | Any OpenRouter model id that does not contain `:online`. |
| `STOCK_EXPERT_LLM_TIMEOUT_SECONDS` | `60` | Per HTTP attempt. Positive number, at most `120`. |
| `STOCK_EXPERT_LLM_MAX_TOKENS` | `4000` | Positive integer. |
| `STOCK_EXPERT_LLM_MAX_ATTEMPTS` | `3` | Positive integer, at most `5`; total attempts including retries. |
| `STOCK_EXPERT_LLM_DEADLINE_SECONDS` | `180` | Positive number; wall-clock budget for one call, attempts plus retry waits. |

Warn-and-default rule: a non-numeric, non-positive, non-finite, or out-of-range
numeric value never breaks `get_settings()` (and so never breaks `routine`,
`review`, or the web API). It prints one warning line to stderr naming the key
and falls back to the default. The API key is never printed. The client also
clamps `max_attempts` to 5 and the per-attempt timeout to 120 s for directly
constructed settings.

Free models are rate limited, may log prompts on the provider side, and can be
retired. Switching to another model is a model change: it produces rows with a
new `model_id`; stored rows are never edited.

## Request (`stock_expert/openrouter.py`)

- `POST https://openrouter.ai/api/v1/chat/completions` with
  `Authorization: Bearer <key>`, `Content-Type: application/json`, and
  `X-OpenRouter-Title: stock-expert`.
- Body: `model`, `messages`, `temperature: 0`, `seed: 66` (`DEFAULT_SEED`),
  `max_tokens`, `response_format` (`type: json_schema`, `strict: true`, name
  `rerank_picks`), and `reasoning: {}` so reasoning tokens come back. No
  `plugins`, no web search, and a model id ending in `:online` is rejected
  before any network I/O (the check matches `:online` anywhere in the id).
- Retries run inside the single call, before anything is persisted: HTTP 429,
  502, 503, 504 and network errors (URLError, timeouts) are retried. A numeric
  `Retry-After` header is honored (capped at 60 s); otherwise backoff is 2 s,
  4 s, ... (capped at 30 s). Other 4xx and 5xx statuses, non-JSON bodies, and
  provider error bodies are not retried.
- Total deadline: before each attempt the remaining budget is checked, and the
  per-attempt timeout is `min(timeout, remaining)`. A retry wait that would end
  at or past the deadline is skipped and the call returns an `error`. The
  default transport reads the body in chunks and stops once the attempt
  timeout passes (socket timeouts alone only bound inactivity), and a response
  that arrives after the deadline is an `error` even if it is a valid 200.
- `http.client.HTTPException` (for example `IncompleteRead`) counts as a
  retried network error. Any other exception from the transport becomes a
  non-retried `error`.
- The client never raises: an outer guard turns any unexpected exception into
  a scrubbed `OpenRouterResult(status="error", error_message=...)`.
- The key is scrubbed from every returned string (raw body, content,
  reasoning, error message), including anything shaped like `sk-or-...` or a
  `Bearer` token.
- `transport` is injectable (`(url, headers, body_bytes, timeout) ->
  (status, headers, body_text)`); tests never touch the network.

## Prompt (`stock_expert/llm_strategy.py`)

- `PROMPT_VERSION = "rerank-v1"`.
- Input: the quant shortlist in quant order (`PickRow` objects). Each candidate
  carries only point-in-time snapshot features already on the quant row:
  `quant_rank`, `ticker`, `score`, `momentum`, `volume`, `risk`, `technical`,
  `fundamental`, `quality`, `setup_penalty`, `ma_trend`, `liquidity`. Nothing
  from reviews or outcomes. The signal-day `daily_change_pct` is not on
  `PickRow`, so `rerank-v1` does not include it.
- The system message asks for exactly `basket_size` distinct tickers from the
  list for buy-at-open / sell-at-close on the target trade day, using only the
  provided data (no web or news), with a one-sentence rationale per pick and an
  overall `reasoning` string, as JSON.
- Forward-only: `build_rerank_prompt` raises `ValueError` unless
  `target_trade_date` is after `signal_date`.
- The user message is canonical JSON (sorted keys, compact separators, floats
  rounded to 4 decimals, `-0.0` folded to `0.0`; non-finite values raise).
- `prompt_hash` is the sha256 of the canonical JSON of the messages plus the
  response schema, so the same shortlist always hashes the same.

## Validation

`validate_rerank_response` returns `ok` only when the content (optionally
inside a ```` ```json ```` fence) parses as a JSON object with exactly `picks`
and `reasoning`, `picks` has exactly `basket_size` objects with exactly
`ticker`/`rank`/`rationale`, every ticker is a candidate (case-insensitive,
stored in the candidate form), tickers are distinct, and ranks are the integers
1..N without repeats. Picks are returned ordered by rank. Anything else is
`invalid` with a message.

## Stored record

`run_rerank(settings, candidates, basket_size, signal_snapshot_id, signal_date,
target_trade_date, pilot_name=None, transport=None)` returns an unsaved
`LlmStrategyRunRecord`; step 3 inserts it with `_insert_llm_strategy_run_conn`
inside the publication transaction.

- `status`: `ok`, `invalid` (model answered but output failed validation), or
  `error` (missing key, `:online` model, HTTP or network failure after retries).
- `model_id`, `prompt_version`, `prompt_hash`, `candidate_tickers`.
- `request_params`: everything sent except auth (`model`, `temperature`,
  `seed`, `max_tokens`, `response_format`, `reasoning`, and the full prompt
  `messages`, so the hash can be re-checked from the row: sha256 of the
  canonical JSON of `{"messages": messages, "response_schema":
  response_format.json_schema.schema}` equals `prompt_hash`) plus a `client`
  object with `attempts`, `deadline_seconds`, `finish_reason` (from
  `choices[0]`, or null), `max_attempts`, and `timeout_seconds`.
- `raw_response`: the last HTTP body text (scrubbed), or none.
- `parsed_picks`: `[{ticker, rank, rationale}]` ordered by rank, only for `ok`.
- `reasoning_text`: the JSON `reasoning` under `## Answer reasoning`, then the
  model's reasoning tokens under `## Model reasoning`; either part may be absent.
- `prompt_tokens`, `completion_tokens`, `cost_usd` (from `usage.cost`), and
  `latency_ms` of the final attempt.
- `created_at`: UTC ISO time when the call started.

The API key is never part of the record.

Rows are insert-once on (`signal_snapshot_id`, `model_id`, `prompt_version`).
An `invalid` or `error` row is permanent for that key: a rerun returns the
existing row and does not call the model again. That is why retries happen
inside the call, before the insert.

## Rules for step 3

- Forward-only: never run the LLM arm for historical signal dates (no
  backfill); only the current publication may call it.
- `--dry-run` never calls the network.
- Call OpenRouter outside the publication transaction, then insert the record
  inside it.
