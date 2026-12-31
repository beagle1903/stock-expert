# Investing.com CSV Refresh

## Command

```powershell
python.exe -m stock_expert refresh-investing-csvs
```

Prefer the Claude desktop app's built-in browser pane (the `/bist` and `/refresh-data` skills) for operator-visible refreshes. Open `https://tr.investing.com/equities/turkey`, confirm the Turkish Fiyat/Performans/Teknik/Temel labels, select `Türkiye tüm hisse senetleri`, then expand the equity-table footer control whose visible text is exactly `Daha Fazla` (the cursor-pointer row under the table) until that control disappears. Do not click navigation items that merely contain the words Daha Fazla. Switching tabs preserves the expanded row set, so do not repeat the clicks unless the footer control reappears.

The `/bist` operator workflow uses an in-app browser only: the Claude
desktop app's built-in browser pane. Standalone Edge
and Chrome launches are deliberately unsupported for this workflow because they
have repeatedly failed to produce reliable table data. `refresh-investing-csvs`
is not that embedded-browser adapter.

Visible mode is the default because it lets the user complete a site access challenge when one appears. `--headless` is available for environments where the page does not challenge automated sessions. The command does not bypass CAPTCHAs or Cloudflare controls.

Use the automation only with the permissions required by the data provider's terms.

## Publication Gates

- Every table must contain at least 500 rows by default.
- The equity-table `Daha Fazla` control is the footer row under the table, not a navigation item. Expansion is state-driven and limited to 12 clicks. Stop if the footer is still present after 12 clicks or the table stalls below 500 rows.
- Source headers must match the existing four CSV schemas, or those schemas plus one optional recognized symbol/code column immediately before or after `İsim`. A Kod column is not required; current live tables without a symbol still validate and publish
- If an optional symbol column is present, publication keeps it so daily import can use it, and the bundle is rejected when the same company name maps to different valid symbols across tables
- All four tables must have identical company-name coverage, including duplicates.
- No page of `fiyat.csv` may show an older `Zaman` than the rest of the bundle (see "Stale page check").
- Files are quoted UTF-8 CSVs with a BOM.
- Existing live CSVs are replaced only after the complete bundle validates; failures restore the prior files.
- The subsequent daily import detects numeric locale and rejects live-size bundles whose resolved ticker coverage falls below 75%, preventing a translated company-name set from becoming a partial operational snapshot.

### Stale page check

Investing.com loads the equity table in pages of 100 rows and can serve an old cached copy of one of them. On 2026-12-28 rows 1-100 stopped at 17:31, before the close, while every other page ran to 18:09; the bundle passed every other gate (issue #114). `validate_extracted_tables` therefore reads the `Zaman` column of `fiyat.csv` in blocks of 100 rows and rejects the bundle, before any file is replaced, when:

- a page mostly shows a different kind of value from the rest of the bundle (another DD/MM, or dates where the others show times);
- a page's newest time is more than 5 minutes behind the newest time in the bundle. Closing-auction prints at 18:05 pass against trades at the closing price up to 18:10;
- the bundle is validated from 18:10 Istanbul time on a full trading session and no row has a time from 18:05 on, so the whole capture predates the closing auction.

Reload the page and capture again. Captures made during the session are still accepted, and half days skip only the last rule. A half day missing from `trading_calendar.py` would fail that rule wrongly; fix the calendar, not the check.

Limits: once the site shows dates instead of times, a page cached earlier in that same session cannot be told from a final one, so capture on the evening of the session when possible. A last page with fewer than 20 rows is not judged, and `performans.csv`, `teknik.csv`, and `temel.csv` have no timestamps, so a stale page in only one of those tabs is not detected.

The persistent browser profile is local and ignored at `data/.investing-browser-profile/`. The refresh command only updates CSV files; importing or running the persisted routine remains a separate operator action.

## Claude Code Skills

### `/bist`: refresh, publish, routine, then miss analysis

`/bist` (project skill `.claude/skills/bist/SKILL.md`) refreshes the four
tables in the Claude desktop app's built-in browser pane and publishes them
with `publish_extracted_tables` at `min_rows=500`. It runs `routine` only
after that validated publish succeeds. It does not start the web app or open
Data & Runs. A failed refresh or publication stops before `routine`. Do not
use `refresh-investing-csvs` for this workflow.

After a successful `routine` and its SQLite check, `/bist` always analyses what
the reviewed basket missed, without asking (GitHub issue #118). A failed
refresh, publication, or `routine` runs no analysis, and `/routine` has no such
step. `.claude/skills/bist/miss_analysis.py <review_run_id>` opens the active
database with SQLite `mode=ro` and prints its stored rows:

- `reviewed_picks`, and `picks_without_result` for basket picks with no stored
  return.
- `missed.actionable` and `missed.non_actionable` from
  `review_missed_mover_results`. For a bucketed review, score rank alone does
  not decide the basket, so `qualified_buckets` lists the bucket gates that the miss's
  stored signals pass (the active rule, `_select_bucketed_picks`): empty means it
  passed none, otherwise the slots went to others. `inside_basket_size` marks a
  rank within the basket size; `reserved_slot` marks the extra near-cutoff rows
  that only reviews since 2026-11-14 have.
- `recent`: up to 10 earlier reviews (non-session review dates skipped), how
  often each of this review's miss patterns occurred in them, and repeated
  tickers.
- `thresholds`: the settings active now, not those of the review date.
- `status`: `captured`, `no_missed_movers`, or `not_captured`. A null
  `review_run_id` means no review was stored, so the skill reports that instead.

The report explains the main misses and gives one or two improvements tied to
those thresholds, or says that the evidence supports no change. Misses are
chosen for high returns, so a suggestion must also hold for the whole group in the review's
rolling diagnostics. The step changes nothing; an accepted improvement gets its
own issue.

Three things are specific to the built-in browser pane:

- The pane's default width serves a mobile layout without the four tabs, so the
  skill sets a 1440x1000 viewport first. The app clears that size when a turn ends.
- A sign-up popup can cover the page. The skill closes it and never signs in.
- The roughly 228 KB capture is too large to return inline, so `javascript_tool`
  saves it to a `tool-results` file and reports that as an error. That is expected.
  `.claude/skills/bist/publish_capture.py` reads the file (`--dry-run` validates
  only), so rows are never retyped through the model.

### `/refresh-data`: refresh without the routine

`.claude/skills/refresh-data/SKILL.md` follows the Refresh section of the
`/bist` skill (same page scripts and `publish_capture.py`), never runs
`routine`, and then hands off to `http://127.0.0.1:5173/?view=runs` through
`.claude/skills/console/SKILL.md` unless CLI-only output was requested. The
skill never confirms or starts the persisted routine; Data & Runs remains the
explicit execution boundary.

## Retired Cursor and Codex paths

The Cursor `/bist` skill and plugin and the Codex `/stock-expert:refresh-data` plugin command were removed in GitHub issue #36. The Claude Code `/bist` and `/refresh-data` skills above replace them.

## Verification

On 2026-07-23, live extraction produced 646 rows in each file. Fiyat required six `Daha Fazla` clicks; the other tabs retained the expanded coverage. On 2026-07-25, the embedded-browser page reached 646 rows and no longer displayed the control after the same first-tab expansion. The generated bundle imported with zero malformed rows into an isolated test database.

The CLI launcher cannot attach directly to an already-open embedded-browser tab,
so the `/bist` and `/refresh-data` skills must capture from the embedded browser and then pass the
result through the same publication gates. Never publish a partial table or
silently fold refresh into `routine`.
