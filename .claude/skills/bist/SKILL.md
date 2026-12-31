---
name: bist
description: Refresh Stock Expert's four Investing.com BIST CSVs in the Claude desktop app's built-in browser, publish a validated bundle, run the persisted routine, then analyse the reviewed basket's misses. Use when the user says /bist, bist plugin, refresh then routine, or asks to update BIST data and run the routine without the web app.
---

# BIST Refresh Then Routine

Refresh the four live Investing.com CSVs in the built-in browser pane, publish only a validated bundle, run the persisted routine, then analyse what the reviewed basket missed. Do not start the web app.

## Preflight

1. Confirm the working directory is the repository root (it contains
   `stock_expert/` and `AGENTS.md`).
2. Read the repo guidance in the `AGENTS.md` read order.
3. Record `git status --short` and the current branch, and preserve unrelated
   worktree changes. If the branch is not `main`, say so: `routine` then writes
   to that branch's database, not `data/stock_expert.db`.
4. Check that the Docker console is not using the live database:

   ```powershell
   docker ps --filter "label=com.docker.compose.project=stock-expert" --format "{{.Names}}"
   ```

   If it lists a container, stop and ask the user to run
   `.\scripts\docker.ps1 down`: the host and a container must never open the
   same SQLite file (`docs/features/docker.md`). An error because Docker is
   missing or not running means no container is up, so continue.

## Refresh

Use only the built-in browser (`mcp__Claude_Browser__*`). Do not launch or fall
back to standalone Chrome or Edge, and do not use Claude in Chrome. Do not run
`python.exe -m stock_expert refresh-investing-csvs` or
`scripts/investing_csv_extract.mjs`. That launcher is not an embedded-browser
adapter.

1. Open `https://tr.investing.com/equities/turkey` with `preview_start`, then
   call `resize_window` with width 1440 and height 1000 and reload. The pane's
   default width serves a mobile layout without the Fiyat, Performans, Teknik,
   and Temel tabs. Confirm those four tabs are visible. The app clears the size
   when a turn ends or the pane's width changes, so set it again if they vanish.
2. If Cloudflare, CAPTCHA, or another access challenge is waiting on the user,
   stop and ask them to complete it in the browser pane. Do not bypass it.
3. Close the sign-up popup if it covers the page, using its X. Never sign in or
   create an account.
4. The market dropdown defaults to `BİST 100`. Open it with a real click and
   select `Türkiye tüm hisse senetleri`. Take a screenshot first to find it.
5. Expand the table by running this with `javascript_tool`. It clicks the
   footer control whose visible text is exactly `Daha Fazla`, not navigation
   items containing those words, and stops after 12 clicks:

```js
const norm=e=>(e.innerText||e.textContent||'').replace(/\s+/g,' ').trim();
const vis=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const table=()=>[...document.querySelectorAll('table')].sort((a,b)=>b.querySelectorAll('tbody tr').length-a.querySelectorAll('tbody tr').length)[0];
const footer=()=>[...document.querySelectorAll('button,[role=button],div,span,a')].filter(e=>vis(e)&&norm(e)==='Daha Fazla'&&!e.closest('nav,header')&&getComputedStyle(e).cursor==='pointer').pop();
await sleep(2500);
const log=[table().querySelectorAll('tbody tr').length];let clicks=0;
while(footer()&&clicks<12){const f=footer();f.scrollIntoView({block:'center'});const before=table().querySelectorAll('tbody tr').length;f.click();clicks++;for(let i=0;i<40&&table().querySelectorAll('tbody tr').length<=before;i++)await sleep(250);log.push(table().querySelectorAll('tbody tr').length);}
({clicks,log,footerLeft:!!footer()})
```

   Stop as a failure if `footerLeft` is true or the last `log` value is below
   500. Switching tabs keeps the expanded rows, so do not expand again unless
   the footer control reappears.
6. Capture all four tabs in one `javascript_tool` call. Empty-header columns,
   such as the row checkbox, are dropped:

