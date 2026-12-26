"""Container entrypoint (#22): report the image's commit and refuse to create a database.

Python rather than shell, because a CRLF checkout on Windows breaks shell scripts.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def missing_database_error(environment: dict[str, str]) -> str | None:
    """SQLite would silently create a new database in a wrong or empty data folder."""
    if environment.get("STOCK_EXPERT_ALLOW_NEW_DB") == "1":
        return None
    configured = environment.get("STOCK_EXPERT_DB_PATH", "").strip()
    if not configured:
        return "STOCK_EXPERT_DB_PATH is not set; start the container through compose.yaml."
    path = Path(configured)
    if path.is_file() and path.stat().st_size > 0:
        return None
    return (
        f"{path} does not exist or is empty. Check that the mounted folder is the repository's data/ folder. "
        "To create a new database on purpose, set STOCK_EXPERT_ALLOW_NEW_DB=1 for one command."
    )


def main(arguments: list[str], environment: dict[str, str]) -> int:
    # stderr, so CLI output on stdout stays the same as on the host.
    commit = environment.get("STOCK_EXPERT_IMAGE_COMMIT", "unknown")
    print(f"[docker] stock-expert commit {commit}", file=sys.stderr, flush=True)
    error = missing_database_error(environment)
    if error:
        print(f"[docker] refusing to start: {error}", file=sys.stderr)
        return 1
    if not arguments:
        print("[docker] no command given", file=sys.stderr)
        return 2
    os.execvp(arguments[0], arguments)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], dict(os.environ)))
