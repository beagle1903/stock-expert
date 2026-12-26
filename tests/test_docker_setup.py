"""Docker packaging rules that must hold without a Docker daemon (GitHub issue #22).

CI's `docker` job checks the built images and the running containers.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import shutil
import unittest
import uuid
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("docker_entrypoint", REPO_ROOT / "scripts" / "docker_entrypoint.py")
docker_entrypoint = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(docker_entrypoint)


def read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


class DockerEntrypointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = REPO_ROOT / ".test_tmp" / f"docker-{uuid.uuid4().hex}"
        self.folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.database = self.folder / "stock_expert.db"
        self.environment = {"STOCK_EXPERT_DB_PATH": str(self.database), "STOCK_EXPERT_IMAGE_COMMIT": "abc123"}

    def run_entrypoint(self) -> tuple[int | None, str, mock.Mock]:
        stderr = io.StringIO()
        with mock.patch.object(docker_entrypoint.os, "execvp") as execvp, contextlib.redirect_stderr(stderr):
            code = docker_entrypoint.main(["python", "-m", "stock_expert"], self.environment)
        return code, stderr.getvalue(), execvp

    def test_missing_or_empty_database_is_refused_and_not_created(self) -> None:
        code, output, execvp = self.run_entrypoint()
        self.assertEqual(code, 1)
        self.assertIn("refusing to start", output)
        self.assertFalse(self.database.exists())
        self.database.touch()
        self.assertEqual(self.run_entrypoint()[0], 1)
        execvp.assert_not_called()

    def test_unset_database_path_is_refused(self) -> None:
        del self.environment["STOCK_EXPERT_DB_PATH"]
        self.assertEqual(self.run_entrypoint()[0], 1)

    def test_existing_database_runs_the_command_and_reports_the_commit(self) -> None:
        self.database.write_bytes(b"SQLite format 3\x00")
        _, output, execvp = self.run_entrypoint()
        execvp.assert_called_once_with("python", ["python", "-m", "stock_expert"])
        self.assertIn("commit abc123", output)

    def test_a_new_database_needs_the_explicit_flag(self) -> None:
        self.environment["STOCK_EXPERT_ALLOW_NEW_DB"] = "1"
        self.run_entrypoint()[2].assert_called_once()


class DockerFilesTests(unittest.TestCase):
    def test_build_context_is_an_allow_list(self) -> None:
        rules = [line for line in read(".dockerignore").splitlines() if line and not line.startswith("#")]
        self.assertEqual(rules[0], "*")
        admitted = {rule for rule in rules if rule.startswith("!")}
        self.assertEqual(
            admitted,
            {
                "!stock_expert/",
                "!scripts/docker_entrypoint.py",
                "!frontend/package.json",
                "!frontend/package-lock.json",
                "!frontend/index.html",
                "!frontend/tsconfig.json",
                "!frontend/vite.config.mjs",
                "!frontend/config/",
                "!frontend/src/",
            },
        )
        last_admitted = max(rules.index(rule) for rule in admitted)
        for rule in ("**/.env*", "**/*.db", "**/*.csv"):
            self.assertGreater(rules.index(rule), last_admitted)

    def test_only_the_ui_port_is_published_and_only_on_loopback(self) -> None:
        compose = read("compose.yaml")
        self.assertEqual(compose.count("ports:"), 1)
        self.assertEqual(re.findall(r"^\s+host_ip: (.+)$", compose, re.MULTILINE), ["127.0.0.1"])
        self.assertIn('published: "${STOCK_EXPERT_UI_PORT:-5173}"', compose)
        self.assertIn('network_mode: "service:api"', compose)

    def test_compose_names_the_database_and_never_creates_the_data_folder(self) -> None:
        compose = read("compose.yaml")
        self.assertIn("STOCK_EXPERT_DB_PATH: /app/data/stock_expert.db", compose)
        self.assertIn("create_host_path: false", compose)
        # Forwarding it would silently disable the missing-database check.
        self.assertNotIn("STOCK_EXPERT_ALLOW_NEW_DB", compose)

    def test_images_are_tagged_by_a_required_commit(self) -> None:
        self.assertIn("image: stock-expert-api:${STOCK_EXPERT_COMMIT:?", read("compose.yaml"))
        self.assertNotIn(":latest", read("compose.yaml"))

    def test_base_images_are_pinned_and_runtime_users_are_not_root(self) -> None:
        dockerfile = read("Dockerfile")
        for line in re.findall(r"^FROM .+$", dockerfile, re.MULTILINE):
            self.assertRegex(line, r"@sha256:[0-9a-f]{64} AS ")
        self.assertEqual(re.findall(r"^USER (.+)$", dockerfile, re.MULTILINE), ["stock", "node"])


if __name__ == "__main__":
    unittest.main()