```js
const norm=e=>(e.innerText||e.textContent||'').replace(/\s+/g,' ').trim();
const vis=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const table=()=>[...document.querySelectorAll('table')].sort((a,b)=>b.querySelectorAll('tbody tr').length-a.querySelectorAll('tbody tr').length)[0];
const expected={Fiyat:['fiyat.csv','Son'],Performans:['performans.csv','Günlük'],Teknik:['teknik.csv','Saatlik'],Temel:['temel.csv','Beta']};
const tables={};
for(const [tab,[file,marker]] of Object.entries(expected)){
  const btn=[...document.querySelectorAll('button')].filter(e=>vis(e)&&norm(e)===tab)[0];
  if(!btn) throw new Error('No tab button '+tab);
  btn.click();
  const headersNow=()=>[...table().querySelectorAll('thead th')].map(norm);
  for(let i=0;i<60&&!headersNow().includes(marker);i++)await sleep(250);
  if(!headersNow().includes(marker)) throw new Error('Headers did not load for '+tab+': '+headersNow());
  await sleep(500);
  const all=headersNow();
  const keep=all.map((h,i)=>h?i:-1).filter(i=>i>=0);
  const rows=[...table().querySelectorAll('tbody tr')].map(r=>{const c=[...r.children].map(norm);return keep.map(i=>c[i]??'')});
  tables[file]={headers:keep.map(i=>all[i]),rows};
}
JSON.stringify({tables})
```

   The result is too large to return inline. The tool reports an error that
   says "Output has been saved to" a path under `tool-results`. That is the
   expected outcome, not a failure. Do not read the file into the conversation
   and do not retype its rows.
7. Validate, then publish once, passing that path. The helper loads the capture
   and calls `stock_expert.investing_csv.publish_extracted_tables` into `data/`
   at `min_rows=500`. Do not publish a partial bundle and do not write the CSV
   files by hand. If it fails because `fiyat.csv` has a stale page or an old
   capture, the site served cached rows: reload the page, repeat steps 3 to 7
   once with a new capture, and stop if it fails again. Never edit the capture
   or loosen the check to get past it.

```powershell
python.exe .claude\skills\bist\publish_capture.py "<saved path>" --dry-run
python.exe .claude\skills\bist\publish_capture.py "<saved path>"
```

8. Success requires matching company coverage, expected schemas, each file
   non-empty and starting with the UTF-8 BOM, and each file at least the minimum
   row count. The helper exits non-zero if any of these fail. Record
   `git status --short` after publication, then call `resize_window` with preset
   `desktop`.
9. If any refresh or publication check fails, after the single recapture step 7
   allows, stop. Do not run `routine`.

## Routine

Run this section only after a clean publication.

1. Run:

```powershell
python.exe -m stock_expert routine
```

2. Verify the printed `snapshot_id`, `review_run_id`, and related
   `review_pick_results` rows in the active SQLite database. `main` uses
   `data/stock_expert.db`. Other branches use `data/stock_expert_<branch>.db`
   unless `STOCK_EXPERT_DB_PATH` overrides it. A null `review_run_id` means no
   review was stored; that is not a failure.
3. Run `git status --short`.
4. If `routine` or this verification fails, report it and stop. A failed
   refresh, publication, or `routine` runs no miss analysis. If `routine`
   exits 1 with `Refusing to persist review`, report the message and stop
   without working around it (see the "Review evidence guard" section of
   `docs/context/trading-calendar.md`); the published CSVs stay in place.

## Miss analysis

Required after every successful `routine`. Do not ask first and do not skip it.
It reads stored evidence only: never write to the database, recompute a review,
or take the misses from the printed review JSON, which a rerun can recompute.

1. If the printed `review_run_id` is null, no review was stored: say there is
   nothing to analyse, give the printed `evaluation_status` (`no_prior_picks`
   or `missing_price_outcomes`), and go to the report.
2. Otherwise pass that id to the helper:

