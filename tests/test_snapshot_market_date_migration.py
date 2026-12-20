from __future__ import annotations

import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from stock_expert import database
from stock_expert.config import Settings
from stock_expert.database import SCHEMA_VERSION, connect, init_db

# snapshot_runs as it stood at user_version 1, before the #46 provenance columns.
_V1_SNAPSHOT_RUNS = """
CREATE TABLE snapshot_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source_label TEXT NOT NULL,
    source_dir TEXT NOT NULL,
    provenance_captured INTEGER NOT NULL DEFAULT 0,
    rows_read INTEGER,
    distinct_tickers INTEGER,
    mapped_count INTEGER,
    skipped_non_equity_count INTEGER,
    skipped_unmapped_count INTEGER,
    skipped_malformed_count INTEGER,
    ticker_coverage REAL,
    decimal_separator TEXT,
    price_basis TEXT,
    source_files_json TEXT
)
"""


class SnapshotMarketDateMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"md_migration_{uuid.uuid4().hex}"
        self.settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def _columns(self) -> set[str]:
        with connect(self.settings) as conn:
            return {row["name"] for row in conn.execute("PRAGMA table_info(snapshot_runs)")}

    def test_fresh_database_has_the_columns_at_the_current_version(self) -> None:
        init_db(self.settings)

        self.assertTrue({"market_date", "skipped_stale_count", "market_date_override"} <= self._columns())
        with connect(self.settings) as conn:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
        self.assertGreaterEqual(SCHEMA_VERSION, 2)

    def test_version_one_database_gains_columns_and_keeps_old_snapshots_not_captured(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("ALTER TABLE snapshot_runs RENAME TO snapshot_runs_new")
            conn.execute(_V1_SNAPSHOT_RUNS)
            conn.execute("DROP TABLE snapshot_runs_new")
            conn.execute(
                "INSERT INTO snapshot_runs (snapshot_date, source_label, source_dir, provenance_captured, rows_read) "
                "VALUES ('2026-11-07', 'daily_csv', 'data', 1, 600)"
            )
            conn.execute("PRAGMA user_version = 1")
        self.assertNotIn("market_date", self._columns())

        init_db(self.settings)
        init_db(self.settings)  # idempotent

        self.assertTrue({"market_date", "skipped_stale_count", "market_date_override"} <= self._columns())
        with connect(self.settings) as conn:
            row = conn.execute("SELECT * FROM snapshot_runs WHERE snapshot_date = '2026-11-07'").fetchone()
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(version, SCHEMA_VERSION)
        self.assertEqual(row["rows_read"], 600)
        self.assertIsNone(row["market_date"])
        self.assertIsNone(row["skipped_stale_count"])
        self.assertIsNone(row["market_date_override"])

    def test_a_failed_version_two_step_rolls_back_the_version_one_rebuild_too(self) -> None:
        init_db(self.settings)
        with connect(self.settings) as conn:
            conn.execute("PRAGMA user_version = 0")

        with patch.object(database, "_add_snapshot_market_date_columns", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                init_db(self.settings)

        with connect(self.settings) as conn:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 0)
        init_db(self.settings)
        with connect(self.settings) as conn:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
