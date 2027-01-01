"""Borsa Istanbul DataStore end-of-day files as open-to-close evidence (GitHub issue #121).

The file layout follows the published format: two header rows (Turkish, English),
UTF-8, semicolons. Every price here is invented; real files must not enter the repo.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from stock_expert import cli
from stock_expert.config import Settings
from stock_expert.database import BIST_DATASTORE_SOURCE, OPERATIONAL_SNAPSHOT_SOURCES, connect
from stock_expert.datastore import DatastoreFileError, import_datastore_command, read_datastore_file
from stock_expert.web_api import load_review_by_id, load_snapshot_detail, load_snapshot_history
from tests.test_open_close_returns import SIGNAL_DATE, TICKERS, TRADE_DATE, OpenCloseReviewTestCase

TURKISH = "TARIH;ISLEM  KODU;BULTEN ADI;ONCEKI KAPANIS FIYATI;ACILIS FIYATI;ACILIS SEANSI FIYATI;KAPANIS FIYATI;TOPLAM ISLEM ADEDI"
ENGLISH = "DATE;INSTRUMENT SERIES CODE;INSTRUMENT NAME;PREVIOUS LAST PRICE;OPENING PRICE;OPENING SESSION PRICE;CLOSING PRICE;TOTAL TRADED VOLUME"


def _row(day: date, code: str, open_price: object, close_price: object) -> str:
    return f"{day.isoformat()};{code};INVENTED AS;10;{open_price};99;{close_price};1000"


class DatastoreTestCase(OpenCloseReviewTestCase):
    def _write(self, settings: Settings, rows: list[str], name: str = "PP_GUNSONUFIYATHACIM.M.202611.csv") -> Path:
        path = settings.base_dir / "datastore" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("\n".join([TURKISH, ENGLISH, *rows]) + "\n", encoding="utf-8")
        return path

    def _reviewed_settings(self, name: str) -> Settings:
        settings = self._settings(name)
        self._seed(settings)
        self._review_flow(settings)
        return settings

    def _agreeing_rows(self) -> list[str]:
        return [
            _row(TRADE_DATE, f"{ticker}.E", self._stored_close(ticker) / 1.01, self._stored_close(ticker))
            for ticker in TICKERS
        ]

    def _import(self, settings: Settings, *paths: Path, dry_run: bool = False) -> dict[str, object]:
        return json.loads(import_datastore_command(settings, [str(path) for path in paths], dry_run=dry_run))

    def _counts(self, settings: Settings) -> list[tuple]:
        return self._rows(
            settings,
            "SELECT (SELECT COUNT(*) FROM snapshot_runs), (SELECT COUNT(*) FROM stocks), "
            "(SELECT COUNT(*) FROM open_close_returns)",
        )


class DatastoreFileTests(DatastoreTestCase):
    def test_reads_equities_and_takes_the_first_price_of_the_day(self) -> None:
        settings = self._settings("read")
        path = self._write(
            settings,
            [
                _row(TRADE_DATE, "AAA.E", 10.5, 11),
                _row(TRADE_DATE, "AAA.F", 1, 2),  # not an equity series
                _row(TRADE_DATE, "BBB.E", 0, 11),  # never traded
                _row(TRADE_DATE, "CCC.E", "", ""),
            ],
        )
        bars = read_datastore_file(path)
        self.assertEqual([(bar.ticker, bar.day, bar.open_price, bar.close_price) for bar in bars], [("AAA", TRADE_DATE, 10.5, 11.0)])
        self.assertEqual(bars[0].volume, 1000.0)

    def test_rejects_a_file_it_does_not_understand(self) -> None:
        settings = self._settings("bad")
        path = self._write(settings, [])
        for text, message in (
            ("", "ACILIS FIYATI"),
            ("TARIH;ISLEM KODU;KAPANIS FIYATI;TOPLAM ISLEM ADEDI\n", "ACILIS FIYATI"),
            (f"{TURKISH}\n{ENGLISH}\n19/11/2026;AAA.E;X;10;10;10;11;1\n", "line 3"),
            (f"{TURKISH}\n{ENGLISH}\n2026-11-19;AAA.E;X;10;10,5;10;11;1\n", "line 3"),
            (f"{TURKISH}\n{ENGLISH}\n2026-11-19;AAA.E;X\n", "line 3"),
            # An extra separator would shift the previous close into the open.
            (f"{TURKISH}\n{ENGLISH}\n2026-11-19;AAA.E;X;Y;10;10.9;11.02;11;1000\n", "line 3"),
            # A stray quote must not merge two rows.
            (
                f"{TURKISH}\n{ENGLISH}\n2026-11-19;AAA.E;\"X;10;10;10;11;1\n2026-11-19;BBB.E;Y\";10;20;20;21;1\n",
                "line 3",
            ),
            # Without the English header the first data row would vanish.
            (f"{TURKISH}\n2026-11-19;AAA.E;X;10;10;10;11;1\n", "line 2"),
        ):
            with self.subTest(text=text[-40:]):
                path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(DatastoreFileError, message):
                    read_datastore_file(path)

        path.write_bytes(f"{TURKISH}\n{ENGLISH}\n2026-11-19;AAA.E;\u015e;10;10;10;11;1\n".encode("cp1254"))
        with self.assertRaisesRegex(DatastoreFileError, "UTF-8"):
            read_datastore_file(path)


class DatastoreImportTests(DatastoreTestCase):
    def test_captures_reviewed_pairs_only_and_leaves_primary_evidence_alone(self) -> None:
        settings = self._reviewed_settings("ds_capture")
        before = self._primary_evidence(settings)
        runs, stocks, _ = self._counts(settings)[0]
        reviewed = self._reviewed_tickers(settings)
        path = self._write(
            settings,
            [*self._agreeing_rows(), _row(TRADE_DATE, "ZZZ.E", 1, 9), _row(SIGNAL_DATE, "T0.E", 50, 60)],
        )

        report = self._import(settings, path)

        self.assertEqual(
            (report["reviewed"], report["already_captured"], report["captured"]), (len(reviewed), 0, len(reviewed))
        )
        self.assertEqual((report["disagreements"], report["missing"]), ([], []))
        rows = self._open_close_rows(settings)
        self.assertEqual({row["ticker"] for row in rows}, reviewed)
        for row in rows:
            self.assertEqual((row["source_label"], row["review_date"]), (BIST_DATASTORE_SOURCE, TRADE_DATE.isoformat()))
            self.assertAlmostEqual(row["return_pct"], 0.01, places=5)
        self.assertEqual(self._primary_evidence(settings), before)
        # Only the captured bars are stored, in one non-operational run that names the file.
        self.assertEqual(self._counts(settings), [(runs + 1, stocks + len(reviewed), len(reviewed))])
        self.assertNotIn(BIST_DATASTORE_SOURCE, OPERATIONAL_SNAPSHOT_SOURCES)
        self.assertEqual(
            self._rows(settings, f"SELECT source_dir FROM snapshot_runs WHERE source_label = '{BIST_DATASTORE_SOURCE}'"),
            [(path.name,)],
        )

        # A rerun changes nothing.
        counts = self._counts(settings)
        rerun = self._import(settings, path)
        self.assertEqual((rerun["already_captured"], rerun["captured"]), (len(reviewed), 0))
        self.assertEqual(self._counts(settings), counts)

        review = load_review_by_id(settings, 1)
        self.assertEqual(review["openToClose"]["source"], BIST_DATASTORE_SOURCE)
        self.assertEqual(review["openToClose"]["basis"], "open_to_close")

    def test_next_daily_snapshot_is_still_compared_with_the_previous_daily_one(self) -> None:
        settings = self._reviewed_settings("ds_history")
        latest = "SELECT MAX(id) FROM snapshot_runs"
        daily_id = self._rows(settings, latest)[0][0]
        self._import(settings, self._write(settings, self._agreeing_rows()))
        imported_id = self._rows(settings, latest)[0][0]
        self.assertGreater(imported_id, daily_id)
        with connect(settings) as conn:
            next_id = conn.execute(
                "INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir) VALUES ('2026-11-20', 'daily_csv', 'x')"
            ).lastrowid
        self.assertEqual(load_snapshot_detail(settings, next_id)["comparison"]["priorSnapshotId"], daily_id)
        # The import stays listed under its own label.
        listed = {item["id"]: item["source"] for item in load_snapshot_history(settings)}
        self.assertEqual(listed[imported_id], BIST_DATASTORE_SOURCE)

    def test_disagreeing_and_missing_bars_are_reported_and_not_stored(self) -> None:
        settings = self._reviewed_settings("ds_disagree")
        counts = self._counts(settings)
        wrong, *absent = sorted(self._reviewed_tickers(settings))
        path = self._write(settings, [_row(TRADE_DATE, f"{wrong}.E", 20, 21)])

        report = self._import(settings, path)

        self.assertEqual(report["captured"], 0)
        self.assertEqual([item["ticker"] for item in report["disagreements"]], [wrong])
        self.assertEqual(report["disagreements"][0]["bar_close"], 21.0)
        self.assertEqual([item["ticker"] for item in report["missing"]], absent)
        self.assertEqual(self._counts(settings), counts)

    def test_dry_run_reports_the_same_and_writes_nothing(self) -> None:
        settings = self._reviewed_settings("ds_dry")
        counts = self._counts(settings)
        path = self._write(settings, self._agreeing_rows())
        dry = self._import(settings, path.parent, dry_run=True)
        self.assertTrue(dry.pop("dry_run"))
        self.assertEqual(self._counts(settings), counts)
        real = self._import(settings, path.parent)
        self.assertFalse(real.pop("dry_run"))
        self.assertEqual(dry, real)

    def test_never_replaces_a_captured_row(self) -> None:
        settings = self._reviewed_settings("ds_keep")
        self._wild_yahoo(settings, [TRADE_DATE])
        rows = self._open_close_rows(settings)
        self.assertTrue(rows)
        self.assertEqual(self._import(settings, self._write(settings, self._agreeing_rows()))["captured"], 0)
        self.assertEqual(self._open_close_rows(settings), rows)

    def test_conflicting_copies_or_an_empty_folder_stop_the_import(self) -> None:
        settings = self._reviewed_settings("ds_conflict")
        counts = self._counts(settings)
        rows = self._agreeing_rows()
        first = self._write(settings, rows)
        same = self._write(settings, rows, "PP_GUNSONUFIYATHACIM.M.202611-copy.csv")
        self.assertGreater(self._import(settings, first, same, dry_run=True)["captured"], 0)
        other = self._write(settings, [_row(TRADE_DATE, "T0.E", 1, 2)], "other.csv")
        with self.assertRaisesRegex(DatastoreFileError, "T0"):
            self._import(settings, first, other)
        empty = settings.base_dir / "empty"
        empty.mkdir()
        for missing in (empty, settings.base_dir / "nowhere.csv"):
            with self.assertRaises(DatastoreFileError):
                self._import(settings, missing)
        self.assertEqual(self._counts(settings), counts)


class DatastoreCliTests(DatastoreTestCase):
    def _main(self, settings: Settings, *argv: str) -> tuple[int, str, str]:
        with (
            patch("stock_expert.cli.get_settings", return_value=settings),
            patch("sys.argv", ["stocks", "import-datastore-prices", *argv]),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            return cli.main(), stdout.getvalue(), stderr.getvalue()

    def test_command_imports_and_reports_bad_input_on_stderr(self) -> None:
        settings = self._reviewed_settings("ds_cli")
        path = self._write(settings, self._agreeing_rows())
        code, out, _ = self._main(settings, "--input", str(path), "--dry-run")
        self.assertEqual((code, json.loads(out)["dry_run"]), (0, True))
        code, out, _ = self._main(settings, "--input", str(path))
        self.assertEqual(code, 0)
        self.assertGreater(json.loads(out)["captured"], 0)
        code, _, err = self._main(settings, "--input", str(path) + ".nope")
        self.assertEqual(code, 1)
        self.assertIn("import-datastore-prices: ", err)
        with connect(settings) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
