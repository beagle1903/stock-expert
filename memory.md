# Project Memory

This file is the durable working memory for this repository.

Use it to capture information that is expensive to rediscover and likely to matter again. Keep it concise, concrete, and easy to trust.

## How To Use This File

- Record durable decisions, not scratch notes.
- Prefer facts, constraints, and proven workflows over speculation.
- Update this file when we learn something that will help future work move faster or avoid repeated mistakes.
- Rewrite or prune stale sections instead of letting them accumulate noise.
- Do not use this file as a substitute for code comments, tests, or proper user-facing documentation.

## Project Snapshot

- Purpose: Python CLI for BIST intraday idea generation and review.
- Runtime mode: Daily CSV snapshots.
- Main stack: Python 3.11+, setuptools, SQLite.
- CLI entry point: `stocks` -> `stock_expert.cli:main`
- Key package: `stock_expert/`
- Main data store: `data/stock_expert.db`

## Canonical Read Order

When starting work, read these first:

1. `docs/tasks/current.md`
2. `docs/context/project.md`
3. `docs/rules/output.md`

Then consult as needed:

- `docs/context/architecture.md`
- `docs/context/decisions.md`
- `docs/features/*`
- `docs/tasks/backlog.md`

## Decisions

Use this section for architecture or workflow decisions that affect future changes.

