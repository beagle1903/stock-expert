from __future__ import annotations

import unittest
from pathlib import Path

from tests.test_project_subagents import parse_frontmatter


REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / ".claude" / "skills"

# Claude Code operator skills. `console` is the port of the Cursor `/run`
# skill, renamed because Claude Code ships a built-in `run` skill.
SKILL_SPECS = {
    "bist": (
        "mcp__Claude_Browser__",
        "publish_capture.py",
        "python.exe -m stock_expert routine",
        "review_pick_results",
        "miss_analysis.py",
        "review_missed_mover_results",
        "not_captured",
        "git status --short",
    ),
    "routine": (
        "python.exe -m stock_expert routine",
        "snapshot_id",
        "review_run_id",
        "review_pick_results",
        "git status --short",
        "Do not ask",
        "data/stock_expert_<branch>.db",
    ),
    "console": (
        "node frontend/scripts/dev.mjs",
        "frontend/node_modules/vite/bin/vite.js",
        ".test_tmp/web-launch-session.json",
        ".test_tmp/web-watchdog-summary.json",
        "STOCK_EXPERT_API_PORT",
        "STOCK_EXPERT_UI_PORT",
        "`uiUrl`",
        "STOCK_EXPERT_WATCHDOG_ALLOW_SHORT=1",
        "five minutes",
        "`passed` or\n   `failed`",
        "likelyCause",
        "mcp__Claude_Browser__",
        "http://127.0.0.1:5173/",
    ),
    "refresh-data": (
        ".claude/skills/bist/SKILL.md",
        "publish_capture.py",
        "Do not run `routine` automatically",
        "Do not bypass CAPTCHA",
        "UTF-8 BOM",
        "git status --short",
        ".claude/skills/console/SKILL.md",
        "http://127.0.0.1:5173/?view=runs",
        "mcp__Claude_Browser__",
    ),
}

# Skills that open the database on the host must first rule out a running container (#22).
DATABASE_SKILLS = ("routine", "bist", "console")

OTHER_TOOL_NEEDLES = ("cursor-ide-browser", "Cursor's", "Codex", "C:\\Users", "D:\\miniconda3")

# Cursor and Codex overlay folders deleted under GitHub issue #36.
RETIRED_OVERLAY_DIRS = (".cursor", ".codex", "plugins", ".agents")


def read_skill(name: str) -> tuple[dict[str, object], str]:
    return parse_frontmatter((SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8"))


class ClaudeCodeSkillTests(unittest.TestCase):
    def test_skills_dir_contains_exactly_the_operator_skills(self) -> None:
        names = {path.parent.name for path in SKILLS_DIR.glob("*/SKILL.md")}
        self.assertEqual(names, set(SKILL_SPECS))

    def test_no_project_skill_shadows_the_built_in_run_skill(self) -> None:
        self.assertFalse((SKILLS_DIR / "run").exists())

    def test_skill_frontmatter_names_match_their_folders(self) -> None:
        for name in SKILL_SPECS:
            with self.subTest(name):
                fields, _ = read_skill(name)
                self.assertEqual(fields.get("name"), name)
                self.assertIn(f"/{name}", str(fields.get("description")))
                self.assertIn("Use when", str(fields.get("description")))

    def test_skills_keep_their_operator_contract(self) -> None:
        for name, needles in SKILL_SPECS.items():
            _, body = read_skill(name)
            for needle in needles:
                with self.subTest(skill=name, needle=needle):
                    self.assertIn(needle, body)

    def test_database_skills_check_for_the_docker_console_first(self) -> None:
        for name in DATABASE_SKILLS:
            _, body = read_skill(name)
            with self.subTest(name):
                self.assertIn("label=com.docker.compose.project=stock-expert", body)
                self.assertLess(body.index("docker ps --filter"), body.index(
                    "node frontend/scripts/dev.mjs" if name == "console" else "python.exe -m stock_expert routine"
                ))

    def test_skills_carry_no_cursor_codex_or_machine_specific_paths(self) -> None:
        for name in SKILL_SPECS:
            _, body = read_skill(name)
            for needle in OTHER_TOOL_NEEDLES:
                with self.subTest(skill=name, needle=needle):
                    self.assertNotIn(needle, body)

    def test_retired_overlay_folders_are_gone(self) -> None:
        for name in RETIRED_OVERLAY_DIRS:
            with self.subTest(name):
                self.assertFalse((REPO_ROOT / name).exists())

    def test_skills_take_the_read_order_from_agents_md(self) -> None:
        for name in SKILL_SPECS:
            _, body = read_skill(name)
            with self.subTest(name):
                self.assertIn("the `AGENTS.md` read order", body)
                self.assertNotIn("docs/rules/output.md", body)

    def test_refresh_data_never_runs_the_routine(self) -> None:
        _, body = read_skill("refresh-data")
        self.assertNotIn("python.exe -m stock_expert routine", body)

    def test_bist_always_analyses_misses_between_verification_and_report(self) -> None:
        _, body = read_skill("bist")
        section = body[body.index("## Miss analysis"):]
        command = "python.exe .claude\\skills\\bist\\miss_analysis.py <review_run_id>"
        self.assertIn(command, section)
        self.assertIn("Do not ask", section)
        # A bucketed basket is not chosen by score rank, so the notes are not causes.
        self.assertIn("`qualified_buckets`", section)
        self.assertIn("rank labels, not causes", section)
        self.assertIn("runs no miss analysis", " ".join(body.split()))
        positions = [
            body.index("python.exe -m stock_expert routine\n```"),
            body.index("Verify the printed `snapshot_id`"),
            body.index("## Miss analysis"),
            body.index("## Report"),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("miss analysis", body[positions[-1]:].lower())

    def test_routine_skill_stays_out_of_strategy_analysis(self) -> None:
        _, body = read_skill("routine")
        self.assertIn("Do not expand into strategy analysis unless requested.", body)
        self.assertNotIn("miss_analysis.py", body)

    def test_skills_reference_only_files_that_exist(self) -> None:
        paths = (
            ".claude/skills/bist/SKILL.md",
            ".claude/skills/bist/publish_capture.py",
            ".claude/skills/bist/miss_analysis.py",
            ".claude/skills/console/SKILL.md",
            "frontend/scripts/dev.mjs",
            "memory.md",
            "docs/context/project.md",
            "AGENTS.md",
            "docs/conventions.md",
        )
        for path in paths:
            with self.subTest(path):
                self.assertTrue((REPO_ROOT / path).is_file())


if __name__ == "__main__":
    unittest.main()
