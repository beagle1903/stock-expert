"""Opening prices from Borsa Istanbul DataStore end-of-day files (GitHub issue #121).

The operator downloads the monthly PP_GUNSONUFIYATHACIM CSV files by hand; this module
only reads local files and never contacts DataStore, whose terms bar automated access.
The layout follows the published format: two header rows (Turkish, English), UTF-8,
semicolons, decimal points. Files and their prices must stay out of the repository.
"""

from __future__ import annotations

import csv
import json
import math
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

from stock_expert.config import Settings
from stock_expert.database import BIST_DATASTORE_SOURCE, import_open_close_bars

FILE_PATTERN = "PP_GUNSONUFIYATHACIM*.csv"
# Equity series only: rights, warrants and other instruments have other suffixes.
EQUITY_SUFFIX = ".E"
# ACILIS FIYATI is the first price of the day; ACILIS SEANSI FIYATI is the auction only.
COLUMNS = ("TARIH", "ISLEM KODU", "ACILIS FIYATI", "KAPANIS FIYATI", "TOPLAM ISLEM ADEDI")
_TURKISH_LETTERS = str.maketrans("ıİşŞğĞüÜöÖçÇ", "IISSGGUUOOCC")


class DatastoreFileError(ValueError):
    pass


class DatastoreBar(NamedTuple):
    day: date
    ticker: str
    open_price: float
    close_price: float
    volume: float
    file_name: str


def _header_name(text: str) -> str:
    return " ".join(text.translate(_TURKISH_LETTERS).upper().split())


def _price(text: str) -> float:
    value = float(text) if text.strip() else 0.0
    if not math.isfinite(value):
        raise ValueError(f"not a number: {text}")
    return value


def read_datastore_file(path: Path) -> list[DatastoreBar]:
    """Traded equity bars of one file; rows without an open or a close are left out.

    Captured rows are permanent, so anything that could shift a value into another
    column or row stops the file instead of being skipped.
    """
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return _read_rows(path, csv.reader(handle, delimiter=";"))
    except UnicodeDecodeError as exc:
        raise DatastoreFileError(f"{path.name}: not a UTF-8 file") from exc
    except csv.Error as exc:
        raise DatastoreFileError(f"{path.name}: {exc}") from exc


def _read_rows(path: Path, rows: Any) -> list[DatastoreBar]:
    header = [_header_name(cell) for cell in next(rows, [])]
    missing = [name for name in COLUMNS if name not in header]
    if missing:
        raise DatastoreFileError(f"{path.name}: missing columns {', '.join(missing)}")
    day_at, code_at, open_at, close_at, volume_at = (header.index(name) for name in COLUMNS)
    if any(cell.strip()[:1].isdigit() for cell in next(rows, [])):
        raise DatastoreFileError(f"{path.name}: line 2 holds data, not the English header")
    bars = []
    for number, row in enumerate(rows, start=3):
        if rows.line_num != number:
            raise DatastoreFileError(f"{path.name}: cannot read line {number}: a quoted value runs over several lines")
        if not row:
            continue
        if len(row) != len(header):
            raise DatastoreFileError(
                f"{path.name}: cannot read line {number}: {len(row)} values for {len(header)} columns"
            )
        try:
            day = date.fromisoformat(row[day_at].strip())
            code = row[code_at].strip().upper()
            open_price, close_price, volume = (_price(row[at]) for at in (open_at, close_at, volume_at))
        except ValueError as exc:
            raise DatastoreFileError(f"{path.name}: cannot read line {number}: {exc}") from exc
        if code.endswith(EQUITY_SUFFIX) and open_price > 0 and close_price > 0:
            ticker = code.removesuffix(EQUITY_SUFFIX)
            bars.append(DatastoreBar(day, ticker, open_price, close_price, volume, path.name))
    return bars


def _input_files(inputs: list[str]) -> list[Path]:
    files: list[Path] = []
    for item in inputs:
        path = Path(item)
        found = sorted(path.glob(FILE_PATTERN)) if path.is_dir() else [path] if path.is_file() else []
        if not found:
            raise DatastoreFileError(f"no DataStore file at {item}")
        files.extend(found)
    return files


def import_datastore_command(settings: Settings, inputs: list[str], dry_run: bool) -> str:
    files = _input_files(inputs)
    bars: dict[tuple[date, str], DatastoreBar] = {}
    for path in files:
        for bar in read_datastore_file(path):
            known = bars.setdefault((bar.day, bar.ticker), bar)
            if known[:5] != bar[:5]:
                raise DatastoreFileError(
                    f"{known.file_name} and {bar.file_name} disagree on {bar.ticker} {bar.day.isoformat()}"
                )
    report = import_open_close_bars(settings, bars.values(), BIST_DATASTORE_SOURCE, dry_run=dry_run)
    return json.dumps({"dry_run": dry_run, "files": [path.name for path in files], **report}, indent=2)
