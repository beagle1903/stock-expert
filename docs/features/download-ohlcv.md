# Feature: Download OHLCV

- Yahoo is an optional secondary path. It is not part of `routine`.
- CLI tickers are alphanumeric BIST codes (optional `.IS`); invalid codes are reported and skipped.
- Fetch windows honor `--days` or Excel `--start-date`/`--end-date` with a five-day start buffer and inclusive end.
- Retries cover HTTP 429 (`Retry-After` or backoff), transient network errors, and malformed JSON. Empty, error, or zero-bar chart payloads fail that ticker without retry.
- CSV export stays under `data/` and cannot overwrite `fiyat.csv`, `performans.csv`, `teknik.csv`, or `temel.csv`.
- A download that produces zero rows, or any ticker failure while a Yahoo CSV already exists, leaves that file in place and does not write SQLite. `rows_written` is the count actually published, so a preserved file reports `0`.
- `--import-db` / Excel DB import publishes source-owned `yahoo_ohlcv` snapshot runs. Those rows do not mutate daily-CSV snapshots.
- Operational reads use an allow-list: only `daily_csv` and `legacy` snapshot runs feed ranking, selection, review pricing, and price-history (signal) windows. Every other label (`yahoo_ohlcv`, `yahoo_history_browser`, any future repair label) is non-operational by default, even on a date with no daily-CSV run. The shared filter is `_OPERATIONAL_SNAPSHOT_SQL` in `stock_expert/database.py`. Snapshot history in the Evidence Console still lists those runs.
- Known Yahoo-priced evidence (recorded before the allow-list, stays as recorded): review 89 (signal 2026-08-12, review 2026-08-13). 2026-08-13 had no daily-CSV run, only snapshot 122 (`yahoo_history_browser`, 8 tickers from `.test_tmp/aug13-yahoo-repair-bars.json`), and the old `yahoo_ohlcv` deny-list let it price the five picks and candidate outcomes. Baskets ranked in the ~10 sessions after 2026-08-13 (for example review 90's 2026-08-14 signals) also counted those 8 bars in their price-history windows. Today 2026-08-13 has no operational snapshot: a persisted `review --date 2026-08-13` passes the guard on the exact key, writes nothing new, and reports 0 of 5 picks priced (`missing_price_outcomes`, `review_run_id: null`); `review --date 2026-08-14` finds no signal snapshot or picks and persists no review row.
- Partial ticker failures still export/import only successful rows; live CSVs are never touched.
- Use this path for diagnostics or historical backfill. Trusted operator data remains the four Investing.com CSVs plus `routine`.