| Date | Decision | Why It Matters |
| --- | --- | --- |
| 2026-12-09 | Session coverage report (GitHub issue #44, branch `session-coverage-report`): read-only `stock_expert/session_coverage.py` + `database.load_session_coverage_inputs` behind `coverage` CLI, `GET /api/coverage`, and a Data & Runs panel. Only operational snapshots count. Baskets without a review are `non_session` (weekend/holiday signal date), `superseded` (not the newest operational snapshot of the date, picks or not, which is what review reads via `get_latest_snapshot_id`; flagged `newest_snapshot_has_no_picks` when that newest one is empty), `pending` (target trade date >= as-of), else `unreviewed`; missing sessions stop before the as-of date; a review row with a NULL `signal_snapshot_id` covers the newest pick-owning snapshot of its `as_of_date`. `routine` prints at most two `routine:` stderr lines after its review step (missing previous-session snapshot; latest reviewable basket unreviewed), never stops on a failing check, and leaves the JSON header unchanged because it is printed before the review. | Makes missed sessions (18 in the live DB) and never-reviewed baskets (e.g. the one targeting 2026-11-09) visible without backfilling or rewriting evidence. `CliRoutineTests` patches `routine_session_coverage_warnings` so its relative `data/test.db` is never created. |
| 2026-12-09 | LLM client limits raised (branch `llm-timeout-limits`): `DEFAULT_LLM_TIMEOUT_SECONDS` 120 -> 240, `MAX_LLM_TIMEOUT_SECONDS` 120 -> 300, `DEFAULT_LLM_DEADLINE_SECONDS` 180 -> 360, new `MAX_LLM_DEADLINE_SECONDS = 420` (config warns and defaults above it; `openrouter.py` clamps the deadline for directly built Settings). Attempts stay 3 (max 5), max_tokens 16000. | The first live `rerank-v1` run on `nvidia/nemotron-3.5-super-vl:free` took 91 s for 8,228 completion tokens, near the old 120 s/180 s caps; a slower day would leave a permanent `error` row for that snapshot. The 420 s cap keeps >= 180 s headroom under the Data & Runs launcher's 600 s `routine` subprocess timeout (`web_api.py`), which also covers import, review, and ranking. |
| 2026-12-08 | LLM strategy mode step 4 (GitHub issue #66, branch `llm-evidence-console`): read-only `GET /api/llm-pilot?pilot=<name>` and `GET /api/llm-pilot/runs/{id}` (`stock_expert/llm_pilot_api.py`) plus an Evidence Console `LLM Pilot` view (`?view=llm`, `components/LlmPilotView.tsx`). Default pilot: the query parameter (unknown name 404), else the one matching the configured `STOCK_EXPERT_LLM_MODEL` + `PROMPT_VERSION`, else the most recently started. Evidence reuses `evaluate_llm_shadow_sessions` since `started_signal_date`, so the numbers match `LLM Shadow Pilot:`. Sessions list one row per run whose snapshot holds baskets in that pilot (newest first, at most 60); an unreviewed snapshot is listed only when it is the latest operational snapshot for its signal date and that date has no persisted review, so baskets that can never be reviewed are hidden (`superseded: true` in run detail). With zero complete paired sessions the UI shows `—` for wins, returns, and edge. Run detail never returns `raw_response`, request `messages`, or `request_params`. | Web reads of the bucketed pilot (`/api/strategy-evidence`, playback) still filter on `bucketed-default-v1` and are unchanged. `pairStatus` `unpaired` means no LLM basket (invalid/error run) whether or not the session is reviewed, while `evidence.unpairedSessions` counts only reviewed ones. The view stacks detail before history up to 1180px. |
| 2026-12-06 | LLM strategy mode step 3 (GitHub issue #66, branch `llm-shadow-pilot`): `routine` alone opts in (`LlmShadowRun` through `picks_output` -> `generate_picks`). After ranking and the operational basket, `run_rerank` runs outside any transaction on the first `LLM_SHORTLIST_SIZE = 30` ranked `PickRow`s with `basket_size = len(operational basket)`; the run row, an `llm-rerank:<model_id>:<prompt_version>` pilot state row (`active`, `shadow_pilot`, ranking weights), and its baskets (`quant` control = exactly the operational basket; `llm_rerank`, family `llm`, only for `ok`) publish inside the existing signal-publication transaction on both the bucketed and `replace_picks_for_date` paths. Skips store nothing: `empty_basket`, `reviewed_session`, `missing_api_key`, `historical_signal_date` (the model is called only when the target trade date is strictly after machine-local today; the target day itself skips), `runner_exception`, `publication_failed` (LLM-bearing transaction rolled back, quant republished alone, then the run record alone is inserted insert-once in its own transaction so a paid answer survives; `skip_detail` holds the scrubbed exception type). A publication without an LLM publication deletes the snapshot's unreviewed `llm-rerank:` baskets in the same transaction so the quant control never diverges from `picks`; reviewed baskets stay. A stored run for (snapshot, model, prompt version) is reused without a call (`reused_stored_run`). Because every `routine` imports a new snapshot, a same-day rerun whose prompt hash matches the latest `ok`/`invalid` run for the same signal date, model, and prompt version copies that answer into a new insert-once row for the new snapshot (`reused_identical_prompt`, `request_params.client.reused_from_run_id`, original `created_at` kept) instead of re-rolling it; `error` runs are never copied, and a changed prompt hash calls again. Review evaluates every `llm-rerank:` pilot after the unchanged bucketed pilot in the same transaction, session family from the basket, no promotion evaluation. `routine` prints `LLM Shadow Pilot:` (`llm_shadow_pilot_output`). | A model or prompt change starts a fresh pilot automatically. The quant basket can never be blocked or altered by the LLM arm. Step 4 (API/UI) is pending: web reads still filter on `bucketed-default-v1`. |
| 2026-12-06 | LLM strategy mode step 2 (GitHub issue #66, branch `llm-openrouter-client`): stdlib OpenRouter client (`stock_expert/openrouter.py`), `rerank-v1` prompt/schema/validator and `run_rerank` glue (`stock_expert/llm_strategy.py`), and LLM settings. Default model `DEFAULT_LLM_MODEL = "nvidia/nemotron-3.5-super-vl:free"`, overridable with `STOCK_EXPERT_LLM_MODEL`; `OPENROUTER_API_KEY` is optional (absent = `error` record without network I/O) and lives only in `Settings.openrouter_api_key` (`repr=False`). Requests use temperature 0, a fixed seed, strict `json_schema` output, `reasoning: {}`, no plugins, and reject `:online` models. Retries (429/502/503/504, network errors including `http.client.HTTPException`; numeric `Retry-After` capped at 60s, else 2s/4s backoff) happen inside one call, before any insert, within a total `STOCK_EXPERT_LLM_DEADLINE_SECONDS` budget (default 180; per-attempt timeout is `min(timeout, remaining)`, no sleep past the deadline). Attempts are capped at 5 and timeout at 120s. Bad or out-of-range LLM numeric settings print one stderr warning naming the key and fall back to the default, so they never break `routine`, `review`, or the web API. The client never raises; `run_rerank` always returns a record for runtime failures (ValueError only for caller bugs, including a target trade date not after the signal date). `request_params` stores the full prompt `messages` (hash re-checkable from the row) and `client.finish_reason`/`deadline_seconds`. `run_rerank` returns an unsaved `LlmStrategyRunRecord`; nothing calls it yet. | An `llm_strategy_runs` row is permanent per snapshot/model/prompt version, so transient failures must be retried before the insert. The key is scrubbed from every returned string and never reaches the DB, logs, or exceptions. Free models may log prompts, are rate limited, and can be retired: a retirement is a model change (new `model_id`), never an edit of stored rows. `reasoning_text` stores the JSON `reasoning` under `## Answer reasoning`, then the model's reasoning tokens under `## Model reasoning`. An `invalid` or `error` row is permanent for its (snapshot, model, prompt version) key. Step 3 must stay forward-only (never run the LLM arm for historical signal dates) and `--dry-run` must never call the network. |
| 2026-12-06 | LLM strategy mode step 1 (GitHub issue #66, branch `llm-strategy-schema`): `picks`, `strategy_pilot_picks`, and `strategy_pilot_sessions` gain `strategy_family` (`quant`/`llm`, CHECK, default `quant`; existing rows backfill to `quant`, primary keys unchanged). New `llm_strategy_runs` table records each LLM call (model, prompt version and hash, request params, candidate tickers, raw/parsed response, status `ok`/`invalid`/`error`, tokens, cost, latency) and never stores an API key. Rows are insert-once on (`signal_snapshot_id`, `model_id`, `prompt_version`) and a `BEFORE UPDATE` trigger aborts any edit. | The LLM arm is a forward-only shadow pilot; its evidence must be point-in-time and immutable like reviewed baskets. A rerun returns the first row's id instead of overwriting it; a new prompt or model needs a new `prompt_version` or `model_id`. Steps 2-4 (client, pilot arm, review/UI) are pending. |
| 2026-12-05 | Rolling candidate diagnostics report `feature_bands` (setup penalty, technical boost, signal-day move) read-only; `get_candidate_outcomes` adds `signal_daily_change_pct` from the review's exact signal snapshot (GitHub issue #63). | Over reviews 120–140 (top-50 outcomes) setup penalty 0 won 4.5% vs 24% at 0.05–0.10, the highest technical band won least, and signal-day `>=9%` names won 35% vs ~10%. Watch these bands before changing any penalty; the `>=9` band includes the overnight gap because CSV returns are previous close to last. |
| 2026-11-20 | Operational snapshot reads are an allow-list of `daily_csv` and `legacy` source labels, not a deny-list of `yahoo_ohlcv`. | A `yahoo_history_browser` repair run (snapshot 122, 2026-08-13) slipped past the deny-list into review pricing and price-history windows. New labels are non-operational until added to `OPERATIONAL_SNAPSHOT_SOURCES`. |
| 2026-09-17 | Yahoo OHLCV stays optional and secondary: source-owned `yahoo_ohlcv` snapshots, no live-CSV overwrite, no daily-CSV mutation. `midday-routine` removed; use `review --dry-run`. | Issue #14. |
| 2026-09-17 | Removed `openwiki/`; operator docs stay in `memory.md` and `docs/`. | Duplicate generated wiki drifted from the canonical tree. |
| 2026-04-09 | Added `memory.md` as a durable repo memory file for human and agent collaboration. | Preserves hard-won context across sessions without relying on chat history. |
| 2026-04-10 | Non-`main` git branches now default to branch-specific SQLite files like `data/stock_expert_codex_add_indicators.db`; `main` keeps `data/stock_expert.db`. | Prevents branch experiments from contaminating the primary database and makes branch-to-branch comparisons safer. |
| 2026-04-20 | Live root CSVs are the default input; imports create timestamped SQLite snapshot runs instead of relying on dated archive folders. | Supports running the routine more than once during the same BIST session without overwriting earlier action snapshots. |
| 2026-04-20 | Daily CSV import skips obvious non-equity portfolio-management/fund rows unless explicitly allowlisted. | Prevents fund/portfolio entities from becoming synthetic stock picks while allowing trusted aliases such as `HEDEFPORTFOYYONETIMIAS -> HEDEF`. |
| 2026-04-21 | `routine` is the full end-to-end flow with actual persisted review; `midday-routine` is the import + daily + picks + dry-run review flow. | Superseded 2026-09-17: `midday-routine` removed; use `review --dry-run`. |
| 2026-04-21 | Repo test coverage now uses `unittest` in `tests/` for routine wiring, weekday date helpers, and dry-run review persistence boundaries. | Adds regression protection without introducing a new test dependency. |
| 2026-04-21 | Picks now keep momentum/volume as the base score but add capped technical, quality, and fundamental soft boosts from imported snapshot data. | Brings `teknik.csv` and `temel.csv` into live ranking without replacing the core anti-chase momentum workflow. |
| 2026-04-21 | GitHub remote backup is now active at `https://github.com/beagle1903/stock-expert`, with `main` as the default/stable branch. | Makes the repo recoverable off-laptop and establishes `main` as the source of truth after feature branches are merged. |
| 2026-04-22 | `routine` includes persisted picks and persisted review after the live CSV import. | Keeps the main operator workflow focused on the actual recorded strategy result. |
| 2026-04-23 | Daily CSV imports now skip unmapped company names, report malformed required rows, and label derived CSV prices as previous-close-to-latest rather than true open-to-close. | Prevents fabricated tickers and makes review/daily outputs honest about the available feed semantics. |
| 2026-04-23 | Persisted `review` is idempotent per signal/review date and weight changes now depend on return, win rate, and actionable misses. | Avoids repeated review drift while keeping the feedback loop tied to observed outcomes. |
| 2026-04-23 | Non-trivial work uses a feature branch, then merge to `main` only after behavior is trusted. | Features often span model, schema, docs, tests, and deployment notes. |
| 2026-09-17 | Stop Codex-style work structure: no `codex/` branch prefix, no Superpowers spec/plan ceremony, no Codex plugin workflow. GitHub issue + a short topic branch + implement. | Operator asked to drop the leftover Codex overlay as the way work is organized. |
| 2026-04-30 | Trading-date helpers skip the user-confirmed full-day market holiday `2026-05-01`. | Keeps April 30 picks and May 4 review aligned across the Friday holiday. |
| 2026-05-04 | Picks now subtract a capped `setup_penalty` for weak or stretched snapshot context before ranking. | Penalizes bearish technical alignment, missing/weak fundamentals, abnormal volume context, and crowded weekly/monthly momentum without replacing the base momentum/volume model. |
| 2026-05-05 | Review win classification now requires at least 4% daily return. | Raises the strategy standard so small positive returns count as losses in win rate, persisted wins, and pick-level `won` rows. |
| 2026-05-13 | Bucketed final selection was added as an experimental comparison path. | It composes 2 core momentum, 2 breakout technical, and 1 coverage recovery pick, while preserving `selection_bucket` for review diagnostics. |
| 2026-05-15 | Default persisted picks returned to score-ranked top 5; bucketed selection is dry-run/reporting only. | Recent DB-backed checks showed score-ranked top 5 outperforming bucketed selection, so `routine` reports score-ranked vs bucketed review comparison. |
| 2026-06-23 | Score-ranked persisted picks now adapt down to top 3 when point-in-time rolling candidate evidence favors `top_3` and top-5 average return is negative. | Keeps the default strategy conservative after repeated near-term evidence that the full top-5 cutoff is underperforming, without flipping to bucketed selection yet. |
| 2026-05-15 | Removed no-chase comparison from the operator workflow and added downside-risk diagnostics for actual picks. | Equal-weight investing only cares about set membership, and the no-chase basket often matched the normal basket; downside flags catch falling intraday names such as large same-day drops with bearish hourly technicals. |
| 2026-05-21 | Marked 2026-05-21, 2026-05-22, and 2026-05-25 as political-shock context and enabled shock-mode persisted selection on tagged signal dates. | The May 21 BIST selloff was treated as exogenous political risk; tagged signal dates add capped downside penalties for bearish hourly/daily/weekly context and large same-day drops. |
| 2026-05-26 | Marked 2026-05-26 as a half-holiday/low-liquidity context and 2026-05-27 through 2026-05-29 as exact exchange-closed dates; 2026-06-01 remains open. | Keeps holiday-week picks targeted at June 1 while avoiding recurring religious-holiday rules, because those holidays shift each year. |
| 2026-07-15 | Added July 15 as a recurring annual BIST closure. | Routes the live July 15 holiday snapshot to the prior trading signal date and the next open session. |
| 2026-06-03 | Added breadth-based exposure caps, persisted top-candidate outcomes, rolling candidate diagnostics, and rolling review-weight updates. | Avoids forcing five picks into weak markets and creates evidence for near-cutoff misses and score-ranked versus bucketed selection before changing the default strategy. |
| 2026-06-03 | Added a project-local Codex Stop hook that requires relevant Markdown updates after development work. | Keeps feature, context, task, or durable memory documentation aligned with code changes; deliberate exceptions require a `DOCS_NOT_NEEDED` reason. |
| 2026-06-04 | Rolling candidate diagnostics now include cumulative top 3/5/10/20/50 cutoff analysis and a best observed cutoff. | Turns persisted candidate outcomes into direct evidence for whether the pick-count cutoff should stay tight or expand before changing selection defaults. |
| 2026-06-14 | Snapshot publication and persisted reviews now use atomic transactions; historical review inputs are date-bounded and candidate evidence is immutable on rerun. | Prevents partial latest snapshots, future-state leakage, duplicate reviews, and rewritten strategy evidence. |
| 2026-06-14 | Trading-session routing moved to one shared calendar, routine rankings are request-cached, and unknown git state uses an isolated database. | Keeps holiday alignment consistent, reduces repeated ranking work, and protects the main database outside an explicit `main` branch. |
| 2026-06-14 | Production line coverage is measured with the standard-library `trace` module because `coverage.py` is not installed; focused Yahoo, signal, CLI, config, and database tests raised weighted coverage to about 94%. | Keeps coverage verification dependency-free while protecting secondary ingestion and direct command routes. |
| 2026-06-22 | Added a repo-scoped Codex plugin marketplace with `/stock-expert:routine`. | Gives the routine workflow a project-local slash command without relying on deprecated global custom prompts. |
| 2026-07-08 | The repo-scoped Codex plugin uses `skills/routine/SKILL.md` as its canonical routine registration. | Codex composer autocomplete indexes skills in this build; keeping the legacy `commands/` copy would create duplicate autocomplete entries through automatic command migration. |
| 2026-07-17 | The approved frontend direction is a dark Evidence Console implemented under `frontend/` with a repository boundary over persisted CLI entities. | Keeps the first web slice faithful to persisted CLI entities while isolating presentation from Python/SQLite access and avoiding invented trading capabilities. Panels now read live loopback APIs (see 2026-09-18). |
| 2026-07-18 | Data & Runs executes the existing persisted routine through a loopback-only standard-library API with shared-calendar preview, CSV readiness checks, a current confirmation token, and a single-run lock. | Adds a guarded web operator path without duplicating or changing CLI strategy and SQLite semantics. Evidence panels now use the live dashboard/review/strategy/snapshot adapters rather than sample data. |
| 2026-07-18 | Added `/stock-expert:run` to start or reuse the loopback web app and open it in Codex's built-in browser. | Keeps web startup on the existing `frontend/scripts/dev.mjs` path, avoids duplicate servers, and makes the UI directly accessible from the project-local plugin. |
| 2026-07-28 | Added `/stock-expert:refresh-data` as a separate validated data-preparation workflow with a direct Data & Runs handoff. | Keeps external data publication separate from persisted routine execution while supporting the same refresh through Codex or `refresh-investing-csvs` on the CLI. |
| 2026-07-23 | Added rendered-table Investing.com CSV refresh through a dedicated Edge/Chrome profile. | Avoids the unreliable protected download endpoint; all four tables must pass schema, row-count, and company-coverage checks before rollback-safe publication. |
| 2026-07-29 | Started the controlled `bucketed-default-v1` pilot with complete score-ranked control evidence, fixed weights, and automatic terminal rules. | Bucketed is operational while active/promoted; score-ranked resumes at a -3 point compounded edge or after a failed ten-session decision, and promotion requires 6 session wins plus a +3 point edge. |
| 2026-07-29 | Hardened pilot evidence publication, reporting, and evaluation boundaries. | Operational picks and both arms publish atomically; pre-start dates keep historical weights and score-ranked reporting, reviewed baskets are immutable, sessions evaluate chronologically, and fully or partially missing-price reviews persist and report as incomplete evidence. |
| 2026-08-15 | The dashboard's latest-picks query selects the newest signal-date snapshot that owns persisted picks. | Prevents later price-only or historical repair snapshots from hiding the operational basket; pick-dependent views render an explicit empty state if no selection exists. |
| 2026-08-16 | Web-app boot and reuse run through a launcher-owned post-ready watchdog lasting at least five minutes. | The launcher starts only missing components, records/discovers pids, captures ignored UI/API logs, checks direct/proxied endpoints and operational-basket semantics every 20 seconds, and writes early likely-cause/log-tail summaries; browser-console inspection remains complementary. |
| 2026-08-18 | Daily CSV import became numeric-locale aware and gained collision-free company aliases plus a 75% live ticker-coverage gate. | Prevents English decimal punctuation or translated Investing.com names from scaling prices incorrectly or publishing a partial operational snapshot. |
| 2026-08-30 | Reviews now atomically persist ordered missed-mover evidence and expose it through a filterable dashboard explorer. | Keeps actionability, exclusion reasons, realized returns, and point-in-time attribution immutable; pre-feature reviews report `not_captured` instead of being silently recomputed. |
| 2026-08-30 | Basic GitHub CI runs Python tests plus frontend tests and a production build on pull requests and `main`. | Establishes lightweight merge gates without coupling the repository to a deployment target that has not been selected. |
| 2026-08-31 | Strategy Evidence Lab reads bounded review-owned candidate outcomes, immutable pilot sessions, and exact signal snapshots through a read-only API. | Prevents later reviews or snapshots from leaking into historical windows; incomplete pilot pairs remain visible but are excluded from fair strategy comparisons. |
| 2026-09-01 | Historical Strategy Playback reads one immutable review bundle and its exact recorded signal snapshot through a read-only API. | Keeps preserved baskets, outcomes, strategy metadata, and pilot arms inspectable without recomputing legacy evidence or borrowing newer snapshots. |
| 2026-09-16 | Cursor overlay skills and a Cursor `stop` adapter are the operator path; Codex plugin and Codex Stop hook stay in-repo as unused fallback. | Lets the repo run from Cursor without changing strategy, SQLite, or the web launcher, and without deleting Codex files. |
| 2026-11-14 | The docs validator moved from `.codex/hooks/` to `scripts/validate_docs_update.py` and Claude Code got a project Stop hook in `.claude/settings.json` (GitHub issue #36, step 1). | `scripts/` is tool-neutral, so the validator survives the planned removal of `.cursor/` and `.codex/`; the Cursor adapter and Codex hook keep working by calling the new path. |
| 2026-11-14 | Ported `/routine`, `/refresh-data`, and Cursor's `/run` (as `/console`) to `.claude/skills/`, and the four `se-*` subagents to `.claude/agents/` (GitHub issue #36, step 2). | Claude Code is the operator path. `/console` avoids the built-in `run` skill; `refresh-data` reuses the `/bist` Refresh section so the page scripts have one source; agents pin `haiku`/`inherit`/`opus`/`sonnet` and a tool allow-list in place of Cursor model slugs and `readonly`. The Codex-only skill `metadata` triggers and `agents/openai.yaml` were dropped on purpose. |
| 2026-11-14 | The Cursor always-on rules (always PR, always dispatch subagents, roster/cascade/reporting) moved into `docs/rules/workflow.md` and the `CLAUDE.md` "Repo rules" section (GitHub issue #36, step 3). | `CLAUDE.md` is what Claude Code always loads, so it replaces `alwaysApply: true`. The cascade uses the Agent tool's `model` override (`haiku`/`opus`/`sonnet`, then `inherit`); `/code-review` and `/security-review` replace the Cursor "bugbot" wording; the stale "do not start issue #11" line was dropped. |
| 2026-11-14 | `scripts/validate_docs_update.py` itself reads the `DOCS_NOT_NEEDED` marker from the last assistant entry of the hook's `transcript_path` when `last_assistant_message` is absent or empty, and the tests no longer read `.cursor/` or `.codex/` (GitHub issue #36, step 4). | The transcript fallback was the one capability only the Cursor adapter had, so the Claude Code Stop hook keeps it after the folders go. `tests/test_project_subagents.py` pins the `.claude/agents/` instructions with phrase needles in place of the line-by-line comparison against `.cursor/agents/`; deleting both folders must not break a test. |
| 2026-11-14 | Docs describe Claude Code as the only operator path: `docs/context/codex-hooks.md` became `docs/context/docs-stop-hook.md`, `codex-commands.md` and `cursor-operator.md` carry a "Historical" banner, and remaining Cursor/Codex text sits in labelled leftover sections (GitHub issue #36, step 5). | Step 6 can delete `.cursor/`, `.codex/`, `plugins/`, and `.agents/` plus those labelled sections without hunting through current-state docs. `docs/superpowers/*` and dated decision/change-log rows stay as written. |
| 2026-11-14 | Deleted the Cursor and Codex overlays (`.cursor/`, `.codex/`, `plugins/`, `.agents/`) and dropped `.codex/` and `.cursor/` from the docs validator's gated and dead-code prefixes (GitHub issue #36, step 6). | Claude Code is the only operator path, so the unmaintained copies were only a source of drift. They remain in git history (the single deletion commit in the step 6 PR); `tests/test_project_skills.py` asserts the four folders stay absent and `tests/test_docs_stop_hook.py` asserts their paths are no longer gated. |
| 2026-09-16 | GitHub issues remain the requirement tickets; docs record implementation. | Open issues stay the spec until we start them; close, update, or add issues when work ships or the requirement changes. Do not treat `docs/tasks/` as a replacement for the issue. |
| 2026-09-16 | Project Cursor agents `se-explore`, `se-implement`, `se-strategy-review`, and `se-ui-review` plus always-on routing with a named model cascade. | Keeps delegated work on Stock Expert invariants and reports silent Cursor model swaps instead of assuming the pin ran. |
| 2026-09-16 | Daily CSV provenance persists atomically on `snapshot_runs` (`not_captured` for old rows); read-only Snapshots API/UI lists lineage, coverage, mapping failures, and prior-id comparison. | Matches missed-mover evidence rules, keeps publication atomic, and does not change ranking or latest-picks selection. |
| 2026-09-16 | Completed feature work ends with a GitHub pull request. | Operator asked to always open a PR when a task ships, rather than leaving the branch local-only. |
| 2026-09-18 | Every completed development task ends with a GitHub PR; always dispatch project subagents. | Operator asked for standing workflow docs, not optional feature-only PRs. |
| 2026-09-18 | Daily CSV mapping prefers a validated source symbol/code; `ticker_map.csv` stays the collision-free company-name fallback. Invalid/empty source codes never become prefix tickers. Cross-table or duplicate-ticker conflicts are skipped and reported. Ticker uniqueness is reserved only after required numeric validation succeeds, so a malformed first row cannot block a later valid row for the same ticker. Source-vs-map disagreements are counted, not auto-corrected. | Issue #12. |
| 2026-09-18 | Evidence Console production panels are live loopback reads. The orphaned mock fixture is removed, boot API errors are distinct from an empty basket, and the selected pick is the first loaded ticker rather than a hardcoded sample. | Issue #13. Does not change Python ranking, review, import, or SQLite strategy. |
| 2026-10-06 | `/bist` refreshes the four Investing.com CSVs in Cursor's embedded browser, publishes through `publish_extracted_tables`, then runs `routine`. It does not launch the web app or standalone Edge/Chrome. | Issue #32. `refresh-investing-csvs` is not an embedded-browser adapter and must not be used for this workflow. |
| 2026-11-03 | Claude Code runs `/bist` from `.claude/skills/bist/` in the desktop app's built-in browser pane. The pane needs a 1440x1000 viewport to show the four tabs, and the capture reaches Python through the saved `tool-results` file via `publish_capture.py`. | The Cursor skill's browser tool and absolute paths do not apply in Claude Code. Rows are not retyped through the model, to avoid transcription errors. |
| 2026-11-11 | CLI `routine` resolves a non-session `--date` to the previous trading session, matching the web launcher preview. | A Saturday 2026-11-07 run stored snapshot 176 under a non-session date, so review 136 scored the 2026-11-06 basket against that same Friday's close and the basket targeting 2026-11-09 was never reviewed. That evidence is immutable and stays as recorded. |
| 2026-11-18 | The trading calendar models the fixed national holidays (Jan 1, Apr 23, May 1, May 19, Jul 15, Aug 30, Oct 29) as recurring closures and Oct 28 as a recurring half day. 2026 variable dates (03-19 half, 03-20, 05-26 half, 05-27..29) come from Borsa İstanbul notice 41625. Half days moved from `services.py` into the calendar, and `previous_weekday`/`next_weekday` were removed in favour of the `*_trading_session` helpers (GitHub issue #41). | 2026-04-23 and 2026-10-29 were missing, and 2027-01-01 was the next unmodelled closure. An unconfirmed year now warns in `routine` and the Data & Runs preview. See `docs/context/trading-calendar.md` for the yearly update step. |
| 2026-11-19 | Each persisted pick publication records its signal-window coverage (`signal_window_coverage`, same transaction): `contiguous` or `gap` with missing sessions, non-session snapshot dates, and affected components (momentum 6, volume 5, fade-then-rechase 4 snapshot dates). Flag only; scores, exposure, and selection are unchanged, and older baskets read `not_captured` (GitHub issue #45). | Windows count snapshot dates, so missed sessions (18 in the live DB, incl. 2026-10-16..10-28) silently stretched momentum and the volume baseline. The flag makes that visible in `picks` output, `routine` stderr, `/api/picks/latest`, Strategy Playback, and the Evidence Console without rewriting evidence. |
| 2026-11-18 | Persisted `review` and `routine` refuse before any write or import when the review date already has a review from another signal date, or the signal basket was already reviewed against another review date (issue #41 follow-up). | Calendar changes and wrong-date reviews move the (signal, review) key, and `persist_review_bundle` would then add conflicting evidence and upsert over the review date's `weights` row. A persisted `review` on a non-session date is also refused, before the exact-key check (it would mark the basket's pilot session as evaluated with no outcomes). An existing exact-key review on a trading session reruns idempotently and `--dry-run` is never blocked. If `/routine` is refused, report and stop. |
| 2026-11-14 | New reviews append up to 5 reserved missed-mover rows for unpicked winners ranked in the signal-date top 20, after the 12 largest movers (`missed_top_mover_limit`, `near_cutoff_missed_mover_slots`). | Limit-up names ranked 190–500 filled all 12 rows (80 of 108 across reviews 130–139), hiding near-cutoff misses such as SELEC, GENIL, and IDGYO in review 139. Earlier reviews stay capped at 12 rows. |
| 2026-12-08 | `coverage.py` is a pinned dev/CI-only dependency (`requirements-dev.txt`, `coverage==7.18.0`); CI fails below `[tool.coverage.report] fail_under` in `pyproject.toml` (84, measured 85.7%). Supersedes the 2026-06-14 `trace`-module approach for gating (issue #70). | Runtime stays stdlib-only. Source dirs are listed so untested files report at 0%; subprocess-run scripts (`validate_docs_update.py`, `publish_capture.py`) show 0% because child processes are not measured. |

## Workflows

Document repeatable ways of doing things in this repo.

### Common Commands

- `git checkout -b <topic>`
- `git checkout main`
- `git merge <feature-branch>`
- `git push -u origin main`
- `D:\miniconda3\python.exe -m stock_expert routine`
- `D:\miniconda3\python.exe -m stock_expert download-ohlcv --tickers ADEL --days 30`
- `D:\miniconda3\python.exe -m stock_expert import-daily-csv --date 2026-04-05`
- `D:\miniconda3\python.exe -m stock_expert refresh-investing-csvs`
- `D:\miniconda3\python.exe -m stock_expert import-daily-folder --folder data\YYYYMMDD`
- `D:\miniconda3\python.exe -m stock_expert daily --date YYYY-MM-DD`
- `D:\miniconda3\python.exe -m stock_expert picks --date YYYY-MM-DD`
- `D:\miniconda3\python.exe -m stock_expert review --date YYYY-MM-DD`
- `D:\miniconda3\python.exe -m stock_expert coverage [--date YYYY-MM-DD] [--from YYYY-MM-DD]` (read-only gap report)
- `D:\miniconda3\python.exe -m unittest discover -s tests -v`
- Claude Code operator skills (the operator path): `/routine`, `/console`, `/refresh-data`, `/bist` in `.claude/skills/`
- Claude Code `/bist`: `.claude/skills/bist` (built-in browser pane, `publish_capture.py`, then `routine`, without the web app)
- Claude Code project subagents: `.claude/agents/se-*.md` (`se-explore` haiku and read-only, `se-implement` inherit, `se-strategy-review` opus, `se-ui-review` sonnet; reviewers have no edit tools)
- The Cursor and Codex overlays (`.cursor/`, `.codex/`, `plugins/`, `.agents/`) were removed on 2026-11-14 under GitHub issue #36; recover them from git history (the single deletion commit in the step 6 PR) if ever needed.
- Standing workflow rules: `docs/rules/workflow.md`

### Daily CSV Routine

When the user says "do the routine", use the four live root CSVs in `data\`, import a new snapshot run, initialize/read the bucketed-default pilot, compute the daily ranking, persist the prior-session review before the current picks, then report the existing picks-first display, score-ranked vs bucketed comparison, and downside-risk diagnostics.

When the user says "do the midday routine", explain that `midday-routine` was removed and run `review --dry-run` if they still want a non-mutating review check.

When the user requests any type of routine, assume the live root CSVs have already been refreshed up to the minute; do not ask whether the CSVs are current before running the requested routine.

After each actual `routine`, offer a DB-backed miss analysis and one or two concrete repo improvements based on the persisted review, recent misses, and active thresholds.

Live files:

- `data\fiyat.csv`
- `data\performans.csv`
- `data\teknik.csv`
- `data\temel.csv`

1. Replace the four live CSV files with current exports.
2. Run `D:\miniconda3\python.exe -m stock_expert routine` for the full flow.
3. The routine imports a new `snapshot_runs` row for today's date and uses the latest operational snapshot for output.
4. `routine` persists the prior review before current picks so pilot rollback is immediate, atomically stores operational picks plus both breadth-matched pilot baskets, and prints comparison/downside diagnostics.
5. Use `review --dry-run` for non-mutating review checks.
6. Run CLI commands from the repo root unless the package is installed in the active environment.

### Investing.com CSV Refresh

- `/bist` is the operator path when the four live files need updating and the persisted routine should follow: the Claude desktop app's built-in browser pane, `publish_capture.py` (which publishes through `publish_extracted_tables`), then `routine`. It does not launch the web app or standalone Edge/Chrome.
- Do not use `refresh-investing-csvs` or `scripts/investing_csv_extract.mjs` for `/bist`. That launcher is a separate Edge/Chrome process, not an embedded-browser adapter.
- Complete any site access challenge manually in the embedded browser. The workflow does not bypass it.
- Select Türkiye all shares, expand the equity-table footer `Daha Fazla` until it is gone, capture all four tabs, and replace no file unless the full bundle validates.
- The CLI browser profile persists under ignored `data/.investing-browser-profile/`.

### Strategy Comparison

- Use `--dry-run` for comparison runs; it must not write picks, signals, weights, or review rows.
- Use `review --dry-run` for non-mutating review checks.
- Use `routine` for the actual persisted review flow plus reporting-only diagnostics.

### Testing

- Run `D:\miniconda3\python.exe -m unittest discover -s tests -v` from the repo root.
- Current tests cover `routine` CLI wiring, trading-calendar helpers (`tests/test_trading_calendar.py`), review dry-run persistence boundaries, CSV import of `Gelir`/`F/K`, bounded technical/fundamental/setup-penalty scoring behavior, score-ranked default picks, bucketed comparison reporting, and Yahoo isolation.
- Ranking diagnostics depend on persisted `candidate_outcomes`; complete pilot evidence lives separately in `strategy_pilot_state`, `strategy_pilot_picks`, and `strategy_pilot_sessions`, where reviewed membership is immutable and incomplete price evidence remains visible.

### Git Workflow

- `main` is the stable branch and should match `origin/main`.
- Use a short topic branch for non-trivial work. Do not prefix with `codex/`. Do not add `docs/superpowers/` spec or plan files unless the user asks.
- Keep all related feature changes on the same branch, even when they span model logic, schema, CLI output, tests, docs, memory, and deployment notes.
- Merge a feature branch back into `main` only after behavior is trusted through tests and any relevant dry-run routine checks.
- After every completed development task, commit on a topic branch, push, and open a GitHub pull request. Do not wait to be asked. See `docs/rules/workflow.md`.
- Tiny typo-only edits may still go directly to `main` when the scope is a single obvious typo; everything else needs a PR.
- Push `main` after merges so GitHub remains the backup/source of truth.
- The old long-running `codex/add-indicators` branch has been merged and removed.

### Data Inputs

- Daily CSV inputs: `fiyat.csv`, `performans.csv`, `teknik.csv`, `temel.csv`
- Root live CSV inputs are ignored by git; durable import history lives in SQLite `snapshot_runs`.

## Repo Conventions

- Keep responses under 300 words.
- Do not modify `docs/scratch/*` during normal task work.
- Follow the existing docs and folder structure.
- Root guidance lives in `AGENTS.md`.
- Standing workflow (always PR, always project subagents): `docs/rules/workflow.md`.
- Feature docs live in `docs/features/`.
- Claude Code is the operator path. Project skills live in `.claude/skills/` (`/routine`, `/console`, `/refresh-data`, `/bist`) and project subagents in `.claude/agents/`.
- The docs Stop hook is registered in `.claude/settings.json` and runs `scripts/validate_docs_update.py` (`python "$CLAUDE_PROJECT_DIR/scripts/validate_docs_update.py"`). It gates `.claude/` and `scripts/`, except the per-machine `.claude/settings.local.json` and `.claude/launch.json`. Review it under `/hooks` in a Claude Code session after a hook definition change. See `docs/context/docs-stop-hook.md`.
- The Cursor and Codex overlays (`.cursor/`, `.codex/`, `plugins/`, `.agents/`) were removed on 2026-11-14 under GitHub issue #36; recover them from git history (the single deletion commit in the step 6 PR) if ever needed. The docs validator no longer gates those paths.

## Gotchas

- This workspace root is `C:\Users\burha\Documents\dev\stock expert`.
- The old path `C:\Users\burha\Documents\stock expert` is obsolete and should not be used for ongoing work.
- Some links in root docs may still point at the old absolute path and should be treated carefully if referenced directly.
- `STOCK_EXPERT_DB_PATH` overrides the default SQLite path when a task needs an explicit database target.
- `python` may not be on PATH in this workspace shell; use `D:\miniconda3\python.exe` for CLI runs.
- `import-daily-folder` requires the `--folder` flag; a positional folder path is rejected.
- Dated data folders can be ahead of the current calendar date, so verify the folder name and import snapshot date explicitly.
- Daily data folder names represent the target trading session for the picks; `import-daily-folder` stores the CSV contents under the previous trading session as `snapshot_date`/signal date and returns both dates.
- Dated archive folders under `data\YYYYMMDD` were legacy inputs; the default flow now uses root live CSVs and SQLite snapshot history.
- Current reads use the latest snapshot for each date, so multiple same-day imports can coexist while existing date-based commands keep working.
- A local `.env` can pin `STOCK_EXPERT_DB_PATH` and takes effect before branch-based default DB selection.
- `review --date YYYY-MM-DD` evaluates realized market data for that date against picks generated from the previous trading-session signal date.
- `--dry-run` is the safe path for old-strategy comparisons because normal `picks`/`review` mutate SQLite state.
- Review candidate recomputation must stay dry-run even during a persisted review; otherwise strategy changes can rewrite the historical pick basket before it is evaluated.
- Variable-date religious/exchange holidays must be recorded as exact dates from Borsa İstanbul's annual Pay Piyasası holiday table; fixed national holidays use recurring month/day rules. Add each new year when the December announcement appears (`docs/context/trading-calendar.md`), before the first variable holiday. Until then `routine` warns with `calendar_warnings`.
- Review 18 (signal 2026-04-23, review 2026-04-24) was recorded before 2026-04-23 became a closure and is no longer reachable by date lookup; the 2026-04-22 basket was never reviewed. That evidence stays as recorded. A persisted `review --date 2026-04-24` or historical `routine --date 2026-04-24` would review the 2026-04-22 basket and overwrite review 18's 2026-04-24 `weights` row, so the review evidence guard refuses it (as it refuses `review --date 2026-11-09`, whose 2026-11-06 basket review 136 already evaluated). Use `--dry-run`.
- Review 136 (signal 2026-11-06, review date 2026-11-07) is a known bad session: it measures the signal day's own close, not the 2026-11-09 trade. Baskets from snapshots 174 and 176 have no review.
- `snapshot_runs.imported_at` is UTC; local time is UTC+3.
- Review 89 (signal 2026-08-12, review 2026-08-13) is known Yahoo-priced evidence: 2026-08-13 had no daily-CSV run, only snapshot 122 (`yahoo_history_browser`, 8 tickers from `.test_tmp/aug13-yahoo-repair-bars.json`), and the old deny-list let it price the five picks and candidate outcomes. Baskets ranked in the ~10 sessions after 2026-08-13 (for example review 90's 2026-08-14 signals) also counted those 8 Yahoo bars in their price-history windows. That evidence stays as recorded. Since the allow-list fix, 2026-08-13 has no operational snapshot: a persisted `review --date 2026-08-13` passes the guard on the exact key and writes nothing new (pilot session for snapshot 120 already exists), but now reports 0 of 5 picks priced (`missing_price_outcomes`, `review_run_id: null` instead of 89); `review --date 2026-08-14` (signal 2026-08-13) finds no signal snapshot or picks and persists no review row.
- Workspace-local temp directories are safer than OS temp directories for tests in this environment.
- `.test_tmp/` is a local test artifact folder and should stay ignored.
- `frontend/scripts/dev.mjs` owns both start/reuse and the post-ready watchdog;
  production timing cannot be shortened below five minutes unless the explicit
  test/smoke guard `STOCK_EXPERT_WATCHDOG_ALLOW_SHORT=1` is present.
- Windows may reserve TCP ranges that cannot be bound even when no process owns
  the port. The web API therefore uses configurable `STOCK_EXPERT_API_PORT` with
  safe default `18765`; the development launcher, Vite proxy, docs, and run skill
  must stay aligned.
- The equity-table `Daha Fazla` control is the cursor-pointer footer row under
  the table whose visible text is exactly `Daha Fazla`. Do not click a
  navigation item that merely contains those words. Do not use
  `refresh-investing-csvs` for the `/bist` workflow.
- The LLM shadow arm (#66) runs only from `routine`; `picks`, `daily`, `review`, and every `--dry-run` path never call OpenRouter. The forward-only guard requires the target trade date to be strictly after the machine-local `date.today()`, so a historical or target-day `routine --date` skips with `historical_signal_date` (a stored run or identical-prompt copy is still reused; those only replay guarded calls).
- LLM rows never go into `picks`; they live in `llm_strategy_runs` and `strategy_pilot_picks`/`strategy_pilot_sessions` under `llm-rerank:<model>:<prompt version>`. The shadow pilot has no automatic promotion, rollback, or operational switch yet; its state stays `active`.
- `CliRoutineTests` uses the relative `data/test.db`; any new routine output that reads SQLite must be patched in its `setUp` or it creates that file in the repo.
- The literal `DOCS_NOT_NEEDED` token anywhere in `docs/tasks/current.md`
  switches the docs gate off for every change and makes the hook tests fail.
  That file must only describe the marker in words; put a real marker in the
  final assistant message instead.

## Data Sources And External Dependencies

- SQLite database: `data/stock_expert.db`
- CSV source files: `fiyat.csv`, `performans.csv`, `teknik.csv`, `temel.csv`
- GitHub remote: `https://github.com/beagle1903/stock-expert`
- OpenRouter chat completions (`https://openrouter.ai/api/v1/chat/completions`) for the optional LLM shadow arm (#66); needs `OPENROUTER_API_KEY`. See `docs/features/llm-strategy.md`.

## Open Questions

- Should old absolute-path links in docs be updated to the new workspace path?
- What project-specific lessons should be promoted here from future task work?

## Change Log For This File

Use this only for meaningful memory-management changes, not every repo change.

| Date | Update |
| --- | --- |
| 2026-04-09 | Created initial durable-memory file and seeded it with repo-specific context. |
| 2026-08-15 | Recorded the configurable safe web API port after Windows reserved the old `8765` default. |
| 2026-08-16 | Implemented and documented the launcher-owned five-minute post-boot watchdog. |
| 2026-09-16 | Recorded the Cursor operator overlay: project skills, stop-hook adapter, Codex leftover fallback. |
| 2026-09-16 | Recorded project subagents, preferred models, and fallback cascade. |
| 2026-09-17 | Recorded fade-then-rechase ranking penalty and split miss tags (#21). |
| 2026-09-17 | Dropped Codex-style branch names and spec/plan ceremony for new work. |
| 2026-09-17 | Recorded Yahoo secondary-path isolation and removal of `midday-routine` (#14). |
| 2026-09-17 | Removed redundant `openwiki/` generated wiki. |
| 2026-11-14 | Recorded the neutral docs-validator path and the Claude Code Stop hook (#36). |
| 2026-11-14 | Recorded the Claude Code skills (`/console` replaces `/run`) and `se-*` subagents (#36). |
| 2026-11-14 | Recorded the move of the Cursor always-on rules into `docs/rules/workflow.md` and `CLAUDE.md` (#36). |
| 2026-11-14 | Rewrote the commands list and repo conventions to Claude Code facts, marked the Cursor/Codex overlays as leftovers, and added the `docs/tasks/current.md` marker gotcha (#36). |
| 2026-11-14 | Recorded the removal of the Cursor and Codex overlay folders and their validator prefixes (#36). |
| 2026-09-18 | Recorded mandatory PR after every development task and always-dispatch project subagents. |
| 2026-10-06 | Recorded `/bist`: embedded-browser refresh, `publish_extracted_tables`, then `routine`, without the web app or standalone Edge/Chrome. |
| 2026-11-03 | Recorded the Claude Code `/bist` port and its viewport and saved-capture gotchas. |
| 2026-11-18 | Recorded the complete trading calendar, its source, the yearly update gotcha, and the review 18 caveat (#41). |
| 2026-11-20 | Recorded the operational snapshot allow-list and review 89 as known Yahoo-priced evidence. |
| 2026-12-06 | Recorded the `strategy_family` columns and the immutable insert-once `llm_strategy_runs` table (#66 step 1). |
| 2026-12-06 | Recorded the OpenRouter client, LLM settings, and `rerank-v1` prompt decisions (#66 step 2). |
| 2026-12-08 | Recorded the LLM pilot web API and Evidence Console view (#66 step 4). |
| 2026-12-09 | Recorded the read-only session coverage report and its routine warnings (#44). |
