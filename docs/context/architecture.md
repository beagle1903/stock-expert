# Architecture

- `stock_expert/cli.py`: command routing
- `stock_expert/services.py`: `daily`, `picks`, `review` orchestration
- `stock_expert/daily_csv.py`: imports the daily CSV snapshot files
- `stock_expert/investing_csv.py`: validates (including the stale-page check, #114) and rollback-safe publishes the four rendered Investing.com table extracts
- `scripts/investing_csv_extract.mjs`: drives a dedicated Edge/Chrome session through the browser debugging protocol without a third-party browser dependency
- `stock_expert/trading_calendar.py`: shared BIST equity-session routing: recurring national closures, confirmed per-year variable closures and half days, and the unconfirmed-year warning (see `docs/context/trading-calendar.md`)
- `data/ticker_map.csv`: collision-free company-name to ticker fallback used during import when a source symbol/code is missing or invalid
- `stock_expert/signals.py`: momentum, volume spike, risk classification
- `stock_expert/signal_window.py`: per-component signal-window lookbacks and the calendar check that records missing sessions and non-session snapshot dates for each published basket
- `stock_expert/database.py`: SQLite schema and persistence
- `stock_expert/models.py`: domain models
- `stock_expert/config.py`: paths and thresholds
- `stock_expert/web_api.py`: loopback-only routine preview/execution adapter around the existing CLI
- `stock_expert/yahoo.py`: optional Yahoo OHLCV downloader; CSV export under `data/` except live CSVs; SQLite import publishes `yahoo_ohlcv` snapshots
- `stock_expert/datastore.py`: reads hand-downloaded Borsa İstanbul DataStore files and captures open-to-close evidence (`import-datastore-prices`); never goes online
- `scripts/validate_docs_update.py`: docs-update validator run by the Claude Code Stop hook; see `docs/context/docs-stop-hook.md`
- `Dockerfile`, `compose.yaml`, `scripts/docker.ps1`, `scripts/docker_entrypoint.py`: containers for the CLI, API, and console on the repo `data/` folder; `scripts/check_docker.py` is their CI smoke check. See `docs/features/docker.md`
- `.claude/settings.json`: registers the project `Stop` hook that runs the validator
- `.claude/skills/bist/`: Claude Code `/bist` skill for the desktop app's built-in browser pane; `publish_capture.py` validates and publishes a saved capture, then the skill runs `routine` and analyses the review's misses from `miss_analysis.py`, a read-only JSON report of stored rows (#118)
- `.claude/skills/routine/`, `.claude/skills/console/`, `.claude/skills/refresh-data/`: Claude Code operator skills for the persisted routine, the web app launch with its watchdog, and the validated CSV refresh with Data & Runs handoff
- `.claude/agents/se-*.md`: Claude Code project subagents (`se-explore`, `se-implement`, `se-strategy-review`, `se-ui-review`)
- `.github/workflows/ci.yml`: pull-request and `main` checks for the Python suite under a `coverage.py` line-coverage gate on the `stock_expert` package (`fail_under = 90` in `pyproject.toml`, #52) plus frontend tests and production build
- `frontend/`: React/Vite Evidence Console with live persisted APIs for all Evidence Console panels
- `frontend/src/data/dashboardRepository.ts`: dashboard adapter for the latest persisted review, historical review summaries, selected review detail, and captured missed-mover evidence
- `frontend/src/data/strategyPlaybackViewModel.mjs`: explicit partial and unavailable playback evidence messaging
- `frontend/src/data/routineRepository.ts`: typed HTTP adapter for routine preview/execution
- `frontend/scripts/dev.mjs`: start/reuse owner for hidden UI/API processes, ignored logs, pid files, and the post-boot observation lifecycle
- `frontend/scripts/watchdog.mjs`: injectable five-minute liveness, proxy, dashboard-semantic, and runtime-log monitor with operator summaries

## Frontend Boundary

- Presentation components consume `DashboardData` instead of importing Python or SQLite concerns.
- The latest review, pick outcomes, and captured missed movers are read from SQLite through `GET /api/reviews/latest`; historical summaries use `GET /api/reviews/history`, and selected immutable detail uses `GET /api/reviews/{id}`. Picks, diagnostics, exposure, snapshot, and timeline panels remain persisted evidence from the picks endpoint.
- `GET /api/strategy-evidence` provides bounded read-only Strategy Lab aggregates from review-owned candidate outcomes, immutable pilot sessions, and exact signal snapshots. It accepts 5/10/20/all windows plus an optional end review date and does not invoke ranking or selection logic. Its `factorEvidence` section (#43) reports per-field rank IC, hit rate and rank-band returns as descriptive evidence.
- `GET /api/strategy-playback/{review_id}` returns one review-owned operational basket, exact signal snapshot context, stored strategy metadata, paired pilot arms, and eventual outcome without recomputation or latest-snapshot fallback.
- `GET /api/snapshots/history` lists every published `snapshot_runs` row newest-first (including pick-less imports). `GET /api/snapshots/{id}` returns captured provenance, mapping-failure names, and prior-snapshot comparison by `id < selected`. Both return `marketDate`, `skippedStaleCount`, and `marketDateOverride`, each null when its column is NULL (#100). These routes do not invoke ranking; `/api/picks/latest` still selects the newest snapshot that owns picks.
- A successful web routine reloads the dashboard adapter so the Reviews screen reflects the newly persisted review without a page refresh.
- Data & Runs is the only mutating web surface. Its local API invokes `python -m stock_expert routine` without changing strategy or SQLite semantics.
- The dashboard does not expose order execution, live quotes, portfolios, forecasts, or target prices.

## Persistence

- SQLite tables: `snapshot_runs`, `snapshot_mapping_failures`, `stocks`, `signals`, `picks`, `weights`, `market_snapshots`, `review_runs`, `review_pick_results`, `review_missed_mover_results`, `candidate_outcomes` (owned by a review via NOT NULL `review_run_id`; `candidate_outcomes_orphans` exists only on upgraded DBs that had unowned rows, issue #51), `deep_candidate_outcomes` (outcomes below rank 50, insert-once per review and read only by the dry-run comparisons, issue #98), `strategy_pilot_state`, `strategy_pilot_picks`, `strategy_pilot_sessions`, `signal_window_coverage`, `review_universe_benchmarks` (insert-once per review, issue #42)
- `snapshot_runs` stores each live CSV import; market rows, signals, and picks reference a snapshot id
- Date-based operational reads allow-list `daily_csv` and `legacy` snapshot runs (`OPERATIONAL_SNAPSHOT_SQL`), so Yahoo backfill (`yahoo_ohlcv`), ad-hoc repair runs (`yahoo_history_browser`), and any future label cannot enter ranking or review price windows
- Daily snapshot publication is one transaction covering the run, market rows, price rows, and optional captured provenance (`provenance_captured=1` plus up to 50 mapping-failure names). `create_snapshot_run` and other non-CSV paths leave provenance uncaptured.
- Review runs, resulting weights, pick results, and candidate outcomes are persisted as one idempotent transaction
- Captured missed movers join that review transaction; their ordered classification and attribution are immutable on rerun, while a review-level flag keeps legacy and captured-empty states distinct
- Signals, operational picks, both pilot baskets, and the basket's `signal_window_coverage` row share one signal-publication transaction
- Pilot pick outcomes, paired session summaries, and active-state evaluation join the same review transaction when operational picks are reviewable; missing-price reviews persist an idempotent incomplete pilot session
- `strategy_pilot_state` owns the fixed pilot weights and terminal decision; `strategy_pilot_picks` owns complete signal-time arm membership and realized outcomes; `strategy_pilot_sessions` owns equal-weight arm summaries
- Review identity is database-enforced by unique signal/review dates; candidate evidence and reviewed pilot basket membership are immutable
- SQLite foreign-key enforcement is enabled for declared ownership relationships
- Schema creation and every migration (including the `PRAGMA user_version` rebuilds) run only in `init_db`, called once per process: by `cli.main` before dispatch for every command that touches SQLite (all except `refresh-investing-csvs` and `download-ohlcv` without `--import-db`) and by `RoutineApiServer.__init__` at API start. Getters, writers, services, and web loaders assume the schema is current and never migrate, so a read-only GET cannot rewrite a table. Code or tests that build their own database call `init_db` first (issue #53).
