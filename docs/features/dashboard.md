# Feature: Dashboard

- `frontend/` contains the approved dark Evidence Console.
- The default screen is a select-and-inspect view for persisted picks, pick evidence, exposure policy, latest review, and routine status.
- Signal date and target trade date are always labeled separately.
- The Reviews screen reads the newest `review_runs` row and its `review_pick_results` from SQLite through the loopback API, lists all persisted review summaries through `/api/reviews/history`, and loads selected historical outcomes through `/api/reviews/{id}`. A compact date navigator, older/newer controls, bounded history list, and detail-first narrow layout keep historical outcomes immediately reachable.
- Selected review detail includes a filterable Missed-Mover Explorer backed only by captured `review_missed_mover_results`. It shows stored actionability, reason, realized return, candidate rank, selection note, and signal adjustments; legacy reviews render a not-captured explanation instead of recomputation.
- Selected review detail also loads `/api/strategy-playback/{review_id}` and displays the preserved operational basket, exact signal-to-review route, snapshot provenance and breadth, strategy metadata, stored pilot arms, and eventual outcome. Legacy snapshot/candidate/pilot gaps remain visible as unavailable evidence.
- Today's Picks reads the newest signal-date snapshot that owns a persisted `picks` basket through `/api/picks/latest`; later price-only repair snapshots cannot hide the operational basket. Signal and target-trade dates, snapshot metadata, exposure, diagnostics, and run timeline come from that persisted snapshot rather than sample data.
- Strategy Lab reads `/api/strategy-evidence` with selectable 5, 10, 20, or all-review windows. It shows pilot status and thresholds, complete paired score-ranked versus bucketed results, cutoff and rank-band diagnostics, setup-penalty comparison, exact-snapshot breadth, and persisted session integrity.
- Strategy Lab shows a "Picks vs equal-weight universe" panel (issue #42) from `universeBenchmark` and `universeGuardrail` of `/api/strategy-evidence`: compounded picks and universe over captured sessions, mean excess per session, sessions beating the universe, the rolling guardrail state (`Not applicable`, `Insufficient data`, `Pass`, or `Flagged`, each with a text explanation stating it is a flag only), and a bounded per-review table (review date, picks, universe mean and median, universe size, excess). Reviews that predate the benchmark show "Not captured" rows and a notice that excess covers captured sessions only; nothing is recomputed. See `docs/features/review.md`.
- Strategy Lab shows a read-only "Factor evidence" table (issue #43) from `factorEvidence`: per field mean rank IC, t-stat (|t| of 2 or more is emphasized, smaller values are muted), share of sessions with IC > 0, top-5 hit rate, and rank-band average returns, with the counted and skipped session counts and a "Descriptive evidence, not a forecast" label. When no review in the window has 10 stored candidates it says so and adds a notice. See `docs/features/review.md`.
- Strategy Lab labels missing candidate outcomes, unavailable signal snapshots, and incomplete or unpaired pilot sessions. Only complete paired sessions contribute to the strategy comparison.
- Strategy Lab shows how many BIST sessions in the window's span (earliest included signal date to latest review date) have no operational (`daily_csv`/`legacy`) snapshot, next to the window dates with the signal → review span shown visibly and highlighted when above zero, plus a "Degraded evidence" notice listing up to five of those dates. Read from `window.sessionSpan` of `/api/strategy-evidence`. Issue #77; see `docs/features/session-coverage.md`.
- Historical pilot status uses the final selected signal date for the pilot-start boundary, while review dates continue to bound persisted outcomes; pre-pilot baskets cannot be mislabeled active merely because they were reviewed after the start date.
- Strategy Lab remains reachable when no latest-picks snapshot exists, renders its persisted review evidence independently, and limits the empty state to the latest-pick subsection.
- Snapshots (`?view=snapshots`) is a read-only Evidence Console view of every published `snapshot_runs` row. It lists lineage, persisted-row counts, ticker coverage, skip counts, mapping-failure names, and comparison with the prior published operational snapshot (`daily_csv` or `legacy`) by lower id; opening-price runs (`yahoo_ohlcv`, `bist_datastore`) are listed but never used as the comparison (#121). Mapping-failure names render every stored `snapshot_mapping_failures` row in `failure_order`, repeats included: the importer can store the same company name more than once for one snapshot (37 snapshots had a repeat on 2026-12-13), so list items are keyed by position plus name and are never deduped (issue #82). Legacy rows show that provenance was not captured. Details also show the recorded market date, stale rows skipped, and whether the market-date check was overridden; snapshots older than `user_version` 2, and any published without quality metadata, have NULL there and show `not recorded`, never 0 or No (issue #100). The first published snapshot shows that no prior published snapshot exists. Coverage regressions and unmapped-row increases are labeled against that prior snapshot id. Snapshots stays reachable without latest picks, same as Strategy Lab. Data & Runs remains the only mutating web surface.
- LLM Pilot (`?view=llm`, issue #66 step 4) is a read-only view of the forward-only LLM shadow pilot from `/api/llm-pilot` and `/api/llm-pilot/runs/{id}`. A persistent notice states that it is shadow evidence only, that operational picks are the quant basket, and that model text is stored evidence, not advice. It shows a pilot selector (model and prompt version, configured badge) when more than one pilot exists, paired-evidence KPIs (paired sessions, LLM session wins, quant and LLM compounded return, edge, incomplete, unpaired; wins, returns, and edge show `—` until a complete paired session exists), a bounded session history list (signal and target trade dates, run status, pair status, both arm returns), and the selected run's labelled Signal date and Target trade date, LLM re-rank and quant control tables, call metadata, and the stored reasoning in a collapsed disclosure. Unreviewed returns read `Pending`; a run whose baskets will never be reviewed (superseded same-day snapshot, or published after its signal date was reviewed) is hidden from the list and labelled superseded when opened by id. Detail sits before history up to 1180px (`LLM_DETAIL_FIRST_QUERY`); wide tables scroll locally.
- On desktop viewports shorter than 820px the sidebar compacts its nav items and scrolls vertically, so all seven entries, including Data & Runs, stay reachable. A failed load shows "Persisted evidence could not be loaded" with Retry, separate from the no-pilot empty state. It stays reachable without latest picks and has no actions.
- Evidence-window loads use latest-request-wins semantics so a superseded response cannot overwrite the currently selected window.
- The dashboard repository loads the latest picks, latest review, and review-history endpoints together and reloads them after a successful routine; historical detail selection remains read-only.
- Data & Runs uses `stock_expert.web_api` to preview and execute the real persisted CLI routine through a loopback-only API.
- Data & Runs shows a read-only "Session coverage" panel below the routine launcher (issue #44), loaded from `GET /api/coverage` when the view opens and reloaded after a successful routine. It shows the coverage window, six summary counts (missing sessions before the report date, unreviewed, pending, superseded, and non-session baskets, non-session snapshots; nonzero gap counts are highlighted), the missing sessions and non-session snapshots as keyboard-focusable scroll lists, and a height-bounded table (sticky header) of baskets without a review with Snapshot, Signal date, Target trade date, and Reason columns (newest first). The Reason cell shows the reason label and a visible one-line explanation, including when the newest snapshot of the signal date has no picks. It has loading, error-with-Retry, empty-list, and all-covered states and no actions. See `docs/features/session-coverage.md`.
- `/api/picks/latest` returns `signalWindow` read from the stored `signal_window_coverage` row of the latest pick-owning snapshot (never recomputed on read). The Today's Picks panel shows a "Window gap" badge and notice listing the missing sessions, non-session dates, and affected components, or a muted "Window not captured" notice for baskets published before coverage was recorded. Strategy Playback adds a notice only for a recorded gap. Issue #45.
- The launcher resolves weekends/confirmed holidays through the shared trading calendar, shows signal date separately from target trade date, and surfaces market-context policy (half-day sessions show as `reduced_liquidity`). When the signal or target date falls in a year with no confirmed variable-holiday entry, the preview adds a calendar warning to its existing warnings list. A resolved date whose persisted review would conflict with an existing review is a blocking issue, so the run cannot start.
- Missing, empty, or filesystem-stale CSV inputs block execution. A "CSV market date" cell shows the modal `fiyat.csv` Zaman date (issue #46): matching the signal date it notes how many stale rows the import will exclude; a different date, an unreadable `fiyat.csv`, a live-size file with no readable Zaman value, or one where under 75% of dated rows share the modal date blocks execution (the launcher has no override; the CLI flag is in `docs/features/daily.md`). Without Zaman values it reads "Not verified" and the timestamp warnings remain, because file metadata cannot prove the market date inside the rows.
- Execution requires a current preview token, a second confirmation step, and an explicit operator checkbox. Only one routine can run at a time.
- Successful runs report the persisted snapshot id, pick count, and review id when a prior basket is eligible for review.
- After a successful run, the dashboard repository reloads so both Today’s Picks and Reviews immediately display the newest persisted results.
- Navigation covers overview, today's picks, reviews, snapshots, diagnostics (Strategy Lab), LLM Pilot, and data/runs without adding execution, portfolio, live-quote, or forecast capabilities.
- `?view=runs` opens Data & Runs directly so a completed data-refresh command can hand off to routine confirmation without a second navigation step.
- Linkable selection (issue #54): `?view=reviews&review=<id>` and `?view=snapshots&snapshot=<id>` reopen that review or snapshot on reload or from a shared link. The URL is rewritten with `history.replaceState` as the view and selection change; `review` is kept only on Reviews and `snapshot` only on Snapshots. A linked review or snapshot id is honoured on each load until the operator picks another row; a successful routine run also drops a linked review so Reviews shows the newest result. An id that is not in the persisted list falls back to the newest row with a notice naming the missing id; it is never silently swapped. The parameters only choose which persisted row to read; they add no write path. Pure URL logic lives in `frontend/src/data/urlStateViewModel.mjs`.
- No production Evidence Console panel uses sample data. Today's Picks, Reviews, Snapshots, Strategy Lab, and Data & Runs all read persisted loopback APIs.
- Dashboard loading, retry, and boot-error states remain available. A failed dashboard load uses distinct error copy plus Retry; it does not reuse the empty-basket message. Data & Runs shows only real routine readiness, confirmation, running, success, and failure states rather than UI-only presentation previews.
- An unexpectedly empty persisted basket (successful load, no selected pick) renders an explicit empty state on pick-dependent views instead of collapsing the workspace to its header.
- Desktop, tablet, and mobile layouts preserve keyboard focus and explicit date/freshness labels.
- Strategy Lab keeps wide evidence tables inside local horizontal scrollers and bounds long breadth histories so the page itself does not overflow at narrow widths.
- Historical playback keeps its wide basket table inside a local horizontal scroller and retains a single-column signal/review route at mobile widths.
- The desktop right column sizes Exposure policy to its content and gives the remaining height to the scrollable review, preventing the two panels from overlapping above the run timeline.

## Commands

```powershell
cd frontend
npm install
npm run dev
npm run build
```

`npm run dev` starts both Vite and the local routine API. The API defaults to
loopback port `18765`; set `STOCK_EXPERT_API_PORT` to use another available
port. The launcher and Vite proxy resolve this setting together. Set
`STOCK_EXPERT_PYTHON` to pick a specific interpreter; otherwise the launcher uses
`python` on `PATH` (`python3` outside Windows).

### Loopback and request checks (issue #47)

The API has no login; its bind address and these checks are its whole defence.

- `npm run dev`, `npm run dev:ui`, and `npm run preview` all listen on
  `127.0.0.1` only, from `frontend/vite.config.mjs`. The port is
  `STOCK_EXPERT_UI_PORT` (default `5173`) for all three, and Vite fails instead
  of moving to the next free port.
- Every request, on any method, must carry exactly one `Host` that is
  `127.0.0.1`, `localhost`, or `[::1]` with the API port or the UI port;
  otherwise the API answers 403. The UI port counts because the Vite proxy
  passes the browser's `Host` through unchanged, so the API can reject a
  foreign one.
- A `POST` with an `Origin` other than `http://` plus one of those same
  addresses, including `null`, gets 403. A `POST` without `Origin` is accepted:
  browsers always send it on `POST`, so only a local non-browser client omits
  it, and such a client could forge the header anyway.
- A `POST` must have `Content-Type: application/json` (parameters allowed);
  otherwise the API answers 415.
- Rejections are JSON errors sent before routing, so no database read or
  routine preview happens. The confirmation token and other routine safeguards
  still apply afterwards.
- Vite's CORS support is off, so a page from another local port cannot read the
  proxied API, including the preview's confirmation token.
- The launcher reuses healthy servers, so restart any that were started before
  these checks existed or with a different UI port.
- To use another UI port, set `STOCK_EXPERT_UI_PORT` for both servers. A plain
  `vite --port` override is not known to the API, which then answers 403. Port
  80 does not work because browsers leave it out of `Host`.

The Claude Code `/console` skill starts or reuses that same development pair,
verifies the UI on `http://127.0.0.1:5173/` and API health on port `18765` by
default, waits for the watchdog, then opens the UI in the Claude desktop app's
built-in browser pane.

The launcher owns a post-ready observation window of at least five minutes for
both started and reused processes. It records separate UI/API logs and pids in
ignored `.test_tmp/`, polls liveness plus direct/proxied dashboard endpoints,
rejects empty/duplicate/repair-snapshot baskets and port drift, scans newly
logged runtime errors, and persists a pass/fail operator summary with likely
cause and log tails. Production uses a 20-second interval; automated tests must
explicitly opt into shortened timing with `STOCK_EXPERT_WATCHDOG_ALLOW_SHORT=1`
(never set it for an operator run).
