# Feature: LLM Strategy (shadow re-rank)

GitHub issue #66. The LLM arm is a forward-only shadow pilot: a model re-ranks
the quant shortlist and its basket is recorded as immutable evidence. It never
replaces operational picks.

Status: steps 1 (schema, `llm_strategy_runs`) and 2 (client, settings,
prompt, validation) are on `main`. Step 3 (the shadow pilot arm in `routine`,
its review, and the `LLM Shadow Pilot:` routine section) is on
`llm-shadow-pilot`. Step 4 (web API and Evidence Console) is pending; the API
reads still filter on `bucketed-default-v1`, so LLM pilot rows are not served
yet.

## Configuration

Read by `stock_expert/config.py` from the environment, then `.env` (the
environment wins). See `.env.example`.

| Key | Default | Notes |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | unset | Optional. Unset or blank means the LLM arm is unavailable: `run_rerank` returns an `error` record and makes no network call. Held only in `Settings.openrouter_api_key` (`repr=False`). |
| `STOCK_EXPERT_LLM_MODEL` | `nvidia/nemotron-3.5-super-vl:free` (`DEFAULT_LLM_MODEL` in `constants.py`) | Any OpenRouter model id that does not contain `:online`. |
| `STOCK_EXPERT_LLM_TIMEOUT_SECONDS` | `120` | Per HTTP attempt, including generating and reading the whole response. Positive number, at most `120`. |
| `STOCK_EXPERT_LLM_MAX_TOKENS` | `16000` | Positive integer. Reasoning tokens share this budget with the answer; a live `rerank-v1` run at `4000` stopped with `finish_reason: length` and truncated JSON, so keep it well above the model's reasoning length. |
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

## Shadow pilot (step 3)

### Pilot identity

- `llm_pilot_name(model_id, prompt_version)` (`stock_expert/pilot.py`) is
  `llm-rerank:<model_id>:<prompt_version>`. A model or prompt change starts a
  fresh pilot with its own `strategy_pilot_state` row and independent
  evidence; nothing is shared with `bucketed-default-v1`.
- Two strategies per signal snapshot inside the pilot:
  - `quant` (family `quant`): the control, exactly the operational basket
    published for that snapshot (same tickers and order, `selection_bucket`
    from the operational pick).
  - `llm_rerank` (family `llm`): the model's basket, only for an `ok` run.
    Ordered by the model's rank; `candidate_rank` is the position in the quant
    ranked list, `score` the quant score, `selection_bucket` `llm_rerank`.
- The state row is created once (`INSERT OR IGNORE`) with `status 'active'`,
  `started_signal_date` = the first published signal date,
  `decision_reason 'shadow_pilot'`, and the momentum/volume weights the
  ranking used.

### When the arm runs

Only `routine` opts in (`LlmShadowRun` passed through `picks_output` to
`generate_picks`). `picks`, `daily`, `daily_summary`, `review`, the bucketed
comparison, and every `--dry-run` path never call the model. Within the
routine, checks run in this order; a skip stores nothing and sends nothing,
and the reason appears in the routine output:

