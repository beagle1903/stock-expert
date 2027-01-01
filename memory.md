# Project Memory

Durable working memory for this repository: one-line invariants, decisions, and gotchas that are expensive to rediscover and still true.

## How To Use This File

- Feature specs and implementation detail (constants, retry/backoff numbers, endpoint lists, schemas, branch names) go in `docs/features/` or `docs/context/`, not here. Git, PRs, and issues hold the history.
- `memory.md` gets only one-line invariants, decisions, and gotchas that are expensive to rediscover, each with an issue ref or a pointer to the doc that holds the detail.
- Delete superseded or untrue entries instead of marking them "Superseded"; merge rows that say the same thing.
- Do not restate `AGENTS.md`, `CLAUDE.md`, or `docs/conventions.md`.
- Keep the file under ~150 lines. If it grows past that, move detail into the docs before adding more.

## Read Order

See `AGENTS.md`, the single source of agent instructions.

## Decisions

| Decision | Why it matters / where the detail lives |
| --- | --- |
| Live root CSVs are the input; every import is a new timestamped `snapshot_runs` row and reads use the latest snapshot per date. | Same-day reruns never overwrite earlier snapshots. `docs/features/daily.md` |
| Import maps by validated source symbol first, `data/ticker_map.csv` as collision-free fallback; unmapped, conflicting, or fund rows are skipped and reported; a 75% ticker-coverage gate blocks partial snapshots. | No fabricated tickers or partial operational snapshots (#12). `docs/features/daily.md` |
| CSV prices are previous-close-to-latest, not open-to-close. | Review and band diagnostics must not pretend otherwise; the `>=9%` signal-day band includes the overnight gap. `docs/features/review.md` |
| The open-to-close return (`open_close_returns`, `user_version` 3) is secondary, labeled by source, insert-once, and read only for display; later imports may fill missing rows for reviewed picks. | It must never feed ranking, selection, pilot decisions, or primary review figures (#50). `docs/features/review.md` |
| A bar becomes an `open_close_returns` row only if it agrees with the stored review price (close, or daily return for adjusted history); others are reported, never captured. | Rows are permanent, and about 18% of reviewed pairs have a pre-final stored close, so refusals are expected (#121). `docs/features/download-ohlcv.md` |
| Yahoo is not a permitted opening-price source (HTTP 429, and its terms bar automated collection); never work around the refusal. | Opening prices come from Borsa İstanbul DataStore files the operator downloads by hand (`import-datastore-prices`); its terms bar bots and sharing, so never fetch it in code or put its prices in this public repo or wiki (#121). `docs/features/download-ohlcv.md` |
| Operational snapshot reads are an allow-list (`OPERATIONAL_SNAPSHOT_SOURCES` = `daily_csv`, `legacy`), never a deny-list. | Any new `source_label` is non-operational until added; a Yahoo repair run once leaked into review pricing. `docs/features/download-ohlcv.md` |
| Yahoo OHLCV is optional and secondary: source-owned snapshots, never touches live CSVs or daily-CSV rows. | #14. `docs/features/download-ohlcv.md` |
| Reviews created before a feature existed report `not_captured` and are never recomputed with newer logic. | Calendar or strategy changes must not rewrite history. `docs/features/review.md` |
| The session coverage report (`coverage`, `/api/coverage`, Data & Runs panel) is read-only and mirrors how review picks a basket: the newest operational snapshot of a signal date, picks or not. | Missed sessions and never-reviewed baskets become visible without backfilling (#44). `docs/features/session-coverage.md` |
| Review candidate recomputation stays dry-run even inside a persisted review. | Otherwise a strategy change rewrites the basket before it is evaluated. |
| Persisted `review`/`routine` refuse before any write when the review date already has a review from another signal date, the basket was reviewed against another date, or the review date is not a session. | Calendar changes move the key and would overwrite `weights`; if `/routine` is refused, report and stop (#41). `docs/context/trading-calendar.md` |
| Imports refuse a bundle whose modal `fiyat.csv` Zaman date differs from the signal date (override `--allow-market-date-mismatch`, recorded in provenance) and drop rows dated before it. | Snapshot 176 was stored under a Saturday; stale rows used to rank as today's prices (#46). `docs/features/daily.md` |
| `routine` resolves a non-session `--date` to the previous trading session. | A Saturday run once produced review 136 against the signal day's own close. `docs/features/daily.md` |
| Win means a daily return of at least 4%. | Small positive returns count as losses everywhere. `docs/features/review.md` |
| Ranking = momentum/volume base + capped technical/quality/fundamental boosts − capped `setup_penalty` (and fade-then-rechase); exposure shrinks on weak breadth, or to top 3 only when rolling evidence passes the minimum-evidence gate (#43). | `docs/features/picks.md`, `docs/context/decisions.md` |
| Watch rolling `feature_bands` before changing any penalty. | Baseline findings recorded in `docs/features/review.md` (#63). |
| Missed movers: 12 largest unpicked movers plus up to 5 reserved near-cutoff winners (top 20). | Limit-up names used to hide near-cutoff misses; older reviews stay at 12 rows. `docs/features/review.md` |
| `bucketed-default-v1` pilot: bucketed is operational while active/promoted, score-ranked is the complete control; fixed weights and automatic terminal rules. | Signals, operational picks and both arms publish atomically (#107). `docs/features/picks.md`, `docs/features/review.md` |
| Each pick publication records `signal_window_coverage` (`contiguous`/`gap`) as a flag only. | Windows count snapshot dates, so missed sessions stretch momentum silently; scores are unchanged (#45). `docs/features/picks.md` |
| Trading calendar: fixed national holidays recur; variable holidays are exact dates per year from Borsa İstanbul's annual table. | 2026 and 2027 are recorded. Add next year when the December notice appears, before the first variable holiday; until then `routine` warns (#41, #104). `docs/context/trading-calendar.md` |
| LLM arm (#66) is a forward-only shadow pilot: only `routine` calls it, only when the target trade date is after today in Istanbul (fixed UTC+3, not the host's date); LLM rows never enter `picks` and cannot block or alter the quant basket. | `docs/features/llm-strategy.md` |
| `llm_strategy_runs` rows are permanent and insert-once per (snapshot, model, prompt version); triggers abort updates and deletes, and a rerun whose `prompt_hash` differs skips as `prompt_mismatch`. | A model or prompt change (or a retired free model) needs a new `model_id`/`prompt_version`; transient failures are retried before the insert. `docs/features/llm-strategy.md` |
| The OpenRouter key lives only in `Settings.openrouter_api_key` and is scrubbed from every stored or returned string. | Never in DB, logs, or exceptions. `docs/features/llm-strategy.md` |
| Bad LLM settings warn once and fall back to defaults. | They must never break `routine`, `review`, or the web API. `docs/features/llm-strategy.md` |
| `candidate_outcomes.review_run_id` is `NOT NULL` + FK; the `user_version` 1 migration maps legacy owners by signal/review dates and quarantines orphans in `candidate_outcomes_orphans`. | Scoring reads only review-owned outcomes (#43, #65). `user_version` 2 adds the #46 `snapshot_runs` market-date columns, 3 the #50 `open_close_returns` table, 4 the #98 `deep_candidate_outcomes` table, 5 the #121 DataStore label; further schema changes bump `SCHEMA_VERSION`. #51, `docs/context/decisions.md` |
| Outcomes below rank 50 are in `deep_candidate_outcomes` (new reviews only, no backfill); only the reporting-only comparisons read them via `include_deep=True`. | Never pass `include_deep` from exposure, diagnostics, factor evidence, or the web API (#98). `docs/context/decisions.md` |
| `init_db` (schema + migrations) runs once per process: at `cli.main` and `RoutineApiServer` start; getters and web loaders never migrate. | A GET must not rewrite a table; tests that build a DB call `init_db` in setUp, never re-add it to getters. #53, `docs/context/architecture.md` |
| Universe benchmark rows (`review_universe_benchmarks`) are insert-once with the review; legacy reviews stay `not_captured`, and the 20-session excess guardrail only flags, never switches strategy. | #42. `docs/features/review.md` |
| Evidence Console panels are live loopback reads with no mock fixtures; an API boot error is shown distinctly from an empty basket. | #13. `docs/features/dashboard.md` |
| The web API trusts only loopback `Host`/`Origin` values on the API port or `STOCK_EXPERT_UI_PORT`; Vite binds `127.0.0.1` and must keep `changeOrigin: false` and `strictPort`. | A string proxy target rewrites `Host` and hides DNS rebinding from the API; never widen the check to any port (#47). `docs/features/dashboard.md` |
| Never open one SQLite file from the host and a container at the same time; `scripts/docker.ps1 down` first. | Locks do not cross the Docker Desktop bind mount: in a test, a mere read left the other side's transaction half-applied while `integrity_check` said `ok` (#22). `docs/features/docker.md` |
| The dashboard's latest picks come from the newest signal-date snapshot that owns persisted picks. | Later price-only or repair snapshots must not hide the basket. `docs/features/dashboard.md` |
| Web boot and reuse run through the launcher-owned watchdog (at least five minutes). | `docs/features/dashboard.md`, `docs/context/decisions.md` |
| `coverage.py` is a pinned dev/CI-only dependency; the gate is 90% of the `stock_expert` package; runtime stays stdlib-only. | Subprocess-run scripts report 0%, so they are outside `source` (#70, #52). `docs/context/architecture.md` |
| `AGENTS.md` is the single, tool-neutral source of agent instructions; `CLAUDE.md` imports it and adds only Claude Code specifics; `docs/rules/*.md` are pointers. | Copies had drifted into four read orders. Cursor and Codex read `AGENTS.md` natively, so no overlay files are needed. `tests/test_project_subagents.py` pins the split. |
| Claude Code is the only operator path; the Cursor/Codex overlays were deleted (#36) and live only in git history. | `docs/context/docs-stop-hook.md`; `codex-commands.md` and `cursor-operator.md` are historical. |
| `/bist` refreshes CSVs in the desktop app's built-in browser pane and publishes via `publish_capture.py`; it never uses `refresh-investing-csvs` (a separate Edge/Chrome launcher). | Rows reach Python through the saved capture file, never retyped by the model. `docs/features/investing-csv-refresh.md` |

## Workflow Facts

- Every successful `/bist` ends with a required, read-only miss analysis from stored rows, without asking (#118); `/routine` adds none unless requested. `docs/features/investing-csv-refresh.md`
- "Midday routine" no longer exists; use `review --dry-run` for a non-mutating review check.
- Investing.com access challenges are completed manually in the browser; the workflow never bypasses them.

## Gotchas

- Data folder names are the target trade day; the contents are stored under the previous session as the signal date. Folders can be dated ahead of today, so check both dates.
- A local `.env` `STOCK_EXPERT_DB_PATH` wins over branch-based DB selection; unknown git state uses an isolated DB.
- `snapshot_runs.imported_at` is UTC; local time is UTC+3.
- `CliRoutineTests` uses the relative `data/test.db`: any new `routine` output that reads SQLite must be patched in its `setUp` (as `init_db`, `check_review_evidence`, `published_signal_window`, `llm_shadow_pilot_output`, `routine_session_coverage_warnings`, and `universe_guardrail_output` are) or the test creates that file in the repo.
- Never infer basket size from the `candidate_outcomes` selection flags: bucketed picks below rank 50 have no row there, so a full 5-pick basket can look capped. Use `picks` for the signal snapshot (#93). `docs/features/review.md`
- A stored miss's `reason` and `selection_note` are score-rank labels; a bucketed basket is filled by bucket gates, so explain a miss with `qualified_buckets` from `miss_analysis.py` (#118). `docs/features/investing-csv-refresh.md`
- After changing a scoring rule, add the previous rules to `_known_scoring_rules` in `services.py`, or older capped sessions stop being rebuilt in `cap_comparison` (#93).
- No machine-specific interpreter or user-folder paths in tracked files; the launcher uses `STOCK_EXPERT_PYTHON`, else `python` on `PATH`. `tests/test_portable_paths.py` (#48)
- Use workspace-local temp dirs (`.test_tmp/`, ignored) for tests; OS temp dirs are less reliable here.
- `CliRoutineEndToEndTests` runs the real `routine` only against a `.test_tmp/` DB and generated KOD-keyed CSVs with `get_settings` patched, no OpenRouter key, 2026-06 dates, and network entry points that raise; keep any new routine e2e case on that pattern (#52).
- The `DOCS_NOT_NEEDED` marker counts only in the final assistant message; no file can switch the docs gate off. `docs/context/docs-stop-hook.md`
- The docs Stop hook gates `.claude/` and `scripts/` except `.claude/settings.local.json` and `.claude/launch.json`; review it under `/hooks` after changing a hook definition.
- Company names repeat across instruments in the Investing.com CSVs; never key a table by name alone. Snapshots before #106 hold wrong EKGYO evidence and no ISCTR. `docs/features/daily.md`
- Changing a `ticker_map.csv` ticker leaves the old company's bars stored under it; `own_price_history` cuts them from ranking and replay. Any new reader of multi-day bars needs the same cut (#112). `docs/features/daily.md`
- LLM max deadline (420 s) must stay under the Data & Runs launcher's 600 s `routine` subprocess timeout, which also covers import, review, and ranking.
- `--dry-run` and `picks`/`daily`/`review` never call OpenRouter; a historical or target-day `routine --date` skips the LLM call (stored runs and identical-prompt copies are still reused).
- LLM shadow pilot has no promotion, rollback, or operational switch; its state stays `active`. Web reads of the bucketed pilot still filter on `bucketed-default-v1`.
- Windows can reserve TCP port ranges with no owning process; keep `STOCK_EXPERT_API_PORT` (default `18765`) aligned across launcher, Vite proxy, docs, and `/console`.
- Never shorten the watchdog below five minutes outside tests (`STOCK_EXPERT_WATCHDOG_ALLOW_SHORT=1` is test-only).
- Investing.com can serve one cached, pre-close 100-row page inside an otherwise fresh table; publication rejects it from `fiyat.csv` `Zaman` times, but not once `Zaman` shows only dates, nor in the other three tabs, which have no timestamps (#114). `docs/features/investing-csv-refresh.md`
- `/bist` needs a 1440x1000 pane viewport to show all four tabs. `Daha Fazla` is the exact-text footer row under the equity table, not a nav item containing the words.
- Known recorded evidence that stays as is (use `--dry-run` around these dates):
  - Review 18 is unreachable by date after the 2026-04-23 closure; `review --date 2026-04-24` is refused. `docs/context/trading-calendar.md`
  - Review 89 (2026-08-13) is Yahoo-priced evidence from repair snapshot 122. `docs/features/download-ohlcv.md`
  - Review 136 (2026-11-07) measures the signal day's own close; snapshots 174 and 176 baskets have no review; `review --date 2026-11-09` is refused. `docs/context/trading-calendar.md`

## External Dependencies

- GitHub remote: `https://github.com/beagle1903/stock-expert` (`main` is the source of truth).
- OpenRouter chat completions for the optional LLM shadow arm; needs `OPENROUTER_API_KEY`. `docs/features/llm-strategy.md`
