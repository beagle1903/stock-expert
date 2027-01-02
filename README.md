# Stock Expert

## Frontend Prototype

The approved dark Evidence Console lives in `frontend/`. Evidence panels read persisted loopback APIs (`/api/picks/latest`, reviews, strategy evidence, snapshots). Data & Runs executes the real persisted routine through the same loopback-only Python API.

```powershell
cd frontend
npm install
npm run dev
```

Open `http://127.0.0.1:5173/?view=runs`, review the resolved signal/trade dates and four CSV checks, then confirm the persisted routine. The button remains disabled when an input is missing, empty, or stale. In Claude Code, `/refresh-data` refreshes and validates the live CSV bundle before opening Data & Runs; `/console` only starts or reuses the app.

### Screenshots

**Today's Picks**: the ranked basket for the target trade date, per-pick signal evidence, exposure policy, and the last review.

![Today's Picks](docs/assets/screenshots/picks.png)

**Overview**: snapshot, signal/trade dates, exposure policy, last review outcome, and the run timeline.

![Overview](docs/assets/screenshots/overview.png)

**Reviews**: browse past signal baskets and replay each one against its exact snapshot and recorded outcome.

![Reviews](docs/assets/screenshots/reviews.png)

**Snapshots**: published import lineage, import health, and mapping failures.

![Snapshots](docs/assets/screenshots/snapshots.png)

**Strategy Lab**: pilot status, paired score-ranked vs bucketed comparison, and candidate cutoff evidence.

![Strategy Lab](docs/assets/screenshots/diagnostics.png)

**Data & Runs**: CSV readiness checks and the persisted routine launcher.

![Data & Runs](docs/assets/screenshots/runs.png)

Python CLI for BIST intraday idea generation and review.

Current runtime mode: daily CSV snapshots.

## Start Here

- How the strategy works, in plain language: [wiki page](https://github.com/beagle1903/stock-expert/wiki/How-the-strategy-works)
- Durable repo memory: [memory.md](memory.md)
- Current work: [open GitHub issues](https://github.com/beagle1903/stock-expert/issues)
- Project context: [docs/context/project.md](docs/context/project.md)
- Agent instructions: [AGENTS.md](AGENTS.md)
- Architecture: [docs/context/architecture.md](docs/context/architecture.md)
- Decisions: [docs/context/decisions.md](docs/context/decisions.md)

## Commands

Run these from the repo root.

```powershell
python.exe -m stock_expert import-daily-folder --folder data\20260414
python.exe -m stock_expert refresh-investing-csvs
python.exe -m stock_expert review --date 2026-04-21 --dry-run
python.exe -m stock_expert routine --date 2026-04-21
python.exe -m stock_expert daily --date 2026-04-14
python.exe -m stock_expert picks --date 2026-04-14
python.exe -m stock_expert review --date 2026-04-14
python.exe -m unittest discover -s tests -v
```

## Docker

Runs the CLI and the console without a host Python or Node install, on the same `data/` folder. Start Docker Desktop first. Never use the host and a container on the same database at the same time; see [docs/features/docker.md](docs/features/docker.md).

```powershell
.\scripts\docker.ps1 up
.\scripts\docker.ps1 down
.\scripts\docker.ps1 cli routine
```

## Tests

Run these from the repo root.

```powershell
python.exe -m unittest discover -s tests -v
```

### Coverage

`coverage.py` is a dev-only dependency; runtime stays stdlib-only. Install it once, then run the suite under it:

```powershell
python.exe -m pip install -r requirements-dev.txt
python.exe -m coverage run -m unittest discover -s tests
python.exe -m coverage report
```

The threshold lives in `[tool.coverage.report] fail_under` in `pyproject.toml` (90% of the `stock_expert` package), and CI enforces the same value. The frontend has no coverage gate.

## Data

- SQLite: `data/stock_expert.db` on `main`; branch-specific DBs on non-`main` branches unless `STOCK_EXPERT_DB_PATH` is set
- Local `.env` can set `STOCK_EXPERT_DB_PATH`, for example see [.env.example](.env.example)
- Daily CSV inputs: `fiyat.csv`, `performans.csv`, `teknik.csv`, `temel.csv`
- Optional ticker override map: `data/ticker_map.csv`

## Git Workflow

- `main` is the stable/default branch
- use short-lived feature branches for larger work, then merge back into `main`
- push `main` to GitHub after merges so the remote stays current
- remote repo: [beagle1903/stock-expert](https://github.com/beagle1903/stock-expert)

## Notes

- Feature docs live in [docs/features](docs/features)
- Scratch files live in [docs/scratch](docs/scratch) and should not be edited during normal task work
- Root guidance lives in [AGENTS.md](AGENTS.md)
