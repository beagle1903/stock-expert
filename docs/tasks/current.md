# Current Task

- Maintain a minimal working BIST CLI with:
  - `import-daily-csv`
  - `refresh-investing-csvs`
  - `routine`
  - `daily`
  - `picks`
  - `review`

## Constraints

- Keep outputs concise and structured
- Prefer simple solutions
- Avoid unrelated refactors
- Ask before adding dependencies or major architecture changes

## Done When

- Commands run end-to-end
- Review explains missed movers clearly
- Daily CSV import flow is available
- Live root CSV routine supports repeated same-day imports
- Rendered Investing.com tables can refresh all four live CSVs with cross-table coverage validation and rollback-safe publication
- Routine and `review --dry-run` behavior are covered by tests
- Snapshot and review persistence are atomic and idempotent
- Historical review evidence is point-in-time and immutable
- CI line coverage (`coverage.py`, dev-only) of the `stock_expert` package stays at or above the `fail_under` threshold in `pyproject.toml` (90%; measured 92.7% on 2026-12-13, issue #52)
- A full `routine` initializes the schema exactly once, and web API reads never initialize or migrate (#53)
- Imports refuse a bundle whose `fiyat.csv` Zaman market date differs from the signal date unless overridden, and stale rows never enter the snapshot (#46)
- `CliRoutineEndToEndTests` runs the real `routine` over two sessions against a temp database and generated CSVs: publication, review before the next basket, rerun idempotence of review evidence, and a write-free `review --dry-run` (#52)

## Bucketed-Default Pilot

- [x] Persist complete breadth-matched score-ranked and bucketed baskets
- [x] Use bucketed as the active default without changing candidate scoring
- [x] Freeze momentum/volume weights while the pilot is active
- [x] Count only complete paired review sessions
- [x] Roll back at a -3 percentage-point compounded edge
- [x] Decide promotion after 10 sessions using at least 6 wins and a +3-point edge
- [x] Apply terminal review decisions before persisting the next basket
- [x] Publish operational and paired pilot baskets atomically
- [x] Keep pre-start dates outside pilot evidence and evaluate sessions chronologically
- [x] Make reviewed baskets immutable and persist missing-price sessions as incomplete

## Frontend Prototype

- Dark Evidence Console implemented under `frontend/`. Every evidence panel reads live loopback APIs; the orphaned mock fixture is removed.
- Boot distinguishes loading, empty basket, and API error. Error copy is not the empty-basket message.
- GitHub issue #54: `App.tsx` is split into `src/views/*` and `src/components/*` and only wires navigation, the URL, and data hooks; `?review=` and `?snapshot=` make the selected review or snapshot linkable. Render tests cover the boot error, loading, and empty-basket states.
- GitHub issue #82: the Snapshots mapping-failures list keys rows by position plus name, so repeated stored names render without React duplicate-key warnings; a render test in `frontend/tests/view-render.test.mjs` covers it. Other console lists keyed by display text hold distinct values (fixed notice strings, one calendar warning per year, distinct dates). Why the importer stores repeats is not investigated.
- Responsive browser and design QA are recorded in `frontend/design-qa.md`.
- Python strategy and SQLite behavior are unchanged.
- Data & Runs now has a loopback-only persisted routine launcher with holiday/missed-day routing, CSV readiness checks, confirmation, progress, and result IDs.
- The Claude Code `/console` skill starts or reuses the web app, waits for the watchdog, and opens it in the Claude desktop app's built-in browser pane.
- Claude Code project skills in `.claude/skills/` are the current operator path: `/routine`, `/console`, `/refresh-data`, and `/bist`. The Cursor and Codex overlays (`.cursor/`, `.codex/`, `plugins/`, `.agents/`) were removed on 2026-11-14 under GitHub issue #36 and exist only in git history.
- GitHub issue #32: the `/bist` skill refreshes the four Investing.com CSVs in the built-in browser pane, publishes a validated bundle, then runs `routine`, and does not start the web app.
- `.claude/skills/bist/` ports `/bist` to Claude Code using the desktop app's built-in browser pane. Capture and validation were exercised against the live site (662 rows per table), and the full skill (publish plus `routine`) was run end to end from Claude Code on 2026-11-14.
- GitHub issue #36 (remove `.cursor/` and `.codex/` after migrating to Claude Code), step 1: the docs validator now lives at `scripts/validate_docs_update.py`, Claude Code runs it as a Stop hook from `.claude/settings.json`, and the Cursor adapter and Codex hook call the new path. See `docs/context/docs-stop-hook.md`.
- GitHub issue #36, step 2: `.claude/skills/` now also holds `/routine`, `/refresh-data`, and `/console` (Cursor's `/run`, renamed to avoid Claude Code's built-in `run` skill), and `.claude/agents/` holds the four `se-*` subagents. `tests/test_project_skills.py` and the Claude Code cases in `tests/test_project_subagents.py` pin them. The three new skills have not been run end to end from Claude Code yet. Always-on rules, the remaining doc updates, and the folder deletion are later steps.
- GitHub issue #36, step 3: the three Cursor always-on rules (always open a PR, always dispatch project subagents, subagent roster/cascade/reporting) now live in `docs/rules/workflow.md` in Claude Code terms, and `CLAUDE.md` states both standing rules because it is the file Claude Code always loads. `ClaudeCodeStandingRulesTests` in `tests/test_project_subagents.py` pins them. The `.cursor/rules/*.mdc` copies stay until the folder deletion step.
- GitHub issue #36, step 4: the test suite no longer reads `.cursor/` or `.codex/`. `scripts/validate_docs_update.py` itself now falls back to the last assistant entry of `transcript_path` for the docs-not-needed marker (previously only the Cursor adapter did), `tests/test_docs_stop_hook.py` covers that with Claude Code Stop payloads, and `tests/test_project_subagents.py` pins the `.claude/agents/` instructions with phrase needles instead of comparing them to the Cursor copies. The folders themselves stay until the deletion step.
- GitHub issue #36, step 5: the documentation now describes Claude Code as the only operator path. The hook doc was renamed to `docs/context/docs-stop-hook.md`, `docs/context/codex-commands.md` and `docs/context/cursor-operator.md` carry a "Historical" banner, and the remaining Cursor and Codex descriptions sit under clearly labelled leftover or retired sections that step 6 deletes together with `.cursor/`, `.codex/`, `plugins/`, and `.agents/`. `docs/superpowers/*` and dated decision or change-log rows are left as written.
- GitHub issue #36, step 6: `.cursor/`, `.codex/`, `plugins/`, and `.agents/` are deleted, and `scripts/validate_docs_update.py` no longer gates `.codex/` or `.cursor/` paths or dead-code checks `.cursor/hooks/`. `tests/test_project_skills.py` asserts the four folders stay absent, and `tests/test_docs_stop_hook.py` asserts their paths are no longer gated. Issue #36's work is complete apart from operator-side checks: a live Stop hook block observed in a real Claude Code session, and running `/routine`, `/console`, and `/refresh-data` once end to end.
- Single agent source (branch `docs/single-agent-source`): `AGENTS.md` is the one tool-neutral instruction file (read order, delivery workflow, change discipline, subagent policy); `CLAUDE.md` imports it with `@AGENTS.md` and keeps only skills, hooks, browser, and the `se-*` model mapping/cascade; commands and architecture moved to `docs/conventions.md`; `docs/rules/*.md`, the skill preflights, and `memory.md` point to `AGENTS.md`. `AgentInstructionSourceTests` in `tests/test_project_subagents.py` pins the split. The `coverage` command and `/api/coverage` lines from #74 live in `docs/conventions.md`.
- Reviews load persisted history and selectable historical outcomes from SQLite and refresh after a successful routine; compact date navigation, older/newer controls, and a detail-first narrow layout keep the history usable.
- Data & Runs no longer includes the UI-only Presentation states preview controls.
- The Claude Code `/refresh-data` skill publishes a validated BIST CSV bundle and hands successful refreshes to the direct `?view=runs` web entry point without running the routine.
- The web-app launcher behind `/console` (`frontend/scripts/dev.mjs`) starts only missing UI/API components, retains component pids and ignored logs, and requires a launcher-owned five-minute post-boot watchdog result for both new and reused processes.

## Active Enhancement

- GitHub issue #22 (Docker) is on `claude/dockerize-console-5314f9`: images
  and a wrapper for the CLI and the Evidence Console on the repo `data/`
  folder. The API stays on container loopback and only the UI port is
  published, on `127.0.0.1`. Python and SQLite behavior are unchanged. See
  `docs/features/docker.md`.

- GitHub issue #100 (market-date fields in Snapshots) is on
  `claude/intelligent-proskuriakova-f64a5a`: the snapshots API and view show
  the stored market date, stale rows skipped, and market-date override
  read-only. NULL shows as `not recorded`. No schema, import, or ranking
  change. See `docs/features/dashboard.md`.

- GitHub issue #98 (outcomes below rank 50) is on
  `claude/admiring-leakey-8fae6c`: new persisted reviews also store every
  ranked candidate below rank 50 in `deep_candidate_outcomes`
  (`user_version` 4). Only `variant_comparison` and `cap_comparison` read it;
  older reviews are not backfilled. Selection, weights, the pilot, and every
  top-50 statistic are unchanged. See `docs/features/review.md`.

- GitHub issue #91 (bucket slot allocations) is on
  `claude/bucket-allocation-variants-a4d558`: `variant_comparison` in
  `routine` and `review --dry-run` adds reporting-only 1/2/2 and 0/3/2
  baskets, paired with the operational 2/2/1. Selection is unchanged. See
  `docs/features/review.md`.

- GitHub issue #93 (capped vs full 5-pick basket) is on
  `claude/issue-93-cap-comparison-270bed`: `routine` and `review --dry-run`
  print a reporting-only `cap_comparison` with history by cap reason. The
  cap, exposure, scores, and selection are unchanged. See
  `docs/features/review.md`.

- GitHub issue #42 (universe benchmark) is on `claude/universe-benchmark-854684`:
  new persisted reviews store the equal-weight universe mean, median, and
  size of the review-date snapshot once, in the review transaction
  (`review_universe_benchmarks`, triggers block edits); older reviews read
  `not_captured`. `/api/strategy-evidence` and the Strategy Lab show
  excess return per review and per window, and a 20-session
  mean-excess guardrail for the promoted bucketed strategy flags in the
  Strategy Lab and `routine` output only. Picks, ranking, baskets, and the
  LLM shadow pilot are unchanged. See `docs/features/review.md`.

- GitHub issue #44 (session coverage report) is on `session-coverage-report`:
  a read-only `coverage` CLI command, `GET /api/coverage`, and a "Session
  coverage" panel in Data & Runs list trading sessions with no operational
  snapshot before the report date, pick-owning baskets with no review
  (reason `unreviewed`, `pending`, `superseded` against the newest
  operational snapshot review reads, or `non_session`, with signal and
  target trade dates kept distinct), operational snapshots stored under non-session dates, and
  calendar warnings. `routine` adds at most two stderr warnings after its
  review step: a missing previous-session snapshot and an unreviewed latest
  reviewable basket; a failing check only prints a warning. Review, ranking,
  picks, and stdout are unchanged. See
  `docs/features/session-coverage.md`.
- GitHub issue #77 (follow-up to #44) is on `strategy-lab-missing-sessions`:
  `/api/strategy-evidence` returns `window.sessionSpan` with the count and
  dates of BIST sessions in each window's span that have no operational
  snapshot, computed read-only on request; Strategy Lab shows the count and a
  degraded-evidence notice when it is above zero.
- GitHub issue #66 (LLM strategy mode) step 4 is on `llm-evidence-console`:
  read-only `GET /api/llm-pilot` (pilot list, selected pilot, paired
  evidence matching `LLM Shadow Pilot:`, and up to 60 published run
  sessions with `awaiting_review` / `complete` / `incomplete` / `unpaired`
  pair status) and `GET /api/llm-pilot/runs/{id}` (call metadata, LLM picks
  with stored rationales, quant control, stored reasoning; never the raw
  response or request messages), plus the `LLM Pilot` Evidence Console view
  (`?view=llm`). Unreviewed snapshots that can never be reviewed
  (superseded same-day, or published after the signal date was reviewed)
  are hidden and flagged `superseded` in run detail. See
  `docs/features/llm-strategy.md` and `docs/features/dashboard.md`.
  Known follow-up: step 3 could skip the LLM publication when a review
  already exists for the signal date, since those baskets are never
  reviewed.

- GitHub issue #66 (LLM strategy mode) step 3 (merged) was `llm-shadow-pilot`:
  `routine` (only) runs the forward-only shadow arm. After the operational
  basket is chosen it calls `run_rerank` outside the transaction on the top
  30 ranked candidates, then publishes the `llm_strategy_runs` row and an
  `llm-rerank:<model>:<prompt version>` pilot (quant control plus
  `llm_rerank` for an `ok` run) in the signal-publication transaction. Skip
  reasons (`missing_api_key`, `empty_basket`, `historical_signal_date`,
  `reviewed_session`, `runner_exception`, `publication_failed`) store
  nothing; a stored run is reused without a call, and a same-day
  re-import with an identical prompt copies the earlier `ok`/`invalid`
  answer into a new row (`reused_identical_prompt`) instead of re-rolling. Review writes the LLM
  pilot sessions in the same transaction (no promotion logic), and
  `routine` prints `LLM Shadow Pilot:`. See
  `docs/features/llm-strategy.md`.
  Known follow-ups: `upsert_signals` commits before the model call (up to
  360 s by default, 420 s cap since 2026-12-09), so the pre-existing two-transaction split between signals and the
  publication is wider; the LLM pilot state weights are metadata read at
  publication time, not inputs to the model; "today" in the forward-only
  guard is the machine-local date, not Istanbul time.

- GitHub issue #66 step 2 (merged) was `llm-openrouter-client`:
  a stdlib OpenRouter client (`stock_expert/openrouter.py`), LLM settings
  (`STOCK_EXPERT_LLM_MODEL`, default `nvidia/nemotron-3.5-super-vl:free`;
  optional `OPENROUTER_API_KEY`; timeout, max-tokens, attempt, and
  total-deadline knobs that warn and fall back to defaults when invalid),
  and `stock_expert/llm_strategy.py` with the `rerank-v1` prompt, strict
  response schema, validator, and `run_rerank`, which returns an unsaved
  `LlmStrategyRunRecord` after in-call retries. See
  `docs/features/llm-strategy.md`. Step 1 (merged to `main`) was schema
  only: `picks`, `strategy_pilot_picks`, and `strategy_pilot_sessions`
  carry `strategy_family` (`quant` today; existing rows backfill to `quant`),
  and the new immutable, insert-once `llm_strategy_runs` table records each
  LLM call without any API key. The LLM arm is a forward-only shadow pilot:
  quant ranking, picks, reviews, pilot evaluation, CLI output, and API
  responses are unchanged. Step 3 constraints from the strategy review: keep LLM baskets out of
  `picks` (its key, delete, review, and API reads have no family filter);
  give the LLM arm its own `pilot_name` and state row instead of sharing
  `bucketed-default-v1`, and derive session `strategy_family` from the
  basket; call OpenRouter outside the publication transaction and retry
  before the insert (an `error` row is permanent for that key); keep
  `--dry-run` offline; consider a `BEFORE DELETE` trigger and a stored
  prompt-hash mismatch error on rerun.

- GitHub issue #45 (signal windows silently span missing sessions) is on
  `signal-window-gaps`. Each persisted publication records its
  signal-window coverage, and a gap is shown as degraded evidence in CLI
  output, the APIs, and the Evidence Console. Scores, exposure, and
  selection are unchanged, and older baskets read `not_captured`.

- GitHub issue #41 (complete the BIST trading calendar) shipped on `main`
  via [PR #60](https://github.com/beagle1903/stock-expert/pull/60) and is
  closed. Fixed national holidays are recurring closures,
  28 October is a recurring half day, 2026 variable dates come from Borsa
  İstanbul notice 41625, half days moved out of `services.py`, and an
  unconfirmed year warns in `routine` and the Data & Runs preview. 2027
  variable dates come from notice 54724 (2026-12-22, issue #104). See
  `docs/context/trading-calendar.md`. Ranking and stored evidence are
  unchanged. A review evidence guard makes persisted `review` and
  `routine` refuse, before any write or import, a run whose review date or
  signal basket already has a review under a different key.

- Live Evidence Console honesty (remove mock fixture, distinguish boot
  error vs empty basket, drop hardcoded ticker default) is on
  `live-evidence-panels` for GitHub issue #13. See
  `docs/tasks/live-evidence-panels.md`. Python ranking, review, import,
  and SQLite strategy stay unchanged.
- Import canonical source symbol/code, keep `ticker_map.csv` as fallback
  shipped on `main` via
  [PR #29](https://github.com/beagle1903/stock-expert/pull/29). GitHub issue
  #12 is closed. Ranking, picks, review, and latest-picks selection stay
  unchanged.
- Workflow docs for mandatory PRs and always-dispatch project subagents
  shipped on `main` via
  [PR #27](https://github.com/beagle1903/stock-expert/pull/27). GitHub issue
  #26 is closed. Canonical rule: `docs/rules/workflow.md`.
- Fade-then-rechase penalty and miss tags shipped on `main` via
  [PR #23](https://github.com/beagle1903/stock-expert/pull/23). GitHub issue
  #21 is closed. See `docs/tasks/fade-then-rechase.md`.
- Snapshots API (`/api/snapshots/history`, `/api/snapshots/{id}`) and the
  read-only Evidence Console Snapshots view shipped on `main` via
  [PR #19](https://github.com/beagle1903/stock-expert/pull/19). GitHub issue
  #11 is closed. Verification is in
  `docs/tasks/data-quality-snapshot-history.md`.
- Spec: `docs/superpowers/specs/2026-09-16-data-quality-snapshot-history-design.md`.
- Plan: `docs/superpowers/plans/2026-09-16-data-quality-snapshot-history.md`.
- Implementation notes: `docs/tasks/data-quality-snapshot-history.md`.
- Basic GitHub CI now gates pull requests and `main` with Python tests plus
  a frontend type-check (`npm run typecheck`, GitHub issue #49), frontend
  tests and a production build; deployment is intentionally deferred.
- Optional Yahoo path and `midday-routine` removal shipped on `main` via
  [PR #25](https://github.com/beagle1903/stock-expert/pull/25). GitHub issue
  #14 is closed. See `docs/features/download-ohlcv.md`.
- Removed redundant `openwiki/` generated wiki; `docs/` is the source of truth.
