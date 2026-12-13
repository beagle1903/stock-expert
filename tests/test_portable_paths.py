"""Guard against machine-specific interpreter and workspace paths (GitHub issue #48)."""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent

# Assembled from parts so this file does not match its own patterns.
FORBIDDEN_PATTERNS = {
    "fixed conda interpreter": re.compile("mini" + r"conda3", re.IGNORECASE),
    "user profile folder": re.compile(r"[A-Z]:(?:\\\\|\\|/)+" + "Users" + r"(?:\\\\|\\|/)", re.IGNORECASE),
    "old workspace root": re.compile("Documents" + r"(?:\\\\|\\|/)+dev(?:\\\\|\\|/)+stock", re.IGNORECASE),
}

# Historical plans and scratch notes keep their original commands.
EXEMPT_PREFIXES = ("docs/superpowers/", "docs/scratch/")
# Files that name the forbidden paths on purpose, as test needles.
EXEMPT_FILES = {"tests/test_project_skills.py"}

BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".db", ".sqlite", ".xlsx", ".pdf", ".woff", ".woff2"}


def tracked_files() -> list[str]:
    git = shutil.which("git")
    if git is None:
        raise unittest.SkipTest("git is not available")
    result = subprocess.run(
        [git, "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=False
    )
    if result.returncode != 0:
        raise unittest.SkipTest("not a git checkout")
    return [name for name in result.stdout.decode("utf-8").split("\0") if name]


class PortablePathTests(unittest.TestCase):
    def test_tracked_files_carry_no_machine_specific_paths(self) -> None:
        offenders: list[str] = []
        for name in tracked_files():
            if name.startswith(EXEMPT_PREFIXES) or name in EXEMPT_FILES:
                continue
            path = REPO_ROOT / name
            if path.suffix.lower() in BINARY_SUFFIXES or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for line_number, line in enumerate(text.splitlines(), start=1):
                for label, pattern in FORBIDDEN_PATTERNS.items():
                    if pattern.search(line):
                        offenders.append(f"{name}:{line_number}: {label}")
        self.assertEqual(offenders, [], "Use python on PATH, sys.executable, or repo-relative paths")

    def test_patterns_catch_known_variants(self) -> None:
        samples = (
            "D:\\" + "mini" + "conda3\\python.exe",
            "D:/" + "mini" + "conda3/python.exe",
            "D:\\\\" + "mini" + "conda3\\\\python.exe",
            "C:\\" + "Users" + "\\someone\\file.png",
            "C:/" + "Users" + "/someone/file.png",
            "C:\\" + "Users" + "\\x\\" + "Documents" + "\\dev\\stock expert",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(any(p.search(sample) for p in FORBIDDEN_PATTERNS.values()))


if __name__ == "__main__":
    unittest.main()
