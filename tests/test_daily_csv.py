from __future__ import annotations

import csv
import json
import shutil
import sqlite3
import unittest
import uuid
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import patch

from stock_expert.config import Settings
from stock_expert.daily_csv import (
    DailyCsvError,
    _load_ticker_map,
    _normalize_key,
    _parse_number,
    _resolve_ticker,
    _validate_live_ticker_coverage,
    MIN_LIVE_SOURCE_ROWS,
    import_daily_csv_command,
    import_daily_csv_folder_command,
    MarketDateCheck,
    inspect_market_date,
    market_date_consensus_problem,
    validate_market_date,
)
from stock_expert.database import (
    create_snapshot_run,
    get_latest_snapshot_id,
    get_market_snapshots_for_date,
    init_db,
    upsert_market_snapshots,
)
from stock_expert.models import MarketSnapshot


def _fiyat(zaman: str, name: str = "Adel") -> dict[str, str]:
    return {"ISIM": name, "ZAMAN": zaman}


class MarketDateTests(unittest.TestCase):
    def test_modal_date_and_stale_rows(self) -> None:
        rows = [_fiyat("18/12", f"Co {i}") for i in range(5)] + [_fiyat("17/12", "Old"), _fiyat("12/08", "Older")]
        check = inspect_market_date(rows, date(2026, 12, 18))
        self.assertEqual(check.market_date, date(2026, 12, 18))
        self.assertEqual(check.status, "match")
        self.assertEqual((check.modal_row_count, check.dated_row_count), (5, 7))
        self.assertEqual(check.stale_rows, frozenset({5, 6}))

    def test_year_boundary_resolves_last_year_rows(self) -> None:
        # A 31/12 row imported on 2 January belongs to the previous year and is stale.
        rows = [_fiyat("02/01", "A"), _fiyat("02/01", "B"), _fiyat("31/12", "C")]
        check = inspect_market_date(rows, date(2027, 1, 2))
        self.assertEqual(check.market_date, date(2027, 1, 2))
        self.assertEqual(check.stale_rows, frozenset({2}))

    def test_year_boundary_modal_date_is_last_year(self) -> None:
        rows = [_fiyat("31/12", "A"), _fiyat("31/12", "B")]
        check = inspect_market_date(rows, date(2027, 1, 4))
        self.assertEqual(check.market_date, date(2026, 12, 31))
        self.assertEqual(check.status, "mismatch")

    def test_later_day_month_than_market_date_is_last_year_not_future(self) -> None:
        rows = [_fiyat("18/12", "A"), _fiyat("18/12", "B"), _fiyat("27/12", "C")]
        check = inspect_market_date(rows, date(2026, 12, 18))
        self.assertEqual(check.stale_rows, frozenset({2}))

    def test_intraday_time_counts_as_the_capture_day(self) -> None:
        rows = [_fiyat("10:59:54", "A"), _fiyat("11:02", "B"), _fiyat("17/12", "C")]
        with patch("stock_expert.daily_csv._local_today", return_value=date(2026, 12, 18)):
            check = inspect_market_date(rows, date(2026, 12, 18))
        self.assertEqual(check.market_date, date(2026, 12, 18))
        self.assertEqual(check.status, "match")
        self.assertEqual(check.stale_rows, frozenset({2}))

    def test_intraday_file_does_not_pass_as_an_earlier_session(self) -> None:
        # Monday's session: traded rows show times, untraded rows still show Friday.
        rows = [_fiyat("11:02", "A"), _fiyat("11:05", "B"), _fiyat("12/12", "C")]
        with patch("stock_expert.daily_csv._local_today", return_value=date(2026, 12, 14)):
            check = inspect_market_date(rows, date(2026, 12, 12))
        self.assertEqual(check.market_date, date(2026, 12, 14))
        self.assertEqual(check.status, "mismatch")

    def test_missing_or_blank_zaman_is_unavailable_not_stale(self) -> None:
        rows = [{"ISIM": "A"}, _fiyat(""), _fiyat("n/a", "C")]
        check = inspect_market_date(rows, date(2026, 12, 18))
        self.assertIsNone(check.market_date)
        self.assertEqual(check.status, "unavailable")
        self.assertEqual(check.zaman_missing_count, 3)
        self.assertEqual(check.stale_count, 0)

    def test_blank_rows_are_kept_and_non_equity_rows_are_not_counted_stale(self) -> None:
        rows = [_fiyat("18/12", "A"), _fiyat("18/12", "B"), _fiyat("", "C"), _fiyat("01/12", "Ak Portföy Yönetimi GYF")]
        check = inspect_market_date(rows, date(2026, 12, 18))
        self.assertEqual(check.zaman_missing_count, 1)
        self.assertEqual(check.stale_count, 0)


class MarketDateNewerRowTests(unittest.TestCase):
    def test_intraday_rows_newer_than_an_older_modal_date_are_refused_even_with_override(self) -> None:
        # Monday: mostly Friday dates, a minority already trading Monday.
        rows = [_fiyat("18/12", f"F{i}") for i in range(10)] + [_fiyat("10:05", "M")]
        with patch("stock_expert.daily_csv._local_today", return_value=date(2026, 12, 21)):
            check = inspect_market_date(rows, date(2026, 12, 18))
        self.assertEqual(check.market_date, date(2026, 12, 18))
        self.assertEqual(check.newer_row_count, 1)
        with self.assertRaisesRegex(DailyCsvError, "future data"):
            validate_market_date(check, allow_mismatch=True)

    def test_intraday_rows_on_the_market_date_are_not_newer(self) -> None:
        rows = [_fiyat("10:05", "A"), _fiyat("10:06", "B"), _fiyat("17/12", "C")]
        with patch("stock_expert.daily_csv._local_today", return_value=date(2026, 12, 18)):
            check = inspect_market_date(rows, date(2026, 12, 18))
        self.assertEqual(check.newer_row_count, 0)
        self.assertIsNone(market_date_consensus_problem(check))


