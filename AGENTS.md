# AGENTS.md

The single source of agent instructions for this repo. Every coding agent (Claude Code, Cursor, Codex, others) follows it. Precedence: the user's request > this file > any tool-specific file (e.g. `CLAUDE.md`).

## What this is

Stock Expert is a Python CLI that ranks BIST (Borsa Istanbul) buy-at-open / sell-at-close ideas from end-of-day CSV snapshots and reviews them the next session. It writes structured outputs to SQLite, not advice. `frontend/` is a read-only React "Evidence Console" over a loopback Python API. Stdlib only, Python ≥ 3.11.

## Read order

1. `AGENTS.md` (this file)
2. `memory.md`: decisions and gotchas that are expensive to rediscover
3. Open GitHub issues (`gh issue list`): the current work
4. `docs/context/project.md`
5. `docs/conventions.md`: commands, architecture invariants, code conventions

Then as needed: `docs/context/architecture.md`, `docs/context/decisions.md`, `docs/features/*`, `docs/tasks/backlog.md`, and `frontend/AGENTS.md` for UI work.

## Delivery workflow

- GitHub issues are the requirement tickets. Update or create one when work starts, ships, or the spec changes; do not close or rewrite an issue whose work has not started.
- Work on a short topic branch. No `codex/` prefix; no `docs/superpowers/` spec or plan files unless asked.
- After every completed development task, including small and docs-only ones, commit, push, and open a GitHub pull request without waiting to be asked; the body has a Summary and a Test plan. Return the PR URL. Only a single obvious typo fix may go straight to `main`.
- CI (`.github/workflows/ci.yml`) runs the Python suite and the frontend tests and build on every PR and on `main`; keep it green.
- After every development change, update the relevant Markdown in `docs/features/`, `docs/context/`, `docs/tasks/`, or `memory.md`. Say `DOCS_NOT_NEEDED: <reason>` in the final response only when docs are deliberately unnecessary; `scripts/validate_docs_update.py` enforces this (see `docs/context/docs-stop-hook.md`).
- Feature specs and implementation detail go in `docs/features/` or `docs/context/`. `memory.md` holds only one-line invariants, decisions, and gotchas, each pointing to an issue or doc; delete superseded entries and keep it under ~150 lines.
- Do not edit `docs/scratch/*`. Follow the existing structure.

## Change discipline

- Prefer the smallest change that meets the issue. Do not refactor unrelated code.
- Prefer tests before new behavior. Tests use `unittest`, not pytest.
- Do exactly what is asked; ask only when blocked. Keep responses under 300 words.

## Tests and data

- Full suite: `python -m unittest discover -s tests -v`; frontend: `npm run typecheck`, `npm test` and `npm run build` in `frontend/`.
- Never run `python -m stock_expert routine` to test a change: it writes the active database. Use the test suite and `--dry-run`.
- "Routine" as an operator request means: run the full persisted `routine` (assume the live CSVs are current; do not ask), then verify SQLite persistence and `git status --short`.
- `main` uses `data/stock_expert.db`; other branches use branch-specific databases unless `STOCK_EXPERT_DB_PATH` is set.
- No future data in historical ranking or review; reviewed evidence is immutable; snapshot publication is atomic.
- No order execution, live quotes, portfolios, forecasts, or target prices anywhere.

## Subagent policy

Use the project's subagents whenever the tool provides them, even when a task looks small. Do not nest them.

- **Explorer** (read-only): before a change when the file layout or current behavior is unknown.
- **Implementer**: one scoped change on the current branch. It does not commit unless the user already asked.
- **Strategy reviewer** (no edits): after persistence, ranking, review, import, or snapshot changes.
- **UI reviewer** (no edits): after Evidence Console or web-API presentation changes.

The parent session owns issues, branches, commits, and PRs. Run code or security review skills only when the user asks.
