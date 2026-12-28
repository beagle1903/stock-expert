from __future__ import annotations

import csv
import json
import shutil
import subprocess
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from stock_expert.config import Settings
from stock_expert.investing_csv import (
    CSV_HEADERS,
    InvestingCsvError,
    publish_extracted_tables,
    refresh_investing_csvs_command,
    validate_extracted_tables,
)


class InvestingCsvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"investing_csv_{uuid.uuid4().hex}"
        self.base_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.base_dir, ignore_errors=True)

    def _payload(self) -> dict[str, object]:
        companies = ["Adel", "Adese Gayrimenkul"]
        values = {
            "fiyat.csv": [
                ["30,80", "31,28", "30,60", "-0,04", "-0,13%", "1,17M", "18:09:59"],
                ["0,930", "0,950", "0,910", "0,010", "1,09%", "171,89M", "18:09:59"],
            ],
            "performans.csv": [
                ["-0,13", "0,98", "-3,57", "-6,67", "0,26", "26,90"],
                ["1,09", "0,00", "-7,00", "-38,82", "-67,55", "175,15"],
            ],
            "teknik.csv": [
                ["Güçlü Sat", "Sat", "Güçlü Sat", "Sat"],
                ["Güçlü Al", "Sat", "Güçlü Sat", "Sat"],
            ],
            "temel.csv": [
                ["5,79M", "8,01Mlr", "2,56B", "-29,06", "-0,54"],
                ["231,37M", "4,64Mlr", "1,34B", "17,06", "1,00"],
            ],
        }
        tables: dict[str, object] = {}
        for filename, headers in CSV_HEADERS.items():
            tables[filename] = {
                "headers": [header.strip() for header in headers],
                "rows": [[company, *row] for company, row in zip(companies, values[filename], strict=True)],
            }
        return {"tables": tables}

    def test_validates_matching_four_table_bundle(self) -> None:
        counts = validate_extracted_tables(self._payload(), min_rows=2)

        self.assertEqual(counts, {filename: 2 for filename in CSV_HEADERS})

    def test_rejects_incomplete_company_coverage(self) -> None:
        payload = self._payload()
        payload["tables"]["temel.csv"]["rows"].pop()

        with self.assertRaisesRegex(InvestingCsvError, "at least 2"):
            validate_extracted_tables(payload, min_rows=2)

    def test_rejects_header_drift(self) -> None:
        payload = self._payload()
        payload["tables"]["teknik.csv"]["headers"][1] = "Saat"

        with self.assertRaisesRegex(InvestingCsvError, "header mismatch"):
            validate_extracted_tables(payload, min_rows=2)

    def test_publishes_quoted_utf8_csv_bundle(self) -> None:
        counts = publish_extracted_tables(self._payload(), destination=self.base_dir, min_rows=2)

        self.assertEqual(counts["fiyat.csv"], 2)
        for filename, expected_headers in CSV_HEADERS.items():
            with (self.base_dir / filename).open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(rows[0], expected_headers)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[1][0], "Adel")
        self.assertTrue((self.base_dir / "fiyat.csv").read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_invalid_bundle_does_not_replace_existing_files(self) -> None:
        for filename in CSV_HEADERS:
            (self.base_dir / filename).write_text("existing", encoding="utf-8")
        payload = self._payload()
        payload["tables"]["fiyat.csv"]["rows"] = []

        with self.assertRaises(InvestingCsvError):
            publish_extracted_tables(payload, destination=self.base_dir, min_rows=2)

        for filename in CSV_HEADERS:
            self.assertEqual((self.base_dir / filename).read_text(encoding="utf-8"), "existing")

    def test_refresh_command_runs_extractor_and_publishes_bundle(self) -> None:
        script = self.base_dir / "scripts" / "investing_csv_extract.mjs"
        script.parent.mkdir()
        script.write_text("// test", encoding="utf-8")
        settings = Settings(
            base_dir=self.base_dir,
            data_dir=self.base_dir / "data",
            db_path=self.base_dir / "data" / "test.db",
        )

        def complete_extraction(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            output_path = Path(command[command.index("--output") + 1])
            output_path.write_text(json.dumps(self._payload()), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with (
            patch("stock_expert.investing_csv.shutil.which", return_value="node"),
            patch("stock_expert.investing_csv.subprocess.run", side_effect=complete_extraction) as run,
        ):
            result = json.loads(
                refresh_investing_csvs_command(
                    settings,
                    data_dir="data/live",
                    min_rows=2,
                    max_more_clicks=4,
                    timeout_seconds=30,
                )
            )

        self.assertEqual(result["rows"], {filename: 2 for filename in CSV_HEADERS})
        self.assertEqual(run.call_count, 1)
        command = run.call_args.args[0]
        self.assertIn("--max-more-clicks", command)
        self.assertTrue((self.base_dir / "data" / "live" / "fiyat.csv").exists())
        self.assertFalse(any((self.base_dir / ".test_tmp").glob("investing-csv-*")))

    def test_refresh_command_reports_browser_failure_without_publication(self) -> None:
        script = self.base_dir / "scripts" / "investing_csv_extract.mjs"
        script.parent.mkdir()
        script.write_text("// test", encoding="utf-8")
        settings = Settings(
            base_dir=self.base_dir,
            data_dir=self.base_dir / "data",
            db_path=self.base_dir / "data" / "test.db",
        )

        with (
            patch("stock_expert.investing_csv.shutil.which", return_value="node"),
            patch(
                "stock_expert.investing_csv.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="access challenge"),
            ),
        ):
            with self.assertRaisesRegex(InvestingCsvError, "access challenge"):
                refresh_investing_csvs_command(settings, min_rows=2, timeout_seconds=30)

        self.assertFalse((self.base_dir / "data" / "fiyat.csv").exists())

    def _with_symbol_column(
        self,
        payload: dict[str, object],
        symbols: dict[str, dict[str, str]],
        *,
        position: str = "after",
        header: str = "Kod",
    ) -> dict[str, object]:
        tables = payload["tables"]
        for filename, table in tables.items():
            headers = list(table["headers"])
            rows = [list(row) for row in table["rows"]]
            company_symbols = symbols[filename]
            if position == "before":
                table["headers"] = [header, *headers]
                table["rows"] = [[company_symbols[row[0]], *row] for row in rows]
            else:
                table["headers"] = [headers[0], header, *headers[1:]]
                table["rows"] = [[row[0], company_symbols[row[0]], *row[1:]] for row in rows]
        return payload

    def test_optional_kod_column_validates_when_symbols_agree(self) -> None:
        agreed = {
            filename: {"Adel": "ADEL", "Adese Gayrimenkul": "ADESE"}
            for filename in CSV_HEADERS
        }
        for position in ("before", "after"):
            with self.subTest(position=position):
                payload = self._with_symbol_column(self._payload(), agreed, position=position)
                counts = validate_extracted_tables(payload, min_rows=2)
                self.assertEqual(counts, {filename: 2 for filename in CSV_HEADERS})

    def test_optional_kod_conflict_across_tables_raises(self) -> None:
        symbols = {
            filename: {"Adel": "ADEL", "Adese Gayrimenkul": "ADESE"}
            for filename in CSV_HEADERS
        }
        symbols["performans.csv"]["Adel"] = "THYAO"
        payload = self._with_symbol_column(self._payload(), symbols, position="after")

        with self.assertRaisesRegex(InvestingCsvError, "symbol conflict"):
            validate_extracted_tables(payload, min_rows=2)

    def test_publishes_optional_kod_column_when_present(self) -> None:
        agreed = {
            filename: {"Adel": "ADEL", "Adese Gayrimenkul": "ADESE"}
            for filename in CSV_HEADERS
        }
        payload = self._with_symbol_column(self._payload(), agreed, position="after")
        publish_extracted_tables(payload, destination=self.base_dir, min_rows=2)

        with (self.base_dir / "fiyat.csv").open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[0][0], "İsim")
        self.assertEqual(rows[0][1], "Kod")
        self.assertEqual(rows[1][0], "Adel")
        self.assertEqual(rows[1][1], "ADEL")

    def _page(self, newest: str, rows: int = 100) -> list[str]:
        """Zaman values of one site page: a few thinly traded and older rows, the rest at ``newest``."""
        thin = ["13:55:08", "9:55", "24/12"]
        return [*thin, *[newest] * (rows - len(thin))]

    def _paged_payload(self, *pages: list[str]) -> dict[str, object]:
        zaman_values = [value for page in pages for value in page]
        tables: dict[str, object] = {}
        for filename, headers in CSV_HEADERS.items():
            rows = [[f"Company {number}", *["1"] * (len(headers) - 1)] for number in range(len(zaman_values))]
            if filename == "fiyat.csv":
                for row, zaman in zip(rows, zaman_values, strict=True):
                    row[-1] = zaman
            tables[filename] = {"headers": [header.strip() for header in headers], "rows": rows}
        return {"tables": tables}

    def _validate_at(self, payload: dict[str, object], now: str = "2026-12-28 18:30") -> dict[str, int]:
        with patch("stock_expert.investing_csv._now_istanbul", return_value=datetime.fromisoformat(now)):
            return validate_extracted_tables(payload, min_rows=1)

    def test_accepts_bundle_whose_pages_are_all_current(self) -> None:
        bundles = {
            "after the close": [self._page("18:09:58"), self._page("18:05"), self._page("18:09:59", rows=62)],
            "dates only": [["28/12"] * 100, ["28/12"] * 100],
            "exactly 5 minutes behind": [self._page("18:04:58"), self._page("18:09:58")],
            "tail too short to judge": [self._page("18:09:58"), ["17:31:50"] * 19],
        }
        for name, pages in bundles.items():
            with self.subTest(name):
                counts = self._validate_at(self._paged_payload(*pages))
                self.assertEqual(counts["fiyat.csv"], sum(len(page) for page in pages))

    def test_rejects_stale_page(self) -> None:
        fresh, stale = self._page("18:09:58"), self._page("17:31:50")
        dates = ["28/12"] * 100
        bundles = {
            "first": ([stale, fresh, fresh], "rows 1-100 .*17:31:50.*18:09:58"),
            "middle": ([fresh, stale, fresh], "rows 101-200 .*17:31:50.*18:09:58"),
            "short last": ([fresh, fresh, self._page("17:31:50", rows=62)], "rows 201-262 .*17:31:50"),
            "shortest judged tail": ([fresh, ["17:31:50"] * 20], "rows 101-120 .*17:31:50"),
            "one second over 5 minutes": ([self._page("18:04:57"), fresh], "rows 1-100 .*18:04:57"),
            "short tail is newer": ([self._page("18:04:57"), ["18:09:58"] * 19], "rows 1-100 .*18:04:57"),
            "two stale pages": ([stale, fresh, stale], "rows 1-100 .*rows 201-300 "),
            "older date": ([dates, ["25/12"] * 100, dates], "rows 101-200 .*25/12.*28/12"),
            "dates among times": ([fresh, dates, fresh], "rows 101-200 .*28/12.*time"),
        }
        for name, (pages, message) in bundles.items():
            with self.subTest(name), self.assertRaisesRegex(InvestingCsvError, message):
                self._validate_at(self._paged_payload(*pages))

    def test_whole_bundle_must_reach_the_close_once_the_session_is_over(self) -> None:
        cases = [
            ("14:00:00", "2026-12-28 14:16", True),
            ("14:00:00", "2026-12-28 18:09", True),
            ("14:00:00", "2026-12-28 18:10", False),
            ("14:00:00", "2026-12-28 18:30", False),
            ("18:04:59", "2026-12-28 18:30", False),
            ("18:05:00", "2026-12-28 18:30", True),
            ("12:39:00", "2026-10-28 18:30", True),  # half day
            ("14:00:00", "2026-12-26 18:30", True),  # Saturday
        ]
        for newest, now, accepted in cases:
            # Not _page(): its 13:55:08 row would be the newest of a half-day bundle.
            payload = self._paged_payload([newest] * 100, [newest] * 100)
            with self.subTest(newest=newest, now=now):
                if accepted:
                    self._validate_at(payload, now)
                else:
                    with self.assertRaisesRegex(InvestingCsvError, f"rows 1-200 .*{newest}"):
                        self._validate_at(payload, now)

    def test_stale_page_check_ignores_optional_kod_column(self) -> None:
        for position in ("before", "after"):
            for newest, accepted in (("18:09:58", True), ("17:31:50", False)):
                payload = self._paged_payload(self._page(newest), self._page("18:09:58"))
                codes = {f"Company {number}": f"KOD{number}" for number in range(200)}
                self._with_symbol_column(payload, {name: codes for name in CSV_HEADERS}, position=position)
                with self.subTest(position=position, newest=newest):
                    if accepted:
                        self._validate_at(payload)
                    else:
                        with self.assertRaisesRegex(InvestingCsvError, "rows 1-100 "):
                            self._validate_at(payload)

    def test_stale_page_does_not_replace_existing_files(self) -> None:
        for filename in CSV_HEADERS:
            (self.base_dir / filename).write_text("existing", encoding="utf-8")
        payload = self._paged_payload(self._page("17:31:50"), self._page("18:09:58"))

        with (
            patch(
                "stock_expert.investing_csv._now_istanbul",
                return_value=datetime.fromisoformat("2026-12-28 18:30"),
            ),
            self.assertRaisesRegex(InvestingCsvError, "rows 1-100 "),
        ):
            publish_extracted_tables(payload, destination=self.base_dir, min_rows=1)

        for filename in CSV_HEADERS:
            self.assertEqual((self.base_dir / filename).read_text(encoding="utf-8"), "existing")
