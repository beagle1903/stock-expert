# Feature: Docker (issue #22)

Runs the CLI and the Evidence Console without a host Python or Node install, on the repo's own `data/` folder. Ranking, review, pilot, and schema behaviour are the same code.

## The rule that protects the database

**Never open the same database from the host and a container at the same time.** Run `down` before any host command that opens it, including `/routine`, `/bist`, and `/console`.

SQLite relies on file locks, and Windows and container locks do not see each other across the Docker Desktop bind mount (9p). Tested on 2026-12-26 with Docker 29.10.2 and a scratch database, one side holding a large open transaction:

| Holder | Other side | Result |
| --- | --- | --- |
| container | host reads, then writes | Both allowed. The host rolled back the container's live journal; the holder failed with `disk I/O error`. |
| host | container reads | `disk I/O error` in the container, and the host's later "successful" commit was only partly applied. |
| container | second container | Correctly refused with `database is locked`. |

Both host/container cases left a half-applied transaction that `PRAGMA integrity_check` still reported as `ok`, so this damage is silent. A read is enough to cause it. Do not switch the database to WAL either; WAL needs memory shared between all processes.

What guards it:

- `scripts/docker.ps1` refuses the live `data/` while the host API port is listening or a host `stock_expert` process runs, and refuses `cli` while the console container is up.
- `/routine`, `/bist`, and `/console` check for a running container first.
- `frontend/scripts/dev.mjs` refuses to start a host API beside a UI that the container serves.

Not guarded: a `python -m stock_expert ...` typed by hand on the host, `npm run dev` started by hand with a different `STOCK_EXPERT_UI_PORT` than the container, a plain `docker compose` command that skips the wrapper, or `-DataDir` pointing at a separate clone's `data/`.

## Commands

Start Docker Desktop, then from the repo root on `main`:

```powershell
.\scripts\docker.ps1 up
```

```powershell
.\scripts\docker.ps1 status
```

```powershell
.\scripts\docker.ps1 down
```

One-shots, with the console down. Arguments after `cli` go to `python -m stock_expert`:

```powershell
.\scripts\docker.ps1 cli routine
```

```powershell
.\scripts\docker.ps1 cli review --date 2026-04-21 --dry-run
```

The console is at `http://127.0.0.1:5173/`. Data & Runs works as on the host.

## Volume

The repo's `data/` folder (for example `D:\work\stock-expert\data`) is mounted at `/app/data`. It holds the four live CSVs, `stock_expert.db`, and `ticker_map.csv`, so host and container runs share one store. A missing folder is an error, not created.

`-DataDir <folder>` uses a scratch copy instead, as the separate Compose project `stock-expert-scratch`. Set `STOCK_EXPERT_UI_PORT` too if the live console is running.

## Database selection

The image has no `.git`, so branch-based selection cannot work there. `compose.yaml` always sets `STOCK_EXPERT_DB_PATH=/app/data/stock_expert.db`, and a host `.env` value does not change it. The entrypoint exits if that file is missing or empty instead of letting SQLite create one. To create one on purpose, pass `-e STOCK_EXPERT_ALLOW_NEW_DB=1` to a single `docker compose run`.

The wrapper uses the live `data/` only from `main`, so a feature branch cannot migrate the live schema.

## Which code is running

Images are tagged with the git commit, which Compose requires, so an older image is never picked up by default. `up` and `cli` always rebuild (cached when nothing changed), fetch `origin/main`, and refuse the live `data/` when the checkout is behind it or has uncommitted app changes; `-AllowStale` overrides that. If the fetch fails, it warns and uses the last known `origin/main`.

The commit is the first log line, an image label, and part of `status`. A container left running keeps its old code until the next `up`, so check `status` after pulling. Containers do not restart by themselves.

Old images stay on disk; `docker image ls "stock-expert-*"` lists them.

## Network

- `api` runs `web_api.py` on container loopback and owns the network namespace. `ui` joins it and runs `vite preview` on the built frontend, so the proxy settings in `vite.config.mjs` apply unchanged and the API sees the browser's `Host` and `Origin` (#47).
- Vite's `--host 0.0.0.0` in the `Dockerfile` is the only non-loopback listener. `compose.yaml` publishes it with a literal `host_ip: 127.0.0.1`. An occupied port is an error.
- `STOCK_EXPERT_UI_PORT` sets the published port, the container port, and the port the API trusts together. `STOCK_EXPERT_API_PORT` is internal; the API port is not published. Use `http://127.0.0.1:5173/api/...`.

## Images

- Bases are pinned by digest: Python 3.13 and Node 22 on Debian trixie. Bump the digests by hand for security fixes.
- Non-root users, `TZ=Europe/Istanbul` (market dates use the machine-local "today").
- `.dockerignore` is an allow-list. `.env`, `data/`, databases, `.git`, and the browser profile never enter the build.
- `OPENROUTER_API_KEY` and `STOCK_EXPERT_LLM_*` are passed at run time from the shell or `.env`. `docker inspect` and `docker compose config` show the key; validate with `docker compose config --quiet`.

## Speed

File access through the bind mount is slower than on the host. With a copy of the real database, `cli routine` usually took 39 to 50 seconds against about 40 on the host, but one of the runs took about 5 minutes for no known reason. Data & Runs stops a routine after 10 minutes, and that limit includes the LLM call.

## Host-only

CSV refresh (`/refresh-data`, `/bist`, `refresh-investing-csvs`), the browser profile, the Claude Code skills, and the launcher watchdog. The container uses CSVs already published to `data/`. Public or VPS hosting is out of scope (#24).

## Checks

`tests/test_docker_setup.py` pins the file rules without Docker. CI's `docker` job builds the images and runs `scripts/check_docker.py` on an empty scratch folder: image contents, user, timezone, database refusal, loopback publishing, and `Host`/`Origin`/JSON checks. It runs no routine.
