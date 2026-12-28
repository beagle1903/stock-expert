from __future__ import annotations

import csv
import shutil
import unittest
import uuid
from datetime import date
from pathlib import Path

from stock_expert import services
from stock_expert.config import Settings
from stock_expert.database import create_snapshot_run, init_db, upsert_market_snapshots, upsert_prices
from stock_expert.instrument_history import drop_other_company_bars
from stock_expert.models import MarketSnapshot, PriceBar

DAYS = [date(2026, 12, day) for day in (15, 16, 17, 18, 21, 22, 23)]
TICKER_MAP = {
    "ISKENDERUN": "ISDMR",
    "KARDEMIR": "KRDMD",
    "BEYAZFILO": "BEYAZ",
    "BEYAZMOBILITE": "BEYAZ",
    "HEDEFHOLDINGAS": "HEDEF",
    "SUMERVARLIKYONETIMAS": "SMRVA",
    "ALARKOGYO": "ALGYO",
}


def _bars(ticker: str, closes: list[float]) -> list[PriceBar]:
    return [
        PriceBar(ticker=ticker, date=day, open_price=close, close_price=close, volume=1_000_000.0)
        for day, close in zip(DAYS, closes)
    ]


class DropOtherCompanyBarsTests(unittest.TestCase):
    def _kept(self, ticker: str, names: list[str]) -> list[date]:
        bars = _bars(ticker, [10.0] * len(names))
        stored = {(ticker, day): name for day, name in zip(DAYS, names)}
        return [bar.date for bar in drop_other_company_bars(bars, stored, TICKER_MAP)]

    def test_history_starts_after_the_last_bar_of_another_company(self) -> None:
        names = ["Iskenderun", "Kardemir", "Kardemir", "Iskenderun", "Iskenderun"]
        self.assertEqual(self._kept("ISDMR", names), DAYS[3:5])

    def test_fund_names_without_a_mapping_still_cut_the_history(self) -> None:
        for ticker, fund, company in (
            ("HEDEF", "Hedef Portfoy Yonetimi AS", "Hedef Holding A.Ş."),
            ("HEDEF", "Hedef+Portfoy+Yonetimi+AS", "Hedef Holding A.Ş."),
            ("SMRVA", "Tera Portfoy Yonetimi AS", "Sumer Varlik Yonetim AS"),
            ("ALGYO", "Albaraka Portföy GYO", "Alarko GYO"),
        ):
            with self.subTest(fund=fund):
                self.assertEqual(self._kept(ticker, [fund, company]), DAYS[1:2])
                self.assertEqual(self._kept(ticker, [company, fund]), DAYS[1:2])
                self.assertEqual(self._kept(ticker, [fund, fund]), DAYS[:2])

    def test_rename_unmapped_and_missing_names_keep_the_history(self) -> None:
        self.assertEqual(self._kept("BEYAZ", ["Beyaz Filo", "Beyaz Mobilite"]), DAYS[:2])
        self.assertEqual(self._kept("ISDMR", ["Unknown", "Iskenderun"]), DAYS[:2])
        self.assertEqual(self._kept("ISDMR", ["", "Iskenderun"]), DAYS[:2])


class OwnHistoryInRankingTests(unittest.TestCase):
    def setUp(self) -> None:
        base = Path(__file__).resolve().parent.parent / ".test_tmp" / f"own_history_{uuid.uuid4().hex}"
        self.settings = Settings(base_dir=base, data_dir=base / "data", db_path=base / "data" / "test.db")
        self.settings.data_dir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        init_db(self.settings)
        with (self.settings.data_dir / "ticker_map.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["company_key", "ticker", "company_name", "matched_name", "match_type"])
            writer.writerow(["ISKENDERUN", "ISDMR", "Iskenderun", "Iskenderun", "test"])
            writer.writerow(["KARDEMIR", "KRDMD", "Kardemir", "Kardemir", "test"])
        self.snapshot_id = 0
        for index, day in enumerate(DAYS):
            last = index == len(DAYS) - 1
            self.snapshot_id = create_snapshot_run(self.settings, day, "daily_csv", "data")
            rows = [("ISDMR", "Iskenderun" if last else "Kardemir", 51.4 if last else 32.0)]
            rows.append(("STEADY", "Steady", 10.0 + index * 0.1))
            upsert_prices(
                self.settings,
                [(self.snapshot_id, ticker, day, close, close, 1_000_000.0) for ticker, _, close in rows],
            )
            upsert_market_snapshots(
                self.settings,
                [self._market(day, ticker, name, close) for ticker, name, close in rows],
                self.snapshot_id,
            )

    @staticmethod
    def _market(day: date, ticker: str, name: str, close: float) -> MarketSnapshot:
        return MarketSnapshot(
            date=day, ticker=ticker, company_name=name, last_price=close, high_price=close, low_price=close,
            daily_change_pct=0.0, volume=1_000_000.0, weekly_perf_pct=0.0, monthly_perf_pct=0.0,
            ytd_perf_pct=0.0, yearly_perf_pct=0.0, technical_hourly="", technical_daily="",
            technical_weekly="", technical_monthly="", avg_volume_3m=1_000_000.0, market_cap=0.0,
            beta=0.0, revenue=0.0, pe_ratio=0.0,
        )

    def test_corrected_ticker_gets_no_momentum_from_the_other_company(self) -> None:
        live = {row.ticker: row for row in services.build_signals(self.settings, DAYS[-1])}
        self.assertEqual((live["ISDMR"].momentum, live["ISDMR"].ma_trend), (0.0, 0.0))
        self.assertGreater(live["STEADY"].momentum, 0.0)

        replay = services._replay_inputs(self.settings, DAYS[-1], self.snapshot_id)
        assert replay is not None
        self.assertEqual({row.ticker: row for row in replay.signals}, live)
        self.assertEqual(len(replay.fade_history["ISDMR"]), 1)


if __name__ == "__main__":
    unittest.main()
