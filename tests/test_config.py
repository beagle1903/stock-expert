from __future__ import annotations

import io
import subprocess
import os
import shutil
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from stock_expert.config import Settings, _default_db_path, _load_dotenv, get_settings
from stock_expert.constants import DEFAULT_LLM_MODEL


class DefaultDatabasePathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_dir = Path("C:/repo")
        self.data_dir = self.base_dir / "data"

    @patch.dict("os.environ", {}, clear=True)
    def test_main_uses_primary_database(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout="main\n", stderr="")
        with patch("stock_expert.config.subprocess.run", return_value=completed):
            path = _default_db_path(self.base_dir, self.data_dir)

        self.assertEqual(path, self.data_dir / "stock_expert.db")

    @patch.dict("os.environ", {}, clear=True)
    def test_detached_head_uses_isolated_database(self) -> None:
        branch = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        sha = subprocess.CompletedProcess([], 0, stdout="abc1234\n", stderr="")
        with patch("stock_expert.config.subprocess.run", side_effect=[branch, sha]):
            path = _default_db_path(self.base_dir, self.data_dir)

        self.assertEqual(path, self.data_dir / "stock_expert_detached_abc1234.db")

    @patch.dict("os.environ", {}, clear=True)
    def test_git_failure_uses_isolated_unknown_database(self) -> None:
        with patch("stock_expert.config.subprocess.run", side_effect=OSError("git missing")):
            path = _default_db_path(self.base_dir, self.data_dir)

        self.assertEqual(path, self.data_dir / "stock_expert_detached_unknown.db")

    @patch.dict("os.environ", {}, clear=True)
    def test_feature_branch_and_database_override_paths(self) -> None:
        feature = subprocess.CompletedProcess([], 0, stdout="codex/Add Indicators\n", stderr="")
        with patch("stock_expert.config.subprocess.run", return_value=feature):
            path = _default_db_path(self.base_dir, self.data_dir)
        self.assertEqual(path, self.data_dir / "stock_expert_codex_add_indicators.db")

        os.environ["STOCK_EXPERT_DB_PATH"] = "data/custom.db"
        self.assertEqual(
            _default_db_path(self.base_dir, self.data_dir),
            self.base_dir / "data/custom.db",
        )

    @patch.dict("os.environ", {"EXISTING": "keep"}, clear=True)
    def test_dotenv_loads_valid_missing_values_without_overwriting(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent / ".test_tmp" / f"config_{uuid.uuid4().hex}"
        base_dir.mkdir(parents=True)
        try:
            (base_dir / ".env").write_text(
                "\n# comment\nINVALID\nNEW_VALUE='loaded'\nEXISTING=replaced\n",
                encoding="utf-8",
            )

            _load_dotenv(base_dir)

            self.assertEqual(os.environ["NEW_VALUE"], "loaded")
            self.assertEqual(os.environ["EXISTING"], "keep")
        finally:
            shutil.rmtree(base_dir, ignore_errors=True)

    def test_get_settings_builds_paths_from_module_location(self) -> None:
        project = Path(__file__).resolve().parent.parent / ".test_tmp" / f"settings_{uuid.uuid4().hex}"
        fake_module = project / "stock_expert" / "config.py"
        fake_module.parent.mkdir(parents=True)
        try:
            with (
                patch("stock_expert.config.__file__", str(fake_module)),
                patch("stock_expert.config._load_dotenv") as load_dotenv,
                patch(
                    "stock_expert.config._default_db_path",
                    return_value=project / "data/test.db",
                ),
            ):
                settings = get_settings()

            self.assertEqual(settings.base_dir, project)
            self.assertTrue(settings.data_dir.exists())
            load_dotenv.assert_called_once_with(project)
        finally:
            shutil.rmtree(project, ignore_errors=True)


class LlmSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project = Path(__file__).resolve().parent.parent / ".test_tmp" / f"llm_settings_{uuid.uuid4().hex}"
        self.fake_module = self.project / "stock_expert" / "config.py"
        self.fake_module.parent.mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.project, ignore_errors=True)

    def _settings(self) -> Settings:
        with (
            patch("stock_expert.config.__file__", str(self.fake_module)),
            patch("stock_expert.config._default_db_path", return_value=self.project / "data/test.db"),
        ):
            return get_settings()

    @patch.dict("os.environ", {}, clear=True)
    def test_defaults_without_env(self) -> None:
        settings = self._settings()
        self.assertEqual(settings.llm_model, DEFAULT_LLM_MODEL)
        self.assertEqual(DEFAULT_LLM_MODEL, "nvidia/nemotron-3.5-super-vl:free")
        self.assertEqual(settings.llm_timeout_seconds, 240.0)
        self.assertEqual(settings.llm_max_tokens, 16000)
        self.assertEqual(settings.llm_max_attempts, 3)
        self.assertEqual(settings.llm_deadline_seconds, 360.0)
        self.assertIsNone(settings.openrouter_api_key)

    @patch.dict(
        "os.environ",
        {
            "STOCK_EXPERT_LLM_MODEL": "vendor/other-model",
            "STOCK_EXPERT_LLM_TIMEOUT_SECONDS": "12.5",
            "STOCK_EXPERT_LLM_MAX_TOKENS": "2000",
            "STOCK_EXPERT_LLM_MAX_ATTEMPTS": "5",
            "OPENROUTER_API_KEY": "sk-or-env-secret",
        },
        clear=True,
    )
    def test_env_overrides(self) -> None:
        settings = self._settings()
        self.assertEqual(settings.llm_model, "vendor/other-model")
        self.assertEqual(settings.llm_timeout_seconds, 12.5)
        self.assertEqual(settings.llm_max_tokens, 2000)
        self.assertEqual(settings.llm_max_attempts, 5)
        self.assertEqual(settings.openrouter_api_key, "sk-or-env-secret")
        self.assertNotIn("sk-or-env-secret", repr(settings))

    @patch.dict("os.environ", {"STOCK_EXPERT_LLM_MAX_TOKENS": "1500"}, clear=True)
    def test_dotenv_supplies_values_and_env_wins(self) -> None:
        (self.project / ".env").write_text(
            "\n".join(
                [
                    "STOCK_EXPERT_LLM_MODEL=vendor/dotenv-model",
                    "STOCK_EXPERT_LLM_MAX_TOKENS=999",
                    "OPENROUTER_API_KEY='sk-or-dotenv-secret'",
                ]
            ),
            encoding="utf-8",
        )
        settings = self._settings()
        self.assertEqual(settings.llm_model, "vendor/dotenv-model")
        self.assertEqual(settings.llm_max_tokens, 1500)
        self.assertEqual(settings.openrouter_api_key, "sk-or-dotenv-secret")

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "  "}, clear=True)
    def test_blank_key_is_unavailable(self) -> None:
        self.assertIsNone(self._settings().openrouter_api_key)

    def test_invalid_or_out_of_range_values_warn_and_use_defaults(self) -> None:
        cases = (
            ("STOCK_EXPERT_LLM_TIMEOUT_SECONDS", "soon", "llm_timeout_seconds", 240.0),
            ("STOCK_EXPERT_LLM_TIMEOUT_SECONDS", "0", "llm_timeout_seconds", 240.0),
            ("STOCK_EXPERT_LLM_TIMEOUT_SECONDS", "301", "llm_timeout_seconds", 240.0),
            ("STOCK_EXPERT_LLM_TIMEOUT_SECONDS", "nan", "llm_timeout_seconds", 240.0),
            ("STOCK_EXPERT_LLM_MAX_TOKENS", "-1", "llm_max_tokens", 16000),
            ("STOCK_EXPERT_LLM_MAX_TOKENS", "1.5", "llm_max_tokens", 16000),
            ("STOCK_EXPERT_LLM_MAX_ATTEMPTS", "many", "llm_max_attempts", 3),
            ("STOCK_EXPERT_LLM_MAX_ATTEMPTS", "6", "llm_max_attempts", 3),
            ("STOCK_EXPERT_LLM_DEADLINE_SECONDS", "-5", "llm_deadline_seconds", 360.0),
            ("STOCK_EXPERT_LLM_DEADLINE_SECONDS", "421", "llm_deadline_seconds", 360.0),
            ("STOCK_EXPERT_LLM_DEADLINE_SECONDS", "600", "llm_deadline_seconds", 360.0),
            ("STOCK_EXPERT_LLM_DEADLINE_SECONDS", "inf", "llm_deadline_seconds", 360.0),
        )
        for name, value, attribute, default in cases:
            env = {name: value, "OPENROUTER_API_KEY": "sk-or-never-printed"}
            with self.subTest(name=name, value=value), patch.dict("os.environ", env, clear=True):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    settings = self._settings()
                self.assertEqual(getattr(settings, attribute), default)
                warning = stderr.getvalue()
                self.assertIn(name, warning)
                self.assertEqual(warning.count("\n"), 1)
                self.assertNotIn("sk-or-never-printed", warning)

    @patch.dict(
        "os.environ",
        {
            "STOCK_EXPERT_LLM_TIMEOUT_SECONDS": "300",
            "STOCK_EXPERT_LLM_MAX_ATTEMPTS": "5",
            "STOCK_EXPERT_LLM_DEADLINE_SECONDS": "420",
        },
        clear=True,
    )
    def test_upper_bounds_are_inclusive_and_deadline_is_configurable(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            settings = self._settings()
        self.assertEqual(settings.llm_timeout_seconds, 300.0)
        self.assertEqual(settings.llm_max_attempts, 5)
        self.assertEqual(settings.llm_deadline_seconds, 420.0)
        self.assertEqual(stderr.getvalue(), "")

    def test_direct_construction_keeps_defaults(self) -> None:
        settings = Settings(base_dir=Path("x"), data_dir=Path("x/data"), db_path=Path("x/data/t.db"))
        self.assertEqual(settings.llm_model, DEFAULT_LLM_MODEL)
        self.assertIsNone(settings.openrouter_api_key)


if __name__ == "__main__":
    unittest.main()
