from __future__ import annotations

import csv
import io
import json
import shutil
import unittest
import uuid
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

from stock_expert.config import Settings
from stock_expert.database import connect, init_db
from stock_expert.yahoo import (
    YahooChartError,
    YahooRefusedError,
    download_ohlcv_command,
    fetch_yahoo_ohlcv,
    fetch_yahoo_ohlcv_with_retry,
    import_ohlcv_excel_command,
    load_tickers_from_excel,
    normalize_yahoo_symbol,
    write_ohlcv_csv,
)


class _FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


class YahooTestCase(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"yahoo_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.settings)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def _history(self) -> list[dict[str, object]]:
        return [
            {
                "date": "2026-04-20",
                "open": 10.0,
                "high": 12.0,
                "low": 9.0,
                "close": 11.0,
                "volume": 1000,
            },
            {
                "date": "2026-04-21",
                "open": 11.0,
                "high": 13.0,
                "low": 10.0,
                "close": 12.0,
                "volume": 2000,
            },
        ]


class YahooTests(YahooTestCase):
    def test_normalize_yahoo_symbol_handles_local_and_qualified_codes(self) -> None:
        self.assertEqual(normalize_yahoo_symbol(" adel "), ("ADEL.IS", "ADEL"))
        self.assertEqual(normalize_yahoo_symbol("adel.is"), ("ADEL.IS", "ADEL"))
        with self.assertRaises(ValueError):
            normalize_yahoo_symbol("../etc")

    def test_fetch_yahoo_ohlcv_parses_rows_and_skips_null_quotes(self) -> None:
        timestamps = [
            int(datetime(2026, 4, 20, tzinfo=UTC).timestamp()),
            int(datetime(2026, 4, 21, tzinfo=UTC).timestamp()),
        ]
        payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": timestamps,
                        "indicators": {
                            "quote": [
                                {
                                    "open": [10.12345, None],
                                    "high": [12.0, 13.0],
                                    "low": [9.0, 10.0],
                                    "close": [11.98765, 12.0],
                                    "volume": [1000, 2000],
                                }
                            ]
                        },
                    }
                ]
            }
        }

        with patch("stock_expert.yahoo.urlopen", return_value=_FakeResponse(payload)) as urlopen:
            rows = fetch_yahoo_ohlcv("ADEL.IS", 5)

        self.assertEqual(
            rows,
            [
                {
                    "date": "2026-04-20",
                    "open": 10.1235,
                    "high": 12.0,
                    "low": 9.0,
                    "close": 11.9877,
                    "volume": 1000,
                }
            ],
        )
        self.assertIn("ADEL.IS", urlopen.call_args.args[0])
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 20)

    def test_fetch_yahoo_ohlcv_uses_requested_start_and_end_epochs(self) -> None:
        payload = {"chart": {"result": [{"timestamp": [], "indicators": {"quote": [{}]}}]}}
        with patch("stock_expert.yahoo.urlopen", return_value=_FakeResponse(payload)) as urlopen:
            with self.assertRaises(YahooChartError):
                fetch_yahoo_ohlcv("ADEL.IS", start_date=date(2026, 3, 1), end_date=date(2026, 3, 31))

        query = parse_qs(urlparse(urlopen.call_args.args[0]).query)
        period1 = datetime.fromtimestamp(int(query["period1"][0]), UTC).date()
        period2 = datetime.fromtimestamp(int(query["period2"][0]), UTC).date()
        self.assertEqual(period1, date(2026, 2, 24))
        self.assertEqual(period2, date(2026, 4, 1))

    def test_fetch_yahoo_ohlcv_rejects_empty_and_error_chart_payloads(self) -> None:
        with patch("stock_expert.yahoo.urlopen", return_value=_FakeResponse({"chart": {"result": None}})):
            with self.assertRaises(YahooChartError):
                fetch_yahoo_ohlcv("ADEL.IS", days=5)
        with patch(
            "stock_expert.yahoo.urlopen",
            return_value=_FakeResponse({"chart": {"result": None, "error": {"description": "Not found"}}}),
        ):
            with self.assertRaises(YahooChartError):
                fetch_yahoo_ohlcv("ADEL.IS", days=5)
        with patch(
            "stock_expert.yahoo.urlopen",
            return_value=_FakeResponse({"chart": {"result": [{"timestamp": [], "indicators": {"quote": [{}]}}]}}),
        ):
            with self.assertRaises(YahooChartError):
                fetch_yahoo_ohlcv("ADEL.IS", days=5)

    def test_retry_uses_retry_after_for_http_429(self) -> None:
        error = HTTPError("https://example.test", 429, "rate limited", {"Retry-After": "2"}, io.BytesIO())
        with (
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=[error, self._history()]),
            patch("stock_expert.yahoo.random.uniform", return_value=0.0),
            patch("stock_expert.yahoo.time.sleep") as sleep,
        ):
            rows = fetch_yahoo_ohlcv_with_retry("ADEL.IS", 5, max_retries=1, pause_seconds=0.5)

        self.assertEqual(rows, self._history())
        sleep.assert_called_once_with(2.0)

    def test_retry_handles_transient_url_error_and_then_raises_when_exhausted(self) -> None:
        error = URLError("offline")
        with (
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=[error, self._history()]),
            patch("stock_expert.yahoo.random.uniform", return_value=0.0),
            patch("stock_expert.yahoo.time.sleep") as sleep,
        ):
            rows = fetch_yahoo_ohlcv_with_retry("ADEL.IS", 5, max_retries=1, pause_seconds=0.25)

        self.assertEqual(rows, self._history())
        sleep.assert_called_once_with(0.25)

        with patch("stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=error):
            with self.assertRaises(URLError):
                fetch_yahoo_ohlcv_with_retry("ADEL.IS", 5, max_retries=0, pause_seconds=0.25)

    def test_retry_handles_malformed_json_then_succeeds(self) -> None:
        with (
            patch(
                "stock_expert.yahoo.fetch_yahoo_ohlcv",
                side_effect=[json.JSONDecodeError("bad", "doc", 0), self._history()],
            ),
            patch("stock_expert.yahoo.random.uniform", return_value=0.0),
            patch("stock_expert.yahoo.time.sleep") as sleep,
        ):
            rows = fetch_yahoo_ohlcv_with_retry("ADEL.IS", 5, max_retries=1, pause_seconds=0.5)

        self.assertEqual(rows, self._history())
        sleep.assert_called_once_with(0.5)

    def test_load_tickers_from_minimal_excel_deduplicates_and_filters(self) -> None:
        workbook = self.settings.base_dir / "tickers.xlsx"
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
          <sheetData>
            <row><c t="inlineStr"><is><t>KOD</t></is></c></row>
            <row><c t="inlineStr"><is><t>adel</t></is></c></row>
            <row><c t="inlineStr"><is><t>ADEL</t></is></c></row>
            <row><c t="inlineStr"><is><t>THY-AO</t></is></c></row>
            <row><c t="inlineStr"><is><t>TOO-LONG-CODE</t></is></c></row>
            <row></row>
          </sheetData>
        </worksheet>"""
        with zipfile.ZipFile(workbook, "w") as archive:
            archive.writestr("xl/worksheets/sheet1.xml", xml)

        self.assertEqual(load_tickers_from_excel(workbook), ["ADEL", "THYAO"])

    def test_write_ohlcv_csv_writes_header_and_rows(self) -> None:
        output = self.settings.data_dir / "out.csv"
        row = {
            "ticker": "ADEL",
            "yahoo_symbol": "ADEL.IS",
            **self._history()[0],
        }

        write_ohlcv_csv(output, [row])

        with output.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["ticker"], "ADEL")
        self.assertEqual(rows[0]["close"], "11.0")

    def test_download_command_records_success_failure_and_optional_import(self) -> None:
        failure = URLError("offline")
        with (
            patch(
                "stock_expert.yahoo.fetch_yahoo_ohlcv_with_retry",
                side_effect=[self._history(), failure],
            ),
            patch("stock_expert.yahoo.time.sleep") as sleep,
            patch("stock_expert.yahoo.persist_yahoo_prices") as persist_yahoo_prices,
        ):
            payload = json.loads(
                download_ohlcv_command(
                    self.settings,
                    tickers=["ADEL", "FAIL"],
                    days=5,
                    output_path="data/download.csv",
                    import_db=True,
                    pause_seconds=0.1,
                    max_retries=2,
                )
            )

        self.assertEqual(payload["downloaded_tickers"], ["ADEL"])
        self.assertEqual(payload["rows_written"], 2)
        self.assertEqual(payload["rows_imported"], 2)
        self.assertEqual(payload["failures"][0]["ticker"], "FAIL")
        self.assertEqual(
            payload["open_close"], {"reviewed": 0, "captured": 0, "not_captured": 0, "disagreements": []}
        )
        self.assertTrue((self.settings.data_dir / "download.csv").exists())
        self.assertEqual(len(persist_yahoo_prices.call_args.args[1]), 2)
        # The batch is stamped with the fetch start, not its save time (#50).
        fetched_at = persist_yahoo_prices.call_args.kwargs["fetched_at"]
        self.assertIsNotNone(fetched_at.tzinfo)
        sleep.assert_called_once_with(0.1)

    def test_download_command_preserves_existing_csv_when_all_tickers_fail(self) -> None:
        output = self.settings.data_dir / "yahoo_ohlcv.csv"
        output.write_text("trusted\n", encoding="utf-8")
        with (
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv_with_retry", side_effect=URLError("offline")),
            patch("stock_expert.yahoo.persist_yahoo_prices") as persist_yahoo_prices,
        ):
            payload = json.loads(
                download_ohlcv_command(
                    self.settings,
                    tickers=["FAIL"],
                    days=5,
                    output_path="data/yahoo_ohlcv.csv",
                    import_db=True,
                    pause_seconds=0.0,
                    max_retries=0,
                )
            )

        self.assertEqual(payload["rows_written"], 0)
        self.assertTrue(payload["preserved_existing_output"])
        self.assertEqual(output.read_text(encoding="utf-8"), "trusted\n")
        persist_yahoo_prices.assert_not_called()

    def test_download_command_preserves_existing_csv_on_partial_failure(self) -> None:
        output = self.settings.data_dir / "yahoo_ohlcv.csv"
        output.write_text("trusted\n", encoding="utf-8")
        failure = URLError("offline")
        with (
            patch(
                "stock_expert.yahoo.fetch_yahoo_ohlcv_with_retry",
                side_effect=[self._history(), failure],
            ),
            patch("stock_expert.yahoo.time.sleep"),
            patch("stock_expert.yahoo.persist_yahoo_prices") as persist_yahoo_prices,
        ):
            payload = json.loads(
                download_ohlcv_command(
                    self.settings,
                    tickers=["ADEL", "FAIL"],
                    days=5,
                    output_path="data/yahoo_ohlcv.csv",
                    import_db=True,
                    pause_seconds=0.0,
                    max_retries=0,
                )
            )

        self.assertEqual(payload["rows_written"], 0)
        self.assertTrue(payload["preserved_existing_output"])
        self.assertEqual(payload["rows_imported"], 0)
        self.assertEqual(output.read_text(encoding="utf-8"), "trusted\n")
        persist_yahoo_prices.assert_not_called()

    def test_download_command_rejects_live_csv_output_path(self) -> None:
        with self.assertRaises(ValueError):
            download_ohlcv_command(
                self.settings,
                tickers=["ADEL"],
                days=5,
                output_path="data/fiyat.csv",
                import_db=False,
                pause_seconds=0.0,
                max_retries=0,
            )

    def test_download_command_can_export_without_database_import(self) -> None:
        with (
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv_with_retry", return_value=self._history()),
            patch("stock_expert.yahoo.persist_yahoo_prices") as persist_yahoo_prices,
        ):
            payload = json.loads(
                download_ohlcv_command(
                    self.settings,
                    tickers=["ADEL"],
                    days=5,
                    output_path="data/download.csv",
                    import_db=False,
                    pause_seconds=0.0,
                    max_retries=0,
                )
            )

        self.assertEqual(payload["rows_imported"], 0)
        persist_yahoo_prices.assert_not_called()

    def test_excel_import_filters_range_batches_and_reports_failures(self) -> None:
        failure = HTTPError("https://example.test", 500, "bad", {}, io.BytesIO())
        histories = [self._history(), self._history(), failure]
        with (
            patch("stock_expert.yahoo.load_tickers_from_excel", return_value=["ADEL", "THYAO", "FAIL"]),
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv_with_retry", side_effect=histories),
            patch("stock_expert.yahoo.time.sleep") as sleep,
            patch("stock_expert.yahoo.persist_yahoo_prices") as persist_yahoo_prices,
        ):
            payload = json.loads(
                import_ohlcv_excel_command(
                    self.settings,
                    input_path="tickers.xlsx",
                    start_date="2026-04-21",
                    end_date="2026-04-21",
                    pause_seconds=0.1,
                    max_retries=1,
                    batch_size=2,
                    batch_pause_seconds=0.5,
                )
            )

        self.assertEqual(payload["parsed_tickers"], 3)
        self.assertEqual(payload["rows_written"], 2)
        self.assertEqual(payload["rows_imported"], 2)
        self.assertEqual(payload["failure_count"], 1)
        self.assertEqual(payload["sample_failures"][0]["ticker"], "FAIL")
        self.assertEqual(len(persist_yahoo_prices.call_args.args[1]), 2)
        self.assertEqual(sleep.call_count, 3)


class SourceRefusalTests(YahooTestCase):
    """A refusal by Yahoo ends the run; a problem with one ticker does not (#121)."""

    def _refusal(self, code: int = 429, headers: dict[str, str] | None = None) -> HTTPError:
        return HTTPError("https://example.test", code, "refused", headers or {}, io.BytesIO())

    def _download(self, tickers: list[str], max_retries: int = 0) -> dict[str, object]:
        return json.loads(
            download_ohlcv_command(
                self.settings,
                tickers=tickers,
                days=5,
                output_path="data/download.csv",
                import_db=True,
                pause_seconds=0.0,
                max_retries=max_retries,
            )
        )

    def _stored_rows(self) -> tuple[int, int]:
        with connect(self.settings) as conn:
            return (
                conn.execute("SELECT COUNT(*) FROM snapshot_runs").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0],
            )

    def test_refusal_stops_at_the_first_refused_ticker(self) -> None:
        for code in (401, 403, 429):
            with (
                self.subTest(code=code),
                patch("stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=self._refusal(code)) as fetch,
                patch("stock_expert.yahoo.time.sleep"),
            ):
                with self.assertRaises(YahooRefusedError) as caught:
                    self._download(["AAA", "BBB", "CCC"])
                self.assertEqual([call.args[0] for call in fetch.call_args_list], ["AAA.IS"])
                message = str(caught.exception)
                self.assertIn(f"HTTP {code}", message)
                self.assertIn("ticker 1 of 3", message)
                self.assertIn("nothing was written", message)

    def test_refusal_after_good_tickers_writes_nothing(self) -> None:
        with (
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=[self._history(), self._refusal()]),
            patch("stock_expert.yahoo.time.sleep"),
        ):
            with self.assertRaisesRegex(YahooRefusedError, "ticker 2 of 3"):
                self._download(["AAA", "BBB", "CCC"])
        self.assertEqual(self._stored_rows(), (0, 0))
        self.assertFalse((self.settings.data_dir / "download.csv").exists())

    def test_excel_import_stops_on_refusal_and_writes_nothing(self) -> None:
        with (
            patch("stock_expert.yahoo.load_tickers_from_excel", return_value=["AAA", "BBB", "CCC"]),
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=[self._history(), self._refusal()]) as fetch,
            patch("stock_expert.yahoo.time.sleep"),
        ):
            with self.assertRaisesRegex(YahooRefusedError, "ticker 2 of 3"):
                import_ohlcv_excel_command(
                    self.settings,
                    input_path="tickers.xlsx",
                    start_date="2026-04-20",
                    end_date="2026-04-21",
                    pause_seconds=0.0,
                    max_retries=0,
                    batch_size=0,
                    batch_pause_seconds=0.0,
                )
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self._stored_rows(), (0, 0))

    def test_a_passing_429_and_a_one_ticker_problem_do_not_stop_the_run(self) -> None:
        missing = HTTPError("https://example.test", 404, "Not Found", {}, io.BytesIO())
        with (
            patch(
                "stock_expert.yahoo.fetch_yahoo_ohlcv",
                side_effect=[self._refusal(), self._history(), missing, URLError("timed out"), self._history()],
            ),
            patch("stock_expert.yahoo.time.sleep"),
        ):
            # AAA recovers on its retry, BBB is unknown, CCC times out once and recovers.
            payload = self._download(["AAA", "BBB", "CCC"], max_retries=1)
        self.assertEqual(payload["downloaded_tickers"], ["AAA", "CCC"])
        self.assertEqual([item["ticker"] for item in payload["failures"]], ["BBB"])
        self.assertGreater(payload["rows_imported"], 0)

    def test_a_long_retry_after_is_a_refusal_not_a_long_sleep(self) -> None:
        with (
            patch(
                "stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=self._refusal(headers={"Retry-After": "3600"})
            ) as fetch,
            patch("stock_expert.yahoo.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(YahooRefusedError, "Retry-After: 3600"):
                self._download(["AAA", "BBB"], max_retries=4)
        self.assertEqual(fetch.call_count, 1)
        sleep.assert_not_called()

    def test_an_http_date_retry_after_falls_back_to_backoff(self) -> None:
        error = self._refusal(headers={"Retry-After": "Fri, 01 Jan 2027 09:00:00 GMT"})
        with (
            patch("stock_expert.yahoo.fetch_yahoo_ohlcv", side_effect=[error, self._history()]),
            patch("stock_expert.yahoo.random.uniform", return_value=0.0),
            patch("stock_expert.yahoo.time.sleep") as sleep,
        ):
            self.assertEqual(
                fetch_yahoo_ohlcv_with_retry("AAA.IS", 5, max_retries=1, pause_seconds=0.5), self._history()
            )
        sleep.assert_called_once_with(0.5)


if __name__ == "__main__":
    unittest.main()
