from __future__ import annotations

import shutil
import sqlite3
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from stock_expert import database
from stock_expert.config import Settings
from stock_expert.database import SCHEMA_VERSION, connect, init_db

# Pre-#51 candidate_outcomes: no review_run_id column at all.
_ORIGINAL_TABLE = """
CREATE TABLE candidate_outcomes (
    signal_date TEXT NOT NULL,
    review_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    candidate_rank INTEGER NOT NULL,
    score REAL NOT NULL,
    momentum REAL NOT NULL,
    volume REAL NOT NULL,
    technical REAL NOT NULL,
    fundamental REAL NOT NULL,
    quality REAL NOT NULL,
    setup_penalty REAL NOT NULL,
    selected_score_ranked INTEGER NOT NULL,
    selected_bucketed INTEGER NOT NULL,
    bucketed_bucket TEXT,
    return_pct REAL NOT NULL,
    won INTEGER NOT NULL,
    PRIMARY KEY (signal_date, review_date, ticker)
)
"""

_COLUMNS = (
    "signal_date, review_date, ticker, candidate_rank, score, momentum, volume, technical, "
    "fundamental, quality, setup_penalty, selected_score_ranked, selected_bucketed, "
    "bucketed_bucket, return_pct, won"
)


def _outcome(signal_date: str, review_date: str, ticker: str, rank: int = 1) -> tuple[object, ...]:
    return (signal_date, review_date, ticker, rank, 1.5, 0.9, 0.8, 0.1, 0.2, 0.3, 0.0, 1, 0, None, 0.02, 1)


class CandidateOutcomesMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"co_migration_{uuid.uuid4().hex}"
        self.settings = Settings(base_dir=base_dir, data_dir=base_dir / "data", db_path=base_dir / "data" / "test.db")
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.settings.base_dir, ignore_errors=True)

    def _settings_at(self, name: str) -> Settings:
        return Settings(
            base_dir=self.settings.base_dir,
            data_dir=self.settings.data_dir,
            db_path=self.settings.data_dir / name,
        )

    def _legacy_db(self, *, with_owner_column: bool) -> None:
        """Build a pre-migration DB: current schema except a legacy candidate_outcomes."""
        init_db(self.settings)
        with connect(self.settings) as conn:
            conn.execute("DROP TABLE deep_candidate_outcomes")
            conn.execute("DROP TABLE candidate_outcomes")
            conn.execute(_ORIGINAL_TABLE)
            if with_owner_column:
                # The bare upgrade path: nullable, no FK, appended last.
                conn.execute("ALTER TABLE candidate_outcomes ADD COLUMN review_run_id INTEGER")
            conn.execute(
                "CREATE INDEX idx_candidate_outcomes_review_rank ON candidate_outcomes(review_date DESC, candidate_rank)"
            )
            conn.execute("PRAGMA user_version = 0")

    def _add_review(self, conn: sqlite3.Connection, as_of: str, review: str) -> int:
        cursor = conn.execute(
            """
            INSERT INTO review_runs (
                as_of_date, review_date, avg_return, win_rate, pick_count, wins,
                momentum_weight, volume_weight
            )
            VALUES (?, ?, 0.01, 1.0, 1, 1, 0.5, 0.5)
            """,
            (as_of, review),
        )
        return int(cursor.lastrowid)

    def _insert_legacy(self, conn: sqlite3.Connection, row: tuple[object, ...], owner: object = None, has_owner: bool = True) -> None:
        if has_owner:
            conn.execute(f"INSERT INTO candidate_outcomes ({_COLUMNS}, review_run_id) VALUES ({', '.join('?' * 17)})", (*row, owner))
        else:
            conn.execute(f"INSERT INTO candidate_outcomes ({_COLUMNS}) VALUES ({', '.join('?' * 16)})", row)

    def _rows(self, table: str = "candidate_outcomes") -> list[tuple[object, ...]]:
        with connect(self.settings) as conn:
            owner = "review_run_id" if table == "candidate_outcomes" else "legacy_review_run_id"
            return [tuple(r) for r in conn.execute(f"SELECT {_COLUMNS}, {owner} FROM {table} ORDER BY signal_date, ticker")]

    def _user_version(self) -> int:
        with connect(self.settings) as conn:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def _table_exists(self, name: str) -> bool:
        with connect(self.settings) as conn:
            return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None

    @staticmethod
    def _schema(settings: Settings) -> list[tuple[str, str, str]]:
        with connect(settings) as conn:
            return [
                (row["type"], row["name"], row["sql"] or "")
                for row in conn.execute(
                    "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'candidate_outcomes' ORDER BY type, name"
                )
            ]

    def test_nullable_owner_column_is_backfilled_from_matching_review_dates(self) -> None:
        self._legacy_db(with_owner_column=True)
        with connect(self.settings) as conn:
            first = self._add_review(conn, "2026-06-01", "2026-06-02")
            second = self._add_review(conn, "2026-06-02", "2026-06-03")
            self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=first)
            self._insert_legacy(conn, _outcome("2026-06-02", "2026-06-03", "BBB"), owner=None)

        init_db(self.settings)

        self.assertEqual(
            self._rows(),
            [(*_outcome("2026-06-01", "2026-06-02", "AAA"), first), (*_outcome("2026-06-02", "2026-06-03", "BBB"), second)],
        )
        self.assertEqual(self._user_version(), SCHEMA_VERSION)
        # The same version 0 upgrade creates the deep table, empty: no backfill (#98).
        with connect(self.settings) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM deep_candidate_outcomes").fetchone()[0], 0)
        self.assertFalse(self._table_exists("candidate_outcomes_orphans"))

    def test_table_without_owner_column_is_backfilled(self) -> None:
        self._legacy_db(with_owner_column=False)
        with connect(self.settings) as conn:
            review_id = self._add_review(conn, "2026-06-01", "2026-06-02")
            self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), has_owner=False)

        init_db(self.settings)

        self.assertEqual(self._rows(), [(*_outcome("2026-06-01", "2026-06-02", "AAA"), review_id)])

    def test_dangling_or_mismatched_owner_is_replaced_by_the_date_matched_review(self) -> None:
        self._legacy_db(with_owner_column=True)
        with connect(self.settings) as conn:
            first = self._add_review(conn, "2026-06-01", "2026-06-02")
            second = self._add_review(conn, "2026-06-02", "2026-06-03")
            self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=999)
            self._insert_legacy(conn, _outcome("2026-06-02", "2026-06-03", "BBB"), owner=first)

        init_db(self.settings)

        self.assertEqual([row[-1] for row in self._rows()], [first, second])

    def test_duplicate_review_runs_resolve_to_the_surviving_run(self) -> None:
        self._legacy_db(with_owner_column=True)
        with connect(self.settings) as conn:
            # Recreate review_runs without its UNIQUE key so it can hold a legacy duplicate.
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'review_runs'").fetchone()[0]
            conn.execute("DROP INDEX idx_review_runs_signal_review")
            conn.execute("DROP TABLE review_runs")
            conn.execute(ddl.replace(",\n    UNIQUE (as_of_date, review_date)", ""))
            conn.execute(
                "INSERT INTO review_runs (id, as_of_date, review_date, avg_return, win_rate, pick_count, wins, "
                "momentum_weight, volume_weight, strategy_version, missed_movers_captured, created_at) VALUES "
                "(1, '2026-06-01', '2026-06-02', 0, 0, 0, 0, 0.5, 0.5, 'score-v1', 0, 'x'), "
                "(2, '2026-06-01', '2026-06-02', 0, 0, 0, 0, 0.5, 0.5, 'score-v1', 0, 'x')"
            )
            self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=1)

        init_db(self.settings)

        self.assertEqual([row[-1] for row in self._rows()], [2])

    def test_orphans_are_quarantined_not_deleted(self) -> None:
        self._legacy_db(with_owner_column=True)
        with connect(self.settings) as conn:
            review_id = self._add_review(conn, "2026-06-01", "2026-06-02")
            self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=review_id)
            self._insert_legacy(conn, _outcome("2026-05-28", "2026-05-29", "ZZZ"), owner=None)
            self._insert_legacy(conn, _outcome("2026-05-29", "2026-06-01", "YYY"), owner=42)

        init_db(self.settings)

        self.assertEqual(self._rows(), [(*_outcome("2026-06-01", "2026-06-02", "AAA"), review_id)])
        self.assertEqual(
            self._rows("candidate_outcomes_orphans"),
            [(*_outcome("2026-05-28", "2026-05-29", "ZZZ"), None), (*_outcome("2026-05-29", "2026-06-01", "YYY"), 42)],
        )

    def test_running_init_db_twice_preserves_data_and_is_idempotent(self) -> None:
        self._legacy_db(with_owner_column=True)
        with connect(self.settings) as conn:
            self._add_review(conn, "2026-06-01", "2026-06-02")
            self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=None)
            self._insert_legacy(conn, _outcome("2026-05-28", "2026-05-29", "ZZZ"), owner=None)

        init_db(self.settings)
        first_rows, first_orphans, first_schema = self._rows(), self._rows("candidate_outcomes_orphans"), self._schema(self.settings)
        with patch.object(database, "_rebuild_candidate_outcome_owners") as rebuild:
            init_db(self.settings)
        rebuild.assert_not_called()

        self.assertEqual(self._rows(), first_rows)
        self.assertEqual(self._rows("candidate_outcomes_orphans"), first_orphans)
        self.assertEqual(self._schema(self.settings), first_schema)
        self.assertEqual(self._user_version(), SCHEMA_VERSION)

    def test_forced_failure_rolls_back_the_whole_rebuild(self) -> None:
        self._legacy_db(with_owner_column=True)
        with connect(self.settings) as conn:
            self._add_review(conn, "2026-06-01", "2026-06-02")
            self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=None)
            self._insert_legacy(conn, _outcome("2026-05-28", "2026-05-29", "ZZZ"), owner=None)
        before_rows, before_schema = self._rows(), self._schema(self.settings)

        with patch.object(database, "_check_candidate_outcome_foreign_keys", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                init_db(self.settings)

        self.assertEqual(self._rows(), before_rows)
        self.assertEqual(self._schema(self.settings), before_schema)
        self.assertFalse(self._table_exists("candidate_outcomes_orphans"))
        self.assertFalse(self._table_exists("candidate_outcomes_legacy"))
        self.assertEqual(self._user_version(), 0)

        init_db(self.settings)
        self.assertEqual([row[-1] is not None for row in self._rows()], [True])

    def test_foreign_key_violation_aborts_the_migration(self) -> None:
        with connect(self.settings) as conn:
            conn.execute("CREATE TABLE review_runs (id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE candidate_outcomes (review_run_id INTEGER REFERENCES review_runs(id))")
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("INSERT INTO candidate_outcomes VALUES (7)")
            with self.assertRaises(sqlite3.IntegrityError):
                database._check_candidate_outcome_foreign_keys(conn)

    def test_upgraded_schema_matches_a_fresh_schema(self) -> None:
        self._legacy_db(with_owner_column=True)
        init_db(self.settings)
        fresh = self._settings_at("fresh.db")
        init_db(fresh)

        self.assertEqual(self._schema(self.settings), self._schema(fresh))
        with connect(self.settings) as conn:
            columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(candidate_outcomes)")}
            foreign_keys = [tuple(row)[2:5] for row in conn.execute("PRAGMA foreign_key_list(candidate_outcomes)")]
        self.assertEqual(columns["review_run_id"]["notnull"], 1)
        self.assertEqual(foreign_keys, [("review_runs", "review_run_id", "id")])

    def test_migrated_table_rejects_rows_without_an_owner(self) -> None:
        self._legacy_db(with_owner_column=True)
        init_db(self.settings)
        with self.assertRaises(sqlite3.IntegrityError):
            with connect(self.settings) as conn:
                self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=None)
        with self.assertRaises(sqlite3.IntegrityError):
            with connect(self.settings) as conn:
                self._insert_legacy(conn, _outcome("2026-06-01", "2026-06-02", "AAA"), owner=12345)


if __name__ == "__main__":
    unittest.main()