```powershell
python.exe .claude\skills\bist\miss_analysis.py <review_run_id>
```

   It opens the active database read-only and prints JSON from
   `review_runs`, `review_pick_results`, `picks`, and
   `review_missed_mover_results`: the reviewed picks, the misses split into
   `actionable` and `non_actionable`, the active thresholds, and the misses of
   up to 10 earlier reviews. If it exits non-zero, report the error as a failed
   miss analysis beside the routine result; do not rerun `routine`.
3. If `status` is `no_missed_movers` or `not_captured` (a review older than
   miss capture), say so and go to the report. Never fill the gap by
   recomputing.
4. Otherwise explain why each main miss was not picked, from its stored row.
   - No `candidate_rank`: it was not a ranked candidate on the signal date.
   - `strategy_version` ending in `:bucketed`: score rank alone did not decide
     the basket, so `reason` and `selection_note` are rank labels, not causes.
     The basket fills core, breakout, and recovery slots by the gates in
     `_select_bucketed_picks` (`stock_expert/services.py`); score orders only the
     core slots and any leftover ones. `qualified_buckets` applies the active gates to the
     miss's stored signals:
     - Empty: it passed no gate. Name the failed gate from its stored
       `momentum`, `volume`, `technical`, `liquidity`, and `setup_penalty`.
     - Not empty: it qualified, but those slots went to other candidates or the
       basket was already full. Compare `selection_bucket` in `reviewed_picks`.
   - Any other `strategy_version`: rank decided. `near_cutoff` ranked just
     outside the basket, `excluded_by_breadth_cap` was cut by the reduced basket
     size, `penalized_by_setup_context` had a setup penalty, and
     `below_top_pick_cutoff` ranked too low without one.
   - Always give the rank. Only `setup_penalty` is stored per miss; do not
     present it as the only score penalty (a same-day chase or fade penalty can
     also apply).

   The `non_actionable` reasons judge the review day's move; they are not why
   the stock was left out: `low_liquidity` (traded value under the threshold),
   `extreme_volatility` (a move above `max_abs_momentum`), and
   `setup_penalized_limit_up` (a limit-up-like move by a candidate with a large
   setup penalty and a deep rank). Returns run previous close to close, so part
   of a move can be an overnight gap that a buy at the open would have missed.
5. Separate a repeated pattern from a one-session event with `recent.patterns`
   (`recent_reviews` out of `captured_reviews`) and `recent.repeated_tickers`.
   Compare `reserved_slot` rows only with each other: they are extra near-cutoff
   winners that reviews persisted before 2026-11-14 do not have.
6. Give one or two concrete improvements, each naming an entry in `thresholds`
   or a bucket gate and the stored rows behind it, or say that the evidence
   supports no change. `near_cutoff_max_rank` and the missed-mover limits only
   label or list misses; they do not change selection. Misses are chosen for
   their high returns, so they can never justify loosening a threshold alone:
   check the same group's win rate and average return in the printed review's
   `rolling_candidate_diagnostics` (`rank_bands`, `feature_bands`), which cover
   stored ranks 1 to 50 only. Suggest no change on a one-session
   event, or when that group does poorly or is not covered.
   Change nothing here; an accepted improvement gets its own GitHub issue.

## Report

1. Report the pick basket, review result, snapshot/review ids, signal and
   target/review dates, SQLite verification, publication row counts, and git
   status. If the routine header JSON contains `calendar_warnings`, report it
   first and point to the yearly update step in
   `docs/context/trading-calendar.md`. If stderr has a
   `routine: Signal window ...` line, report that the basket is degraded
   evidence because its signal window skipped sessions.
2. Always include the miss analysis as a short summary: the reviewed picks'
   result, the main actionable misses with return, rank, and why each was not
   picked, the non-actionable misses grouped by reason, any repeated pattern,
   and the improvements or "no change". If there was nothing to analyse, say so
   and why. List `picks_without_result` as picks without a usable return, and never
   count one as a miss, even if its ticker is also in the misses.
3. Do not start `frontend/scripts/dev.mjs` or open `http://127.0.0.1:5173`.