| Reason | Meaning |
| --- | --- |
| `empty_basket` | The operational basket is empty (no signals, no snapshot, or zero picks). |
| `reviewed_session` | This LLM pilot already has a reviewed session for the snapshot; its baskets are immutable. |
| (reuse, `reused_stored_run`) | An `llm_strategy_runs` row exists for (snapshot, model, prompt version): its stored answer is republished without a call (`outcome: reused`), whatever its status. Reuse needs no key and no network. |
| (reuse, `reused_identical_prompt`) | Every `routine` imports a new snapshot, so a same-day rerun is a new snapshot. The prompt (`build_rerank_prompt` + `prompt_hash`) is computed first; if the latest run for the same signal date, model, and prompt version has the same `prompt_hash` and status `ok` or `invalid` (a model answer), no call is made. A new insert-once row for the new snapshot copies its status, raw response, parsed picks, reasoning, tokens, cost, latency, `request_params` (messages, finish reason), and its original `created_at` (the time of the real call, not of the copy), with `request_params.client.reused_from_run_id` = the source run id. An `error` run is never copied (the model never answered), so a later snapshot may call again. A different `prompt_hash` (the CSV data changed) is a legitimate new call. Needs no key and no network. |
| `missing_api_key` | `OPENROUTER_API_KEY` is unset or blank. |
| `historical_signal_date` | Forward-only guard: the model is called only when the target trade date is strictly after the machine-local `date.today()`. On or after the target day (including an evening `routine --date <signal date>`, which could see that session's outcome) no call is made. No backfill. The two reuse paths above come first because they only replay answers from calls that passed this guard. |
| `runner_exception` | The runner raised, or returned a record for another snapshot/model/prompt. Nothing is stored. |
| `publication_failed` | The publication transaction with LLM rows failed; it rolled back as a whole and the quant basket was published again on its own. Then, for a fresh call or copy, the run record alone is inserted (insert-once) in its own small transaction so a paid answer is not lost and a later same-day snapshot can copy it; no pilot state or baskets are written. `skip_detail` carries the scrubbed exception type and message (for example `IntegrityError: ...` versus `OperationalError: database is locked`) and whether the run record was saved; a save failure is reported, never raised. |

`dry_run` is also recorded on the in-memory outcome if a caller passes one to
a dry run.

### Order and atomicity

1. Rank and select the operational basket (unchanged).
2. Outside any transaction, call `run_rerank` with the first
   `LLM_SHORTLIST_SIZE = 30` ranked `PickRow`s (the same in-memory list the
   basket came from) and `basket_size = len(operational basket)`. Any
   exception becomes `runner_exception`; quant publication always proceeds.
3. One transaction: operational picks, bucketed pilot baskets, signal-window
   coverage (all unchanged), then the `llm_strategy_runs` insert (insert-once),
   the LLM pilot state row, and the LLM pilot baskets
   (`_replace_strategy_pilot_baskets_conn(..., pilot_name=...)`). This covers
   both `replace_picks_and_strategy_pilot_baskets` and the
   `replace_picks_for_date` path used before the bucketed pilot starts.

LLM rows never go into `picks`; the operational basket and its JSON are the
same with or without the arm.

A publication of a snapshot without an LLM publication (the `picks` command,
any skip, or the `publication_failed` fallback) deletes that snapshot's
unreviewed `llm-rerank:` pilot baskets in the same transaction, so a quant
control never diverges from the published `picks`. Reviewed LLM baskets are
immutable and stay; run rows and pilot state rows are never deleted.

### Review

`_insert_strategy_pilot_results_conn` (called from `persist_review_bundle`
and `persist_strategy_pilot_review`, so both review paths) first runs the
bucketed pilot exactly as before, then every `llm-rerank:` pilot with baskets
for the snapshot, inside the same review transaction: per-pilot immutability
guard, the same target prices (close minus open over open), one session row
per basket strategy with `strategy_family` taken from the basket rows, and
`is_complete` as for the bucketed pilot. No promotion or rollback evaluation
runs and the state statistics are not updated: the pilot stays `active` and
nothing switches operational picks.

### Report

`llm_shadow_pilot_output(settings, signal_date, llm_shadow=None)` is
read-only JSON printed by `routine` as `LLM Shadow Pilot:` after the bucketed
comparison:

- `model_id`, `prompt_version`, `pilot_name`, `signal_snapshot_id`.
- `run`: the stored run's `status`, `reused`, `reuse_reason` (this
  publication's reason, when reused), `reused_from_run_id` (from the stored
  row, for a copy), `picks` (`ticker`, `rank`),
  `prompt_tokens`, `completion_tokens`, `cost_usd`, `latency_ms`,
  `finish_reason`, `error_message`; or `{"status": "skipped", "skip_reason":
  ...}` when nothing is stored (the in-memory reason, else `not_run`).
  Reasoning text and rationales are stored but not printed.
- `evidence`: since `started_signal_date`, `sessions` (complete paired
  sessions), `llm_session_wins` (LLM average return strictly above quant),
  `quant_compounded_return`, `llm_compounded_return`, `compounded_edge`
  (LLM minus quant), `incomplete_sessions` (both arms present, one
  incomplete), and `unpaired_sessions` (quant control only, for example after
  an `invalid` or `error` run).
