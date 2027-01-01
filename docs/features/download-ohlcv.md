# Feature: Download OHLCV

- Yahoo is an optional secondary path. It is not part of `routine`.
- **Status (2027-01-01, GitHub issue #121): Yahoo refuses this path. Opening prices now come from Borsa İstanbul DataStore files**, imported with `import-datastore-prices`. See "Opening-price source" below.
- CLI tickers are alphanumeric BIST codes (optional `.IS`); invalid codes are reported and skipped.
- Fetch windows honor `--days` or Excel `--start-date`/`--end-date` with a five-day start buffer and inclusive end.
- Retries cover HTTP 429 (`Retry-After` or backoff), transient network errors, and malformed JSON. Empty, error, or zero-bar chart payloads fail that ticker without retry.
- A refusal by the source ends the run (#121). HTTP 401 or 403, a 429 that outlasts the retries of one ticker, or a `Retry-After` above 60 seconds raises `YahooRefusedError`: both commands stop at that ticker, say so on stderr, exit 1, and write no CSV and no SQLite rows, even for tickers already fetched. A problem with one ticker (404, timeout, empty chart) is still listed under `failures` and the run goes on.
- CSV export stays under `data/` and cannot overwrite `fiyat.csv`, `performans.csv`, `teknik.csv`, or `temel.csv`.
- A download that produces zero rows, or any ticker failure while a Yahoo CSV already exists, leaves that file in place and does not write SQLite. `rows_written` is the count actually published, so a preserved file reports `0`.
- `--import-db` / Excel DB import publishes source-owned `yahoo_ohlcv` snapshot runs. Those rows do not mutate daily-CSV snapshots.
- Operational reads use an allow-list: only `daily_csv` and `legacy` snapshot runs feed ranking, selection, review pricing, and price-history (signal) windows. Every other label (`yahoo_ohlcv`, `yahoo_history_browser`, any future repair label) is non-operational by default, even on a date with no daily-CSV run. The shared filter is `OPERATIONAL_SNAPSHOT_SQL` in `stock_expert/database.py`. Snapshot history in the Evidence Console still lists those runs.
- Known Yahoo-priced evidence (recorded before the allow-list, stays as recorded): review 89 (signal 2026-08-12, review 2026-08-13). 2026-08-13 had no daily-CSV run, only snapshot 122 (`yahoo_history_browser`, 8 tickers from `.test_tmp/aug13-yahoo-repair-bars.json`), and the old `yahoo_ohlcv` deny-list let it price the five picks and candidate outcomes. Baskets ranked in the ~10 sessions after 2026-08-13 (for example review 90's 2026-08-14 signals) also counted those 8 bars in their price-history windows. Today 2026-08-13 has no operational snapshot: a persisted `review --date 2026-08-13` passes the guard on the exact key, writes nothing new, and reports 0 of 5 picks priced (`missing_price_outcomes`, `review_run_id: null`); `review --date 2026-08-14` finds no signal snapshot or picks and persists no review row.
- Partial ticker failures still export/import only successful rows; live CSVs are never touched.
- Secondary open-to-close evidence (GitHub issue #50): after storing Yahoo bars, `persist_yahoo_prices` inserts any missing `open_close_returns` rows for picks and bucketed-default pilot arms already reviewed on those bar dates. It uses only `yahoo_ohlcv` bars dated the review date from runs imported after that day's close. `download-ohlcv` and `import-ohlcv-excel` stamp their runs' `imported_at` with the download start, so a download that starts during the session is ignored for this even if it finishes after the close, never replaces a captured row, and never touches a primary review figure. Details in `docs/features/review.md`.
- Price check before capture (#121): `open_close_returns` rows are insert-once, so a bar is captured only when it agrees with the price the review stored for that ticker. `check_open_close_bar` in `stock_expert/open_close.py` accepts a bar when either holds:
  - its close is within 0.5% of the stored close; or
  - its close is below the stored close and its daily return, from the previous bar of the same download, is within 0.25% of the stored return. This is for history the source has rescaled after a later split or dividend: one factor applies to both closes and cancels out of the open-to-close return. Splits and dividends lower old prices, so a bar above the stored close never passes this way; the rare reverse split is refused too. The previous bar must be in the same import, so start a backfill at least one session before the first review date (`import-ohlcv-excel` drops rows before `--start-date`).
- Why these tolerances, measured on the live database on 2027-01-01 by comparing each stored close with the next session's stored previous close: on the 94 of 138 sessions that look final (under 5% of tickers off by more than 0.5%), 99.3% of closes matched within 0.05% and 99.6% within 0.5%; the rest include splits. Almost nothing falls between the two, so 0.5% covers rounding and little else. The return check has no price level to lean on, so it is tighter.
- Limits of the check: it cannot verify the open itself, because nothing stored says what the open was. A wrong bar below the stored close whose daily return happens to match within 0.25% would pass.
- `--import-db` output includes `open_close`: reviewed (review date, ticker) pairs on the imported dates, how many are `captured` and `not_captured`, and every refused bar under `disagreements` with its stored and source closes. A refused bar stays in its non-operational `yahoo_ohlcv` run. Nothing prints when a review itself refuses a bar stored earlier; the pick shows `not_captured`, and `open_close_capture_status` lists it.
- Expect refusals in a backfill. Of the 600 reviewed pairs that have a stored next session, 106 (18%) have a stored close more than 0.5% away from that session's previous close, mostly on days captured before the final close. A correct bar disagrees with those, and they stay `not_captured`.
- Use this path for diagnostics or historical backfill. Trusted operator data remains the four Investing.com CSVs plus `routine`.

## Opening-price source (#121)

Cause of the failure: not confirmed. Yahoo answered HTTP 429 to the first request on 2026-12-30 (about 16:30 UTC) and again to a single request on 2027-01-01 (08:41 UTC). Two refusals about 40 hours apart fit a lasting refusal of this client or connection better than a short volume limit, but do not prove it. It matters less than the terms: Yahoo's [terms](https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html) bar collecting data by automated means without prior permission, so this path should not be the source even if the 429s stop. Do not imitate a browser or rotate addresses.

Needed: daily opens for 310 tickers on 129 review dates, 2026-04-15 to 2026-12-30. Checked 2027-01-01, without creating an account or accepting terms:

| Source | Coverage | Adjustment | Cost and access | Terms |
| --- | --- | --- | --- | --- |
| [Borsa İstanbul DataStore](https://datastore.borsaistanbul.com/product-type/3196), end-of-day price and volume | One CSV per month; 2026-04 to 2026-12 are all listed. Columns include previous close, open and close. Ticker coverage not checked (needs a file) | Not stated; a separate adjusted series exists, so these are presumably as traded | Shown as 0 TL when signed out; confirm after sign-in. Needs an account | The usage undertaking shown on the site: own work only (2.2), no sharing with anyone (3.1.2, 3.5), delete copies and analyses if asked in writing (3.1.5), no bots or collecting software (4.3) |
| [Twelve Data](https://twelvedata.com/exchanges/xist) | 309 of 310 tickers in its [public list](https://api.twelvedata.com/stocks?exchange=BIST) (not APYVC). History depth not stated | `adjust` parameter, including `none` | Listed from the Grow plan, [$29 a month](https://twelvedata.com/pricing). Needs an account and key | [Internal use; stored data must be deleted within 30 days of the subscription ending](https://twelvedata.com/terms) (12.5, 16.2), which conflicts with permanent rows that store prices |
| [istfin](https://api.istfin.com/fiyatlandirma) | Daily bars for the last 90 days only, so no backfill | Not stated | 399 TL a month. Needs an account and key | [Personal use; no systematic copying into a database](https://api.istfin.com/yasal/kullanim-kosullari) |

Ruled out: [EODHD](https://eodhd.com/list-of-stock-markets) and [EODData](https://www.eoddata.com/) do not list Borsa İstanbul; marketstack's [ticker list](https://marketstack.com/download/supported_tickers_2.csv) has no Borsa İstanbul tickers; [İş Yatırım](https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/Tarihsel-Fiyat-Bilgileri.aspx) shows no opening price and bars copying. Not checked: Financial Modeling Prep (its pages returned 403) and bist-api.com (timed out).

Chosen by the user on 2027-01-01: DataStore.

### Importing DataStore files

The operator signs in to DataStore, accepts its undertaking and downloads the monthly `PP_GUNSONUFIYATHACIM.M.<YYYYMM>.csv` files by hand. Nothing in this repository contacts DataStore, because its undertaking bars automated access. Keep the files in a folder outside the repository. `.gitignore` also blocks their names, but never put prices from them in issues, pull requests, the wiki or test fixtures.

```powershell
python -m stock_expert import-datastore-prices --input D:\bist-datastore --dry-run
python -m stock_expert import-datastore-prices --input D:\bist-datastore
```

- `--input` takes files, or folders holding files with that name. `--dry-run` prints the same report and writes no evidence; like every database command it first brings the schema up to date. Always dry-run first, because captured rows are permanent.
- The reader follows the published layout: two header rows (Turkish, then English), UTF-8, semicolons, ISO dates, decimal points. It finds columns by their Turkish names and stops, naming the file and line, at anything it cannot read, such as a row with too many or too few values. It has not met a real file yet.
- It uses `ACILIS FIYATI`, the first price of the day, and `KAPANIS FIYATI`, and only equity series (`<ticker>.E`) that traded.
- A bar is captured only for a reviewed (review date, ticker) pair with no row yet, and only when its close is within 0.5% of the stored review close. The daily-return route above is not used: these prices are taken as traded, so an adjusted file would show up as disagreements.
- The report counts `reviewed` pairs on the files' dates, `already_captured` and `captured`, and lists `disagreements` and `missing` (no bar for that ticker and date). Pairs on dates with no bar in the files are not counted, so compare `reviewed` with the number of pairs you expect; a file that was cut short shows up only there.
- No stored figure can check the open itself; only the close is compared.
- The Snapshots view lists these runs under their own label.
- Only captured bars are stored, one non-operational `bist_datastore` snapshot run per review date with the file name as its source. The import is one transaction, and a rerun adds nothing.
- DataStore publishes a month at a time, so new reviews stay `not_captured` until that month's file is imported.
