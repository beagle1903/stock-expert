from __future__ import annotations

import math
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from stock_expert.constants import (
    DEFAULT_LLM_DEADLINE_SECONDS,
    DEFAULT_LLM_MAX_ATTEMPTS,
    DEFAULT_LLM_MAX_TOKENS,
    DEFAULT_LLM_MODEL,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    MAX_LLM_DEADLINE_SECONDS,
    MAX_LLM_MAX_ATTEMPTS,
    MAX_LLM_TIMEOUT_SECONDS,
)


@dataclass(frozen=True)
class Settings:
    base_dir: Path
    data_dir: Path
    db_path: Path
    default_pick_count: int = 5
    low_liquidity_threshold: float = 1_000_000
    max_abs_momentum: float = 0.15
    same_day_chase_threshold_pct: float = 8.0
    same_day_chase_penalty_per_pct: float = 0.03
    max_same_day_chase_penalty: float = 0.12
    limit_up_like_return_pct: float = 9.0
    fade_then_rechase_penalty: float = 0.08
    fade_then_rechase_breadth_extra: float = 0.04
    setup_penalized_limit_up_min_penalty: float = 0.05
    setup_penalized_limit_up_min_rank: int = 50
    near_cutoff_max_rank: int = 20
    missed_top_mover_limit: int = 12
    near_cutoff_missed_mover_slots: int = 5
    llm_model: str = DEFAULT_LLM_MODEL
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS
    llm_max_tokens: int = DEFAULT_LLM_MAX_TOKENS
    llm_max_attempts: int = DEFAULT_LLM_MAX_ATTEMPTS
    llm_deadline_seconds: float = DEFAULT_LLM_DEADLINE_SECONDS
    # Optional secret: absent means the LLM arm is unavailable. Excluded from repr
    # so it never reaches logs; it is never persisted.
    openrouter_api_key: str | None = field(default=None, repr=False)


def _sanitize_branch_name(branch_name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in branch_name.strip().lower())
    return cleaned.strip("_")


def _load_dotenv(base_dir: Path) -> None:
    env_path = base_dir / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _default_db_path(base_dir: Path, data_dir: Path) -> Path:
    override = os.environ.get("STOCK_EXPERT_DB_PATH", "").strip()
    if override:
        override_path = Path(override).expanduser()
        if not override_path.is_absolute():
            override_path = base_dir / override_path
        return override_path
    try:
        branch_name = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=base_dir,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        branch_name = ""
    if branch_name == "main":
        return data_dir / "stock_expert.db"
    if not branch_name:
        try:
            short_sha = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=base_dir,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            short_sha = ""
        identity = _sanitize_branch_name(short_sha) or "unknown"
        return data_dir / f"stock_expert_detached_{identity}.db"
    sanitized = _sanitize_branch_name(branch_name)
    if not sanitized:
        return data_dir / "stock_expert_detached_unknown.db"
    return data_dir / f"stock_expert_{sanitized}.db"


def _env_text(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _warn_setting(name: str, raw: str, rule: str, default: object) -> None:
    # Only the key name and its non-secret numeric text are printed, never the API key.
    print(
        f"warning: ignoring {name}={raw!r} ({rule}); using default {default}",
        file=sys.stderr,
    )


def _env_bounded_int(name: str, default: int, maximum: int | None = None) -> int:
    """Positive int from the environment; bad or out-of-range values warn and fall back."""
    raw = _env_text(name)
    if raw is None:
        return default
    rule = "must be a positive integer" + (f" <= {maximum}" if maximum is not None else "")
    try:
        value = int(raw)
    except ValueError:
        _warn_setting(name, raw, rule, default)
        return default
    if value <= 0 or (maximum is not None and value > maximum):
        _warn_setting(name, raw, rule, default)
        return default
    return value


def _env_bounded_seconds(name: str, default: float, maximum: float | None = None) -> float:
    """Positive seconds from the environment; bad or out-of-range values warn and fall back."""
    raw = _env_text(name)
    if raw is None:
        return default
    rule = "must be a positive number of seconds" + (f" <= {maximum:g}" if maximum is not None else "")
    try:
        value = float(raw)
    except ValueError:
        _warn_setting(name, raw, rule, default)
        return default
    if not math.isfinite(value) or value <= 0 or (maximum is not None and value > maximum):
        _warn_setting(name, raw, rule, default)
        return default
    return value


def get_settings() -> Settings:
    base_dir = Path(__file__).resolve().parent.parent
    _load_dotenv(base_dir)
    data_dir = base_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        base_dir=base_dir,
        data_dir=data_dir,
        db_path=_default_db_path(base_dir, data_dir),
        llm_model=_env_text("STOCK_EXPERT_LLM_MODEL") or DEFAULT_LLM_MODEL,
        llm_timeout_seconds=_env_bounded_seconds(
            "STOCK_EXPERT_LLM_TIMEOUT_SECONDS", DEFAULT_LLM_TIMEOUT_SECONDS, MAX_LLM_TIMEOUT_SECONDS
        ),
        llm_max_tokens=_env_bounded_int("STOCK_EXPERT_LLM_MAX_TOKENS", DEFAULT_LLM_MAX_TOKENS),
        llm_max_attempts=_env_bounded_int(
            "STOCK_EXPERT_LLM_MAX_ATTEMPTS", DEFAULT_LLM_MAX_ATTEMPTS, MAX_LLM_MAX_ATTEMPTS
        ),
        llm_deadline_seconds=_env_bounded_seconds(
            "STOCK_EXPERT_LLM_DEADLINE_SECONDS", DEFAULT_LLM_DEADLINE_SECONDS, MAX_LLM_DEADLINE_SECONDS
        ),
        openrouter_api_key=_env_text("OPENROUTER_API_KEY"),
    )
