# Conventions

Commands, architecture invariants, and code conventions for every coding agent. Linked from `AGENTS.md`, which holds the workflow rules.

## Commands

Run Python commands from the repo root. There are no third-party Python dependencies (stdlib + SQLite, Python ≥ 3.11).

```powershell
python.exe -m stock_expert routine                       # full persisted flow: import live CSVs, review prior session, persist picks
python.exe -m stock_expert review --date 2026-04-21 --dry-run   # non-mutating review check
python.exe -m stock_expert import-daily-folder --folder data\20260414   # --folder flag is required
python.exe -m stock_expert refresh-investing-csvs
python.exe -m stock_expert daily --date 2026-04-14
python.exe -m stock_expert picks --date 2026-04-14
python.exe -m stock_expert coverage --date 2026-04-14   # read-only: missing sessions, unreviewed baskets, non-session snapshots
```

Tests (unittest, no pytest):

```powershell
python.exe -m unittest discover -s tests -v              # full suite
python.exe -m unittest tests.test_services -v            # one module
python.exe -m unittest tests.test_cli.CliTests.test_routine_reviews_before_persisting_current_picks -v   # one test
python.exe -m unittest tests.test_cli.CliRoutineEndToEndTests -v   # real routine, two sessions, temp DB
```

Coverage (dev/CI only; `python.exe -m pip install -r requirements-dev.txt` once). CI fails below `fail_under` (90%) for the `stock_expert` package (#52):

```powershell
python.exe -m coverage run -m unittest discover -s tests
python.exe -m coverage report
```

Frontend (`frontend/`, Node 22 in CI):

```powershell
npm ci           # or npm install when changing dependencies
npm run dev      # starts/reuses Vite (5173) + Python API (18765) via scripts/dev.mjs
npm test         # node --test tests/*.test.mjs
npm run typecheck  # tsc --noEmit -p tsconfig.json (strict; covers src/**/*.ts(x) and the .d.mts view-model declarations)
npm run build
```

`typescript`, `@types/react`, `@types/react-dom`, `vite` and `@vitejs/plugin-react` are dev dependencies; CI's `frontend-checks` job runs `npm run typecheck` before tests and build, so a type error fails the PR (#49).

Docker (`docs/features/docker.md`, #22): `scripts/docker.ps1 up | down | status | cli <args>`. Run `down` before any host command that opens the database.

Environment: `STOCK_EXPERT_DB_PATH` (also settable in `.env`) overrides the DB; `STOCK_EXPERT_API_PORT` changes the API port (launcher and Vite proxy read it together); `STOCK_EXPERT_UI_PORT` changes the UI port (default `5173`; Vite, the launcher, and the API's `Host`/`Origin` check must all see it, #47); `STOCK_EXPERT_PYTHON` picks the Python the launcher uses (default: `python` on `PATH`, `python3` outside Windows). Tracked files use `python` on `PATH`, `sys.executable`, or repo-relative paths, never a machine-specific interpreter or user folder; `tests/test_portable_paths.py` enforces this outside `docs/superpowers/` and `docs/scratch/` (#48).

## Architecture

- `stock_expert/cli.py` routes commands; `services.py` orchestrates `daily`, `picks`, `review`, and `routine`. `signals.py` scores; `pilot.py` runs the bucketed-default pilot arms alongside operational picks.
- Inputs are four live CSVs in `data/` (`fiyat.csv`, `performans.csv`, `teknik.csv`, `temel.csv`, git-ignored). `daily_csv.py` imports them as a `snapshot_runs` row; `investing_csv.py` validates and publishes refreshed Investing.com extracts all-or-nothing. `data/ticker_map.csv` is a name→ticker fallback.
- Dates: a data folder's name is the target trade day; its contents are stored under the previous BIST work day as the signal/snapshot date (`trading_calendar.py`). Keep signal date and trade date distinct everywhere, including the UI.
- `yahoo.py` downloads optional OHLCV backfill as `yahoo_ohlcv` snapshots; date-based operational reads allow-list only `daily_csv` and `legacy` snapshot runs, so Yahoo data (any other `source_label`) never enters ranking or review.
- `datastore.py` imports local Borsa İstanbul DataStore files as open-to-close evidence only (`bist_datastore` runs, outside the same allow-list).
- `database.py` owns the schema. Key invariants:
  - Snapshot publication (run, market rows, prices, provenance) is one transaction.
  - `routine` persists the prior-session review **before** current picks. Review, weights, pick results, candidate outcomes, missed movers, and pilot outcomes commit as one idempotent transaction; review identity is unique on signal/review dates, and reviewed evidence is immutable on rerun.
  - Signals, operational picks, and both pilot baskets share one signal-publication transaction.
  - `--dry-run` must not write picks, signals, weights, or review rows.
- Default DB is `data/stock_expert.db` on `main`; non-`main` branches get branch-specific DBs unless `STOCK_EXPERT_DB_PATH` is set.
- `web_api.py` is a loopback-only adapter. Read endpoints (`/api/picks/latest`, `/api/reviews/*`, `/api/strategy-evidence`, `/api/strategy-playback/{id}`, `/api/snapshots/*`, `/api/coverage`) never invoke ranking. The only mutating surface is Data & Runs, which shells out to `python -m stock_expert routine`.

## Frontend conventions

- Layering: `src/domain/*` types → `src/data/*Repository.ts` (HTTP adapters) and `*ViewModel.mjs` (pure, unit-tested by `frontend/tests`) → `src/hooks/*` → `src/views/*` (one per nav entry) built from `src/components/*` → `App.tsx`, which only wires navigation, the URL, and data hooks. Shared number/date formatting is in `src/format.ts`; the nav list is in `src/navigation.ts`. Components consume view models, never Python/SQLite concerns.
- Render tests (`frontend/tests/view-render.test.mjs`) load `.tsx` through Vite's `ssrLoadModule` and render with `react-dom/server`; no DOM or test-renderer dependency.
- `scripts/dev.mjs` + `scripts/watchdog.mjs` own process start/reuse, pid/log files in `.test_tmp/`, and a ≥5-minute post-boot health observation.
- UI direction (see `frontend/AGENTS.md`): dark Evidence Console, select-and-inspect, only show metrics backed by persisted entities; show empty/partial/unavailable states when evidence can be absent.