class MarketDateConsensusTests(unittest.TestCase):
    def _check(self, modal: int, other: int) -> MarketDateCheck:
        rows = [_fiyat("18/12", f"M{i}") for i in range(modal)] + [_fiyat("01/12", f"O{i}") for i in range(other)]
        return inspect_market_date(rows, date(2026, 12, 18))

    def test_live_size_bundle_without_date_consensus_is_refused_even_with_override(self) -> None:
        check = self._check(300, 300)
        self.assertIn("300/600", market_date_consensus_problem(check) or "")
        with self.assertRaisesRegex(DailyCsvError, "partial or broken refresh"):
            validate_market_date(check, allow_mismatch=True)

    def test_consensus_floor_allows_normal_stale_share_and_small_bundles(self) -> None:
        self.assertIsNone(market_date_consensus_problem(self._check(480, 120)))
        self.assertIsNone(market_date_consensus_problem(self._check(2, 3)))


class DailyCsvImportTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"daily_csv_{uuid.uuid4().hex}"
        self.settings = Settings(
            base_dir=base_dir,
            data_dir=base_dir / "data",
            db_path=base_dir / "data" / "test.db",
        )
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.settings)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def _write_csv(self, name: str, headers: list[str], row: list[str]) -> None:
        path = self.settings.data_dir / name
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            writer.writerow(row)

    def _write_csv_rows(self, name: str, headers: list[str], rows: list[list[str]]) -> None:
        path = self.settings.data_dir / name
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            writer.writerows(rows)

    def _write_ticker_map(self) -> None:
        self._write_csv(
            "ticker_map.csv",
            ["company_key", "ticker", "company_name", "matched_name", "match_type"],
            ["ADEL", "ADEL", "Adel", "Adel", "test"],
        )

    def _with_optional_symbol(
        self,
        filename: str,
        headers: list[str],
        row: list[str],
        symbol_header: str | None,
        symbol_value: str | None,
        table_symbols: dict[str, str] | None,
    ) -> tuple[list[str], list[str]]:
        if not symbol_header:
            return headers, row
        value = "" if table_symbols is None and symbol_value is None else (table_symbols or {}).get(filename, symbol_value or "")
        return [headers[0], symbol_header, *headers[1:]], [row[0], value, *row[1:]]

    def _write_minimal_csv_set(
        self,
        revenue: str,
        pe_ratio: str,
        *,
        write_ticker_map: bool = True,
        symbol_header: str | None = None,
        symbol_value: str | None = None,
        table_symbols: dict[str, str] | None = None,
    ) -> None:
        if write_ticker_map:
            self._write_ticker_map()
        files = (
            (
                "fiyat.csv",
                ["İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac.", "Zaman"],
                ["Adel", "46,10", "47,78", "44,60", "2,60", "5,98%", "11,48M", "21/04"],
            ),
            (
                "performans.csv",
                ["İsim", "Günlük", "Haftalık", " 1 Aylık", "YTD", "1 Yıllık", "3 Yıllık"],
                ["Adel", "5,98", "7,21", "36,39", "39,70", "20,37", "347,60"],
            ),
            (
                "teknik.csv",
                ["İsim", "Saatlik", "Günlük", "Haftalık", "Aylık"],
                ["Adel", "Güçlü Al", "Al", "Nötr", "Güçlü Al"],
            ),
            (
                "temel.csv",
                ["İsim", "Ortalama Hacim (3Ay)", "Piyasa değeri", "Gelir", "Fiyat / Kazanç Oranı", "Beta"],
                ["Adel", "4,82M", "12,02Mlr", revenue, pe_ratio, "-0,59"],
            ),
        )
        for filename, headers, row in files:
            out_headers, out_row = self._with_optional_symbol(
                filename, headers, row, symbol_header, symbol_value, table_symbols
            )
            self._write_csv(filename, out_headers, out_row)

    def _snapshot_row(self, snapshot_id: int) -> sqlite3.Row:
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM snapshot_runs WHERE id = ?", (snapshot_id,)).fetchone()
        self.assertIsNotNone(row)
        return row

    def _mapping_failure_names(self, snapshot_id: int) -> list[str]:
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            rows = conn.execute(
                """
                SELECT company_name
                FROM snapshot_mapping_failures
                WHERE snapshot_id = ?
                ORDER BY failure_order
                """,
                (snapshot_id,),
            ).fetchall()
        return [row[0] for row in rows]

    def _write_dated_bundle(self, zaman_by_name: dict[str, str]) -> None:
        """One mapped row per name (source symbol = name) with the given Zaman values."""
        names = list(zaman_by_name)
        self._write_csv_rows(
            "fiyat.csv",
            ["Kod", "İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac.", "Zaman"],
            [[n, n, "10,00", "11,00", "9,00", "1,00", "1,00%", "1,00M", zaman_by_name[n]] for n in names],
        )
        self._write_csv_rows(
            "performans.csv",
            ["Kod", "İsim", "Günlük", "Haftalık", " 1 Aylık", "YTD", "1 Yıllık", "3 Yıllık"],
            [[n, n, "1,00", "1,00", "1,00", "1,00", "1,00", "1,00"] for n in names],
        )
        self._write_csv_rows(
            "teknik.csv",
            ["Kod", "İsim", "Saatlik", "Günlük", "Haftalık", "Aylık"],
            [[n, n, "Al", "Al", "Al", "Al"] for n in names],
        )
        self._write_csv_rows(
            "temel.csv",
            ["Kod", "İsim", "Ortalama Hacim (3Ay)", "Piyasa değeri", "Gelir", "Fiyat / Kazanç Oranı", "Beta"],
            [[n, n, "1,00M", "1,00Mlr", "1,00B", "10,00", "1,00"] for n in names],
        )

    def _snapshot_count(self) -> int:
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM snapshot_runs").fetchone()[0])

    def test_market_date_mismatch_is_rejected_before_any_write(self) -> None:
        self._write_dated_bundle({"AAA": "13/11", "BBB": "13/11", "CCC": "12/11"})

        with self.assertRaisesRegex(DailyCsvError, "market date at 2026-11-13.*signal date is 2026-11-07"):
            import_daily_csv_command(self.settings, "2026-11-07")

        self.assertEqual(self._snapshot_count(), 0)

    def test_market_date_override_stores_the_bundle_and_records_it(self) -> None:
        self._write_dated_bundle({"AAA": "13/11", "BBB": "13/11", "CCC": "12/11"})

        payload = json.loads(
            import_daily_csv_command(self.settings, "2026-11-07", allow_market_date_mismatch=True)
        )
        row = self._snapshot_row(payload["snapshot_id"])

        self.assertEqual(payload["market_date"], "2026-11-13")
        self.assertEqual(payload["market_date_status"], "mismatch")
        self.assertTrue(payload["market_date_override"])
        self.assertEqual(row["market_date"], "2026-11-13")
        self.assertEqual(row["market_date_override"], 1)
        self.assertEqual(row["skipped_stale_count"], 1)

    def test_stale_rows_are_dropped_and_counted(self) -> None:
        self._write_dated_bundle({"AAA": "13/11", "BBB": "13/11", "CCC": "12/08"})

        payload = json.loads(import_daily_csv_command(self.settings, "2026-11-13"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 11, 13))
        row = self._snapshot_row(payload["snapshot_id"])

        self.assertEqual(sorted(s.ticker for s in snapshots), ["AAA", "BBB"])
        self.assertEqual(payload["rows_read"], 2)
        self.assertEqual(payload["skipped_stale_count"], 1)
        self.assertEqual(payload["market_date_status"], "match")
        self.assertFalse(payload["market_date_override"])
        self.assertEqual(payload["ticker_coverage"], 1.0)
        self.assertEqual((row["market_date"], row["skipped_stale_count"], row["market_date_override"]), ("2026-11-13", 1, 0))
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            priced = {r[0] for r in conn.execute("SELECT ticker FROM stocks WHERE snapshot_id = ?", (payload["snapshot_id"],))}
        self.assertEqual(priced, {"AAA", "BBB"})

    def test_year_boundary_row_is_stale_on_january_import(self) -> None:
        self._write_dated_bundle({"AAA": "04/01", "BBB": "04/01", "CCC": "31/12"})

        payload = json.loads(import_daily_csv_command(self.settings, "2027-01-04"))

        self.assertEqual(payload["market_date"], "2027-01-04")
        self.assertEqual(payload["skipped_stale_count"], 1)
        self.assertEqual(payload["rows_read"], 2)

    def test_missing_zaman_column_on_small_bundle_imports_without_check(self) -> None:
        self._write_minimal_csv_set("2,10B", "12,77")
        self._write_csv_rows(
            "fiyat.csv",
            ["İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac."],
            [["Adel", "46,10", "47,78", "44,60", "2,60", "5,98%", "11,48M"]],
        )

        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        row = self._snapshot_row(payload["snapshot_id"])

        self.assertEqual(payload["rows_read"], 1)
        self.assertEqual(payload["market_date_status"], "unavailable")
        self.assertIsNone(row["market_date"])
        flagged = json.loads(import_daily_csv_command(self.settings, "2026-04-21", allow_market_date_mismatch=True))
        self.assertFalse(flagged["market_date_override"])
        self.assertEqual(row["skipped_stale_count"], 0)

    def test_live_size_bundle_without_zaman_needs_the_override(self) -> None:
        names = [f"C{i:03d}" for i in range(MIN_LIVE_SOURCE_ROWS)]
        self._write_dated_bundle({name: "" for name in names})

        with self.assertRaisesRegex(DailyCsvError, "no readable Zaman values"):
            import_daily_csv_command(self.settings, "2026-11-13")
        self.assertEqual(self._snapshot_count(), 0)

        payload = json.loads(import_daily_csv_command(self.settings, "2026-11-13", allow_market_date_mismatch=True))
        self.assertEqual(payload["zaman_missing_count"], MIN_LIVE_SOURCE_ROWS)
        self.assertTrue(payload["market_date_override"])

    def test_folder_import_checks_zaman_against_previous_session(self) -> None:
        folder = self.settings.base_dir / "data" / "20261116"
        folder.mkdir(parents=True)
        original = self.settings.data_dir
        self._write_dated_bundle({"AAA": "13/11", "BBB": "13/11"})
        for name in ("fiyat.csv", "performans.csv", "teknik.csv", "temel.csv"):
            (original / name).rename(folder / name)

        payload = json.loads(import_daily_csv_folder_command(self.settings, "data/20261116"))

        self.assertEqual(payload["snapshot_date"], "2026-11-13")
        self.assertEqual(payload["market_date_status"], "match")

    def test_imports_revenue_and_pe_ratio(self) -> None:
        self._write_minimal_csv_set("2,10B", "12,77")
        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(payload["rows_read"], 1)
        self.assertEqual(payload["price_basis"], "previous_close_to_last_from_daily_change_pct")
        self.assertEqual(payload["source_symbol_count"], 0)
        self.assertEqual(payload["ticker_map_fallback_count"], 1)
        self.assertEqual(payload["fallback_count"], 0)
        self.assertEqual(payload["source_map_disagreement_count"], 0)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].ticker, "ADEL")
        self.assertEqual(snapshots[0].revenue, 2_100_000_000.0)
        self.assertEqual(snapshots[0].pe_ratio, 12.77)

    def test_imports_english_decimal_format_without_scaling_values(self) -> None:
        self._write_ticker_map()
        self._write_csv(
            "fiyat.csv",
            ["İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac.", "Zaman"],
            ["Adel", "32.60", "33.70", "31.78", "+0.02", "+0.06%", "5.76M", "18/08"],
        )
        self._write_csv(
            "performans.csv",
            ["İsim", "Günlük", "Haftalık", " 1 Aylık", "YTD", "1 Yıllık", "3 Yıllık"],
            ["Adel", "+0.06", "1.25", "2.50", "3.75", "4.25", "5.50"],
        )
        self._write_csv(
            "teknik.csv",
            ["İsim", "Saatlik", "Günlük", "Haftalık", "Aylık"],
            ["Adel", "Strong Buy", "Buy", "Neutral", "Buy"],
        )
        self._write_csv(
            "temel.csv",
            ["İsim", "Ortalama Hacim (3Ay)", "Piyasa değeri", "Gelir", "Fiyat / Kazanç Oranı", "Beta"],
            ["Adel", "4.82M", "12.02B", "2.10B", "12.77", "-0.59"],
        )

        payload = json.loads(import_daily_csv_command(self.settings, "2026-08-18"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 8, 18))

        self.assertEqual(payload["decimal_separator"], ".")
        self.assertEqual(payload["rows_read"], 1)
        self.assertEqual(snapshots[0].last_price, 32.6)
        self.assertEqual(snapshots[0].daily_change_pct, 0.06)
        self.assertEqual(snapshots[0].volume, 5_760_000)
        self.assertEqual(snapshots[0].market_cap, 12_020_000_000)

    def test_number_parser_handles_locale_grouping(self) -> None:
        self.assertEqual(_parse_number("1.679,00", decimal_separator=","), 1679.0)
        self.assertEqual(_parse_number("1,679.00", decimal_separator="."), 1679.0)
        self.assertEqual(_parse_number("180.20", decimal_separator="."), 180.2)

    def test_ticker_map_loads_safe_name_and_symbol_aliases(self) -> None:
        self._write_csv_rows(
            "ticker_map.csv",
            ["company_key", "ticker", "company_name", "matched_name", "match_type"],
            [
                ["AYDEMENERJI", "AYDEM", "Aydem Enerji", "Aydem Yenilenebilir Enerji A.S.", "token_subset"],
                ["CEMZEYTIN", "CEMZY", "Cem Zeytin", "Cem Zeytin Anonim Sirketi", "prefix"],
                ["DEVAHOLDINGAS", "DEVA", "Deva Holding A.Ş.", "Deva Holding A.S.", "exact_key"],
                ["ORGEENERJIELEKTRIK", "ORGE", "Orge Enerji Elektrik", "Orge Enerji Elektrik", "prefix"],
            ],
        )

        ticker_map = _load_ticker_map(self.settings.data_dir / "ticker_map.csv")

        self.assertEqual(_resolve_ticker(ticker_map, "Aydem Yenilenebilir Enerji AS"), "AYDEM")
        self.assertEqual(_resolve_ticker(ticker_map, "Cem Zeytin AS"), "CEMZY")
        self.assertEqual(_resolve_ticker(ticker_map, "Deva Holding"), "DEVA")
        self.assertEqual(_resolve_ticker(ticker_map, "Orge"), "ORGE")

    def test_repo_ticker_map_resolves_renamed_beyaz(self) -> None:
        ticker_map = _load_ticker_map(Path(__file__).resolve().parent.parent / "data" / "ticker_map.csv")

        for name in ("Beyaz Mobilite", "Beyaz Mobilite A.Ş.", "Beyaz Filo Oto Kiralama A.Ş."):
            with self.subTest(name=name):
                self.assertEqual(_resolve_ticker(ticker_map, name), "BEYAZ")
        self.assertEqual(_resolve_ticker(ticker_map, "Vestel Beyaz"), "VESBE")

    def test_repo_ticker_map_separates_is_bankasi_share_classes(self) -> None:
        ticker_map = _load_ticker_map(Path(__file__).resolve().parent.parent / "data" / "ticker_map.csv")

        for name, ticker in (
            ("Türkiye İş Bankası", "ISCTR"),
            ("Türkiye İş Bankası A", "ISATR"),
            ("Türkiye İş Bankası B", "ISBTR"),
        ):
            with self.subTest(name=name):
                self.assertEqual(_resolve_ticker(ticker_map, name), ticker)

    def test_repo_ticker_map_never_puts_two_companies_on_one_ticker(self) -> None:
        path = Path(__file__).resolve().parent.parent / "data" / "ticker_map.csv"
        ticker_map = _load_ticker_map(path)
        for name, ticker in (
            ("Kardemir Demir Çelik", "KRDMD"),
            ("İskenderun Demir Çelik", "ISDMR"),
            ("Çimbeton A.Ş.", "CMBTN"),
            ("Nuh Çimento", "NUHCM"),
            ("Atp Ticari Bilgisayar Ağı ve Elektrik", "ATATP"),
            ("Hitit Bilgisayar Hizmetleri", "HTTBT"),
            ("Vakıf Leasing", "VAKFN"),
            ("Vakif Faktoring", "VAKFA"),
            ("Vakıfbank", "VAKBN"),
            ("Banvitas", "BANVT"),
            ("Akbank T.A.Ş", "AKBNK"),
            ("Oyak Yatırım", "OYYAT"),
            ("Matriks Bilgi", "MTRKS"),
            ("Escar Turizm Taşımacılık", "ESCAR"),
            ("Icu Girisim Sermayesi Yatirim Ortakligi AS", "ICUGS"),
            ("Rönesans GYO", "RGYAS"),
            ("Hedef Holding A.Ş.", "HEDEF"),
            ("Hedef Portfoy Yonetimi AS", None),
            ("Tera Portfoy Yonetimi AS", None),
            ("Albaraka Portföy GYO", None),
        ):
            with self.subTest(name=name):
                self.assertEqual(_resolve_ticker(ticker_map, name), ticker)

        names: dict[str, set[str]] = {}
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                names.setdefault(row["ticker"], set()).add(_normalize_key(row["company_name"]))
        shared = {ticker for ticker, companies in names.items() if len(companies) > 1}
        # A renamed company keeps both names; anything else is a wrong match (#112).
        self.assertEqual(shared, {"BEYAZ"})

    def test_large_live_import_rejects_low_ticker_coverage(self) -> None:
        with self.assertRaisesRegex(DailyCsvError, "ticker coverage is too low"):
            _validate_live_ticker_coverage(source_rows=653, eligible_rows=634, distinct_tickers=402)

        self.assertAlmostEqual(
            _validate_live_ticker_coverage(source_rows=653, eligible_rows=634, distinct_tickers=509),
            509 / 634,
        )

    def test_malformed_fundamentals_fall_back_to_neutral(self) -> None:
        self._write_minimal_csv_set("", "N/A")
        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(payload["rows_read"], 1)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].revenue, 0.0)
        self.assertEqual(snapshots[0].pe_ratio, 0.0)

    def test_enriched_fields_round_trip_through_sqlite(self) -> None:
        init_db(self.settings)
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 21), "daily_csv", "data")
        snapshot = MarketSnapshot(
            date=date(2026, 4, 21),
            ticker="ADEL",
            company_name="Adel",
            last_price=46.1,
            high_price=47.78,
            low_price=44.6,
            daily_change_pct=5.98,
            volume=11_480_000,
            weekly_perf_pct=7.21,
            monthly_perf_pct=36.39,
            ytd_perf_pct=39.7,
            yearly_perf_pct=20.37,
            technical_hourly="Güçlü Al",
            technical_daily="Al",
            technical_weekly="Nötr",
            technical_monthly="Güçlü Al",
            avg_volume_3m=4_820_000,
            market_cap=12_020_000_000,
            beta=-0.59,
            revenue=2_100_000_000,
            pe_ratio=12.77,
        )
        upsert_market_snapshots(self.settings, [snapshot], snapshot_id=snapshot_id)
        loaded = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].revenue, 2_100_000_000)
        self.assertEqual(loaded[0].pe_ratio, 12.77)
        self.assertEqual(loaded[0].technical_daily, "Al")

    def test_unmapped_rows_are_skipped(self) -> None:
        self._write_minimal_csv_set("2,10B", "12,77")
        (self.settings.data_dir / "ticker_map.csv").unlink()

        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))

        self.assertEqual(payload["rows_read"], 0)
        self.assertEqual(payload["skipped_unmapped_count"], 1)

    def test_daily_import_persists_provenance_metrics(self) -> None:
        self._write_minimal_csv_set("2,10B", "12,77")
        self._write_csv_rows(
            "fiyat.csv",
            ["İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac.", "Zaman"],
            [
                ["Adel", "46,10", "47,78", "44,60", "2,60", "5,98%", "11,48M", "21/04"],
                ["Unknown Co", "10,00", "11,00", "9,00", "1,00", "1,00%", "1,00M", "21/04"],
            ],
        )
        for name, extra in (
            (
                "performans.csv",
                ["Unknown Co", "1,00", "1,00", "1,00", "1,00", "1,00", "1,00"],
            ),
            (
                "teknik.csv",
                ["Unknown Co", "Al", "Al", "Al", "Al"],
            ),
            (
                "temel.csv",
                ["Unknown Co", "1,00M", "1,00Mlr", "1,00B", "10,00", "1,00"],
            ),
        ):
            path = self.settings.data_dir / name
            with path.open("a", encoding="utf-8-sig", newline="") as handle:
                csv.writer(handle).writerow(extra)

        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        row = self._snapshot_row(payload["snapshot_id"])

        self.assertEqual(row["provenance_captured"], 1)
        self.assertEqual(row["skipped_unmapped_count"], payload["skipped_unmapped_count"])
        self.assertEqual(row["rows_read"], payload["rows_read"])
        self.assertEqual(row["mapped_count"], payload["mapped_count"])
        self.assertEqual(row["distinct_tickers"], payload["distinct_generated_tickers"])
        self.assertAlmostEqual(row["ticker_coverage"], payload["ticker_coverage"])
        self.assertEqual(self._mapping_failure_names(payload["snapshot_id"]), ["Unknown Co"])

    def test_legacy_snapshot_rows_are_not_captured(self) -> None:
        snapshot_id = create_snapshot_run(self.settings, date(2026, 4, 21), "test", "data")
        row = self._snapshot_row(snapshot_id)
        self.assertEqual(row["provenance_captured"], 0)
        self.assertIsNone(row["ticker_coverage"])

    def test_malformed_required_price_row_is_skipped(self) -> None:
        self._write_minimal_csv_set("2,10B", "12,77")
        path = self.settings.data_dir / "fiyat.csv"
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        rows[1][1] = "bad-price"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerows(rows)

        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))

        self.assertEqual(payload["rows_read"], 0)
        self.assertEqual(payload["skipped_malformed_count"], 1)

    def test_non_finite_required_price_row_is_skipped(self) -> None:
        self._write_minimal_csv_set("2,10B", "12,77")
        path = self.settings.data_dir / "fiyat.csv"
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        rows[1][1] = "NaN"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerows(rows)

        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))

        self.assertEqual(payload["rows_read"], 0)
        self.assertEqual(payload["skipped_malformed_count"], 1)

    def test_failed_snapshot_write_rolls_back_new_run(self) -> None:
        self._write_minimal_csv_set("2,10B", "12,77")
        previous_id = create_snapshot_run(self.settings, date(2026, 4, 21), "daily_csv", "previous")

        with patch("stock_expert.database._upsert_prices_conn", side_effect=RuntimeError("write failed")):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                import_daily_csv_command(self.settings, "2026-04-21")

        self.assertEqual(get_latest_snapshot_id(self.settings, date(2026, 4, 21)), previous_id)
        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            run_count = conn.execute("SELECT COUNT(*) FROM snapshot_runs").fetchone()[0]
            failure_count = conn.execute("SELECT COUNT(*) FROM snapshot_mapping_failures").fetchone()[0]
        self.assertEqual(run_count, 1)
        self.assertEqual(failure_count, 0)

    def test_folder_import_uses_holiday_aware_previous_session(self) -> None:
        with patch(
            "stock_expert.daily_csv.import_daily_csv_command",
            return_value=json.dumps({"snapshot_id": 1}),
        ) as import_command:
            payload = json.loads(import_daily_csv_folder_command(self.settings, "data/20260601"))

        import_command.assert_called_once_with(
            settings=self.settings,
            snapshot_date="2026-05-26",
            data_dir="data/20260601",
            allow_market_date_mismatch=False,
        )
        self.assertEqual(payload["target_trade_date"], "2026-06-01")

    def test_folder_import_skips_fixed_national_holidays(self) -> None:
        cases = [
            # 2026-04-23 National Sovereignty and Children's Day is closed.
            ("data/20260424", "2026-04-22", "2026-04-24"),
            # 2026-10-29 Republic Day is closed; 2026-10-28 is a half day.
            ("data/20261030", "2026-10-28", "2026-10-30"),
        ]
        for folder, snapshot_date, target_trade_date in cases:
            with self.subTest(folder=folder):
                with patch(
                    "stock_expert.daily_csv.import_daily_csv_command",
                    return_value=json.dumps({"snapshot_id": 1}),
                ) as import_command:
                    payload = json.loads(import_daily_csv_folder_command(self.settings, folder))

                import_command.assert_called_once_with(
                    settings=self.settings,
                    snapshot_date=snapshot_date,
                    data_dir=folder,
                    allow_market_date_mismatch=False,
                )
                self.assertEqual(payload["target_trade_date"], target_trade_date)

    def test_localized_source_symbol_headers_round_trip_without_ticker_map(self) -> None:
        for header in ("Kod", "Sembol", "Symbol"):
            with self.subTest(header=header):
                self._write_minimal_csv_set(
                    "2,10B",
                    "12,77",
                    write_ticker_map=False,
                    symbol_header=header,
                    symbol_value="adel.is",
                )
                payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
                snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

                self.assertEqual(payload["rows_read"], 1)
                self.assertEqual(payload["source_symbol_count"], 1)
                self.assertEqual(payload["ticker_map_fallback_count"], 0)
                self.assertEqual(payload["fallback_count"], 0)
                self.assertEqual(payload["source_map_disagreement_count"], 0)
                self.assertEqual(payload["skipped_unmapped_count"], 0)
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(snapshots[0].ticker, "ADEL")
                self.assertEqual(snapshots[0].company_name, "Adel")

    def test_missing_or_invalid_source_symbol_falls_back_to_ticker_map(self) -> None:
        cases = {
            "missing": {"symbol_header": "Kod", "symbol_value": ""},
            "invalid": {"symbol_header": "Kod", "symbol_value": "12"},
        }
        for label, kwargs in cases.items():
            with self.subTest(case=label):
                self._write_minimal_csv_set("2,10B", "12,77", **kwargs)
                payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
                snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

                self.assertEqual(payload["rows_read"], 1)
                self.assertEqual(payload["source_symbol_count"], 0)
                self.assertEqual(payload["ticker_map_fallback_count"], 1)
                self.assertEqual(payload["fallback_count"], 0)
                self.assertEqual(snapshots[0].ticker, "ADEL")
                if label == "invalid":
                    self.assertEqual(payload["invalid_symbol_count"], 1)
                else:
                    self.assertEqual(payload["invalid_symbol_count"], 0)

    def test_invalid_source_symbol_without_map_is_unmapped_not_prefix_ticker(self) -> None:
        self._write_minimal_csv_set(
            "2,10B",
            "12,77",
            write_ticker_map=False,
            symbol_header="Kod",
            symbol_value="99",
        )
        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(payload["rows_read"], 0)
        self.assertEqual(payload["source_symbol_count"], 0)
        self.assertEqual(payload["ticker_map_fallback_count"], 0)
        self.assertEqual(payload["fallback_count"], 1)
        self.assertEqual(payload["skipped_unmapped_count"], 1)
        self.assertEqual(payload["invalid_symbol_count"], 1)
        self.assertEqual(snapshots, [])
        self.assertEqual(self._mapping_failure_names(payload["snapshot_id"]), ["Adel"])

    def test_cross_table_source_symbol_conflict_is_skipped_and_counted(self) -> None:
        self._write_minimal_csv_set(
            "2,10B",
            "12,77",
            write_ticker_map=False,
            symbol_header="Kod",
            table_symbols={
                "fiyat.csv": "ADEL",
                "performans.csv": "THYAO",
                "teknik.csv": "ADEL",
                "temel.csv": "ADEL",
            },
        )
        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(payload["rows_read"], 0)
        self.assertEqual(payload["skipped_symbol_conflict_count"], 1)
        self.assertEqual(payload["source_symbol_count"], 0)
        self.assertEqual(payload["skipped_unmapped_count"], 1)
        self.assertEqual(snapshots, [])
        self.assertEqual(self._mapping_failure_names(payload["snapshot_id"]), ["Adel"])

    def test_duplicate_resolved_ticker_collision_is_skipped_and_counted(self) -> None:
        self._write_csv_rows(
            "fiyat.csv",
            ["Kod", "İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac.", "Zaman"],
            [
                ["ADEL", "Adel", "46,10", "47,78", "44,60", "2,60", "5,98%", "11,48M", "21/04"],
                ["ADEL", "Other Co", "10,00", "11,00", "9,00", "1,00", "1,00%", "1,00M", "21/04"],
            ],
        )
        self._write_csv_rows(
            "performans.csv",
            ["Kod", "İsim", "Günlük", "Haftalık", " 1 Aylık", "YTD", "1 Yıllık", "3 Yıllık"],
            [
                ["ADEL", "Adel", "5,98", "7,21", "36,39", "39,70", "20,37", "347,60"],
                ["ADEL", "Other Co", "1,00", "1,00", "1,00", "1,00", "1,00", "1,00"],
            ],
        )
        self._write_csv_rows(
            "teknik.csv",
            ["Kod", "İsim", "Saatlik", "Günlük", "Haftalık", "Aylık"],
            [
                ["ADEL", "Adel", "Güçlü Al", "Al", "Nötr", "Güçlü Al"],
                ["ADEL", "Other Co", "Al", "Al", "Al", "Al"],
            ],
        )
        self._write_csv_rows(
            "temel.csv",
            ["Kod", "İsim", "Ortalama Hacim (3Ay)", "Piyasa değeri", "Gelir", "Fiyat / Kazanç Oranı", "Beta"],
            [
                ["ADEL", "Adel", "4,82M", "12,02Mlr", "2,10B", "12,77", "-0,59"],
                ["ADEL", "Other Co", "1,00M", "1,00Mlr", "1,00B", "10,00", "1,00"],
            ],
        )

        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(payload["rows_read"], 1)
        self.assertEqual(payload["source_symbol_count"], 1)
        self.assertEqual(payload["skipped_symbol_conflict_count"], 1)
        self.assertEqual(payload["skipped_unmapped_count"], 1)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].ticker, "ADEL")
        self.assertEqual(snapshots[0].company_name, "Adel")
        self.assertEqual(self._mapping_failure_names(payload["snapshot_id"]), ["Other Co"])

    def _write_duplicate_name_bundle(
        self,
        *,
        performans_order: tuple[int, ...] = (0, 1, 2),
        teknik_order: tuple[int, ...] = (0, 1, 2),
        zaman: tuple[str, str, str] = ("21/04", "21/04", "21/04"),
        symbols: tuple[str, str, str] | None = None,
        average_volumes: tuple[str, str, str] = ("3,76M", "1,00M", "84,24M"),
    ) -> None:
        """Rows 0 and 2 share the name Adel; row 2 is the traded equity, row 0 a thin listing."""
        self._write_ticker_map()
        names = ("Adel", "Other Co", "Adel")
        prices = ("7,03", "10,00", "14,54")
        changes = ("0,00", "1,00", "-0,55")
        weekly = ("-0,14", "1,00", "-4,15")
        technical = ("Güçlü Al", "Al", "Güçlü Sat")

        def write(filename: str, headers: list[str], rows: list[list[str]], order: tuple[int, ...]) -> None:
            if symbols:
                headers = ["Kod", *headers]
                rows = [[symbol, *row] for symbol, row in zip(symbols, rows)]
            self._write_csv_rows(filename, headers, [rows[index] for index in order])

        write(
            "fiyat.csv",
            ["İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac.", "Zaman"],
            [
                [names[i], prices[i], prices[i], prices[i], "0,00", f"{changes[i]}%", "1,00M", zaman[i]]
                for i in range(3)
            ],
            (0, 1, 2),
        )
        write(
            "performans.csv",
            ["İsim", "Günlük", "Haftalık", " 1 Aylık", "YTD", "1 Yıllık", "3 Yıllık"],
            [[names[i], f"{changes[i]}%", weekly[i], "1,00", "1,00", "1,00", "1,00"] for i in range(3)],
            performans_order,
        )
        write(
            "teknik.csv",
            ["İsim", "Saatlik", "Günlük", "Haftalık", "Aylık"],
            [[names[i], "Al", technical[i], "Al", "Al"] for i in range(3)],
            teknik_order,
        )
        write(
            "temel.csv",
            ["İsim", "Ortalama Hacim (3Ay)", "Piyasa değeri", "Gelir", "Fiyat / Kazanç Oranı", "Beta"],
            [[names[i], average_volumes[i], "1,00Mlr", "1,00B", "10,00", "1,00"] for i in range(3)],
            (0, 1, 2),
        )

    def _import_duplicates(self) -> tuple[dict[str, object], dict[str, MarketSnapshot]]:
        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        rows = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))
        return payload, {row.ticker: row for row in rows}

    def test_duplicate_name_keeps_the_traded_equity_with_its_own_evidence(self) -> None:
        self._write_duplicate_name_bundle()

        payload, rows = self._import_duplicates()

        self.assertEqual(set(rows), {"ADEL"})
        equity = rows["ADEL"]
        self.assertEqual(equity.last_price, 14.54)
        self.assertEqual(equity.weekly_perf_pct, -4.15)
        self.assertEqual(equity.technical_daily, "Güçlü Sat")
        self.assertEqual(equity.avg_volume_3m, 84_240_000)
        self.assertEqual(payload["skipped_duplicate_name_count"], 1)
        self.assertEqual(payload["skipped_unmapped_count"], 2)
        self.assertEqual(self._mapping_failure_names(payload["snapshot_id"]), ["Adel", "Other Co"])

    def test_duplicate_name_never_promotes_the_other_listing_when_the_equity_is_stale(self) -> None:
        self._write_duplicate_name_bundle(zaman=("21/04", "21/04", "17/04"))

        payload, rows = self._import_duplicates()

        self.assertEqual(rows, {})
        self.assertEqual(payload["skipped_stale_count"], 1)
        self.assertEqual(payload["skipped_duplicate_name_count"], 1)

    def test_duplicate_name_is_skipped_when_the_rows_cannot_be_matched(self) -> None:
        cases = {
            "daily change contradicts row order": {"performans_order": (2, 1, 0)},
            "table is sorted differently": {"teknik_order": (1, 0, 2)},
            "no clear main listing": {"average_volumes": ("", "1,00M", "")},
        }
        for label, options in cases.items():
            with self.subTest(label):
                self._write_duplicate_name_bundle(**options)
                payload, rows = self._import_duplicates()
                self.assertEqual(rows, {})
                self.assertEqual(payload["skipped_duplicate_name_count"], 2)

    def test_duplicate_names_with_source_symbols_join_by_symbol(self) -> None:
        self._write_duplicate_name_bundle(
            symbols=("ADELX", "OTHER", "ADEL"), performans_order=(2, 1, 0), teknik_order=(1, 2, 0)
        )

        payload, rows = self._import_duplicates()

        self.assertEqual(set(rows), {"ADELX", "OTHER", "ADEL"})
        self.assertEqual((rows["ADEL"].weekly_perf_pct, rows["ADEL"].technical_daily), (-4.15, "Güçlü Sat"))
        self.assertEqual((rows["ADELX"].weekly_perf_pct, rows["ADELX"].technical_daily), (-0.14, "Güçlü Al"))
        self.assertEqual(payload["skipped_duplicate_name_count"], 0)

    def test_malformed_first_row_does_not_reserve_ticker_for_later_valid_row(self) -> None:
        self._write_csv_rows(
            "fiyat.csv",
            ["Kod", "İsim", "Son", " Yüksek", " Düşük", "Fark", "Fark %", "Hac.", "Zaman"],
            [
                ["ADEL", "Adel", "bad-price", "47,78", "44,60", "2,60", "5,98%", "11,48M", "21/04"],
                ["ADEL", "Other Co", "10,00", "11,00", "9,00", "1,00", "1,00%", "1,00M", "21/04"],
            ],
        )
        self._write_csv_rows(
            "performans.csv",
            ["Kod", "İsim", "Günlük", "Haftalık", " 1 Aylık", "YTD", "1 Yıllık", "3 Yıllık"],
            [
                ["ADEL", "Adel", "5,98", "7,21", "36,39", "39,70", "20,37", "347,60"],
                ["ADEL", "Other Co", "1,00", "1,00", "1,00", "1,00", "1,00", "1,00"],
            ],
        )
        self._write_csv_rows(
            "teknik.csv",
            ["Kod", "İsim", "Saatlik", "Günlük", "Haftalık", "Aylık"],
            [
                ["ADEL", "Adel", "Güçlü Al", "Al", "Nötr", "Güçlü Al"],
                ["ADEL", "Other Co", "Al", "Al", "Al", "Al"],
            ],
        )
        self._write_csv_rows(
            "temel.csv",
            ["Kod", "İsim", "Ortalama Hacim (3Ay)", "Piyasa değeri", "Gelir", "Fiyat / Kazanç Oranı", "Beta"],
            [
                ["ADEL", "Adel", "4,82M", "12,02Mlr", "2,10B", "12,77", "-0,59"],
                ["ADEL", "Other Co", "1,00M", "1,00Mlr", "1,00B", "10,00", "1,00"],
            ],
        )

        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(payload["rows_read"], 1)
        self.assertEqual(payload["skipped_malformed_count"], 1)
        self.assertEqual(payload["skipped_symbol_conflict_count"], 0)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].ticker, "ADEL")
        self.assertEqual(snapshots[0].company_name, "Other Co")

    def test_source_symbol_is_preferred_over_ticker_map(self) -> None:
        self._write_minimal_csv_set(
            "2,10B",
            "12,77",
            symbol_header="Kod",
            symbol_value="THYAO",
        )
        payload = json.loads(import_daily_csv_command(self.settings, "2026-04-21"))
        snapshots = get_market_snapshots_for_date(self.settings, date(2026, 4, 21))

        self.assertEqual(payload["source_symbol_count"], 1)
        self.assertEqual(payload["ticker_map_fallback_count"], 0)
        self.assertEqual(payload["source_map_disagreement_count"], 1)
        self.assertEqual(snapshots[0].ticker, "THYAO")

    def test_market_snapshot_table_migrates_new_columns(self) -> None:
        import sqlite3

        self.settings.db_path.unlink()  # start from the legacy table, not the setUp schema

        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE market_snapshots (
                    snapshot_id INTEGER NOT NULL DEFAULT 0,
                    date TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    last_price REAL NOT NULL,
                    high_price REAL NOT NULL,
                    low_price REAL NOT NULL,
                    daily_change_pct REAL NOT NULL,
                    volume REAL NOT NULL,
                    weekly_perf_pct REAL NOT NULL,
                    monthly_perf_pct REAL NOT NULL,
                    ytd_perf_pct REAL NOT NULL,
                    yearly_perf_pct REAL NOT NULL,
                    technical_hourly TEXT NOT NULL,
                    technical_daily TEXT NOT NULL,
                    technical_weekly TEXT NOT NULL,
                    technical_monthly TEXT NOT NULL,
                    avg_volume_3m REAL NOT NULL,
                    market_cap REAL NOT NULL,
                    beta REAL NOT NULL,
                    PRIMARY KEY (snapshot_id, ticker)
                )
                """
            )

        init_db(self.settings)

        with closing(sqlite3.connect(self.settings.db_path)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(market_snapshots)")}

        self.assertIn("revenue", columns)
        self.assertIn("pe_ratio", columns)


if __name__ == "__main__":
    unittest.main()
