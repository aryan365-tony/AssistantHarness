"""Harness configuration with Raspberry Pi deployment profiles and runtime paths."""
from __future__ import annotations

import json
import os
import platform
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HARNESS_DIR = PROJECT_ROOT / ".harness"
TOOLS_REGISTRY_DIR = PROJECT_ROOT / "tools_registry"
PLUGINS_DIR = PROJECT_ROOT / "plugins"
STATE_FILE = HARNESS_DIR / "state.json"
LOG_FILE = HARNESS_DIR / "harness.log"
CHECKPOINT_DB = HARNESS_DIR / "checkpoints.sqlite"
RUNTIME_DB = HARNESS_DIR / "jarvis.sqlite"

DEFAULT_BASE_URL = "http://127.0.0.1:8000/v1"
DEFAULT_MODEL = "local-model"

EFFORT_LEVELS = ("server", "none", "minimal", "low", "medium", "high", "xhigh")

DEPLOYMENT_PROFILES: dict[str, dict[str, Any]] = {
    "pi2": {
        "max_concurrent_tasks": 1,
        "max_concurrent_agents": 1,
        "desktop_enabled": False,
        "browser_idle_close_seconds": 30,
        "artifact_quota_mb": 128,
        "memory_retention_days": 90,
        "context_budget_chars": 28000,
    },
    "pi4": {
        "max_concurrent_tasks": 2,
        "max_concurrent_agents": 2,
        "desktop_enabled": True,
        "browser_idle_close_seconds": 90,
        "artifact_quota_mb": 256,
        "memory_retention_days": 180,
        "context_budget_chars": 48000,
    },
    "pi8": {
        "max_concurrent_tasks": 4,
        "max_concurrent_agents": 4,
        "desktop_enabled": True,
        "browser_idle_close_seconds": 180,
        "artifact_quota_mb": 512,
        "memory_retention_days": 365,
        "context_budget_chars": 70000,
    },
    "desktop": {
        "max_concurrent_tasks": 4,
        "max_concurrent_agents": 4,
        "desktop_enabled": True,
        "browser_idle_close_seconds": 300,
        "artifact_quota_mb": 1024,
        "memory_retention_days": 365,
        "context_budget_chars": 70000,
    },
}


def detect_total_ram_mb() -> int:
    """Detect physical RAM in MiB without heavy external dependencies."""
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            for line in meminfo.read_text(errors="replace").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return max(1, kb // 1024)
        except Exception:
            pass
    return 4096


def detect_profile() -> str:
    arch = platform.machine().lower()
    ram_mb = detect_total_ram_mb()
    is_arm = arch in {"aarch64", "arm64", "armv7l"}
    if is_arm or ram_mb <= 8500:
        if ram_mb <= 2600:
            return "pi2"
        if ram_mb <= 5000:
            return "pi4"
        if is_arm:
            return "pi8"
    return "desktop"


class Config(dict):
    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k)

    def __setattr__(self, k, v):
        self[k] = v


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"true", "1", "yes", "on"}


def _parse_json_or_default(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return default


def load_config(config_path: Path | str | None = None) -> Config:
    # Installation owns provider settings and extensions. The current directory
    # owns the code, command working directory, and recoverable sessions.
    workspace = Path.cwd().resolve()
    path = Path(config_path) if config_path else (PROJECT_ROOT / "harness.config.json")
    stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    raw_profile = os.environ.get("HARNESS_PROFILE", stored.get("deployment_profile", "auto"))
    profile_name = detect_profile() if str(raw_profile).lower() == "auto" else str(raw_profile).lower()
    if profile_name not in DEPLOYMENT_PROFILES:
        raise ValueError(f"Invalid deployment_profile: {raw_profile}")
    profile_defaults = DEPLOYMENT_PROFILES[profile_name]

    settings: dict[str, tuple[str, Any]] = {
        "base_url": ("LLM_BASE_URL", DEFAULT_BASE_URL),
        "model": ("LLM_MODEL", DEFAULT_MODEL),
        "api_key": ("LLM_API_KEY", "not-needed"),
        "max_steps": ("MAX_STEPS", 80),
        "sub_agent_max_steps": ("SUB_AGENT_MAX_STEPS", 30),
        "terminal_timeout": ("TERMINAL_TIMEOUT", 600),
        "max_tool_output_chars": ("MAX_TOOL_OUTPUT", 20000),
        "context_budget_chars": ("CONTEXT_BUDGET", profile_defaults["context_budget_chars"]),
        "max_tokens": ("MAX_TOKENS", 8192),
        "thinking_budget": ("THINKING_BUDGET", 256),
        "reasoning_effort": ("REASONING_EFFORT", "server"),
        "temperature": ("TEMPERATURE", 0.7),
        "show_reasoning": ("SHOW_REASONING", False),
        "stream_reasoning": ("STREAM_REASONING", True),
        "desktop_vision": ("DESKTOP_VISION", False),
        "llm_timeout": ("LLM_TIMEOUT", 180),
        "llm_max_retries": ("LLM_MAX_RETRIES", 3),
        "context_window_tokens": ("CONTEXT_WINDOW_TOKENS", 32768),
        "daemon_host": ("DAEMON_HOST", "127.0.0.1"),
        "daemon_port": ("DAEMON_PORT", 8765),
        "max_concurrent_tasks": ("MAX_CONCURRENT_TASKS", profile_defaults["max_concurrent_tasks"]),
        "max_concurrent_agents": ("MAX_CONCURRENT_AGENTS", profile_defaults["max_concurrent_agents"]),
        "browser_idle_close_seconds": ("BROWSER_IDLE_CLOSE_SECONDS", profile_defaults["browser_idle_close_seconds"]),
        "artifact_quota_mb": ("ARTIFACT_QUOTA_MB", profile_defaults["artifact_quota_mb"]),
        "memory_retention_days": ("MEMORY_RETENTION_DAYS", profile_defaults["memory_retention_days"]),
        "timezone": ("TIMEZONE", "local"),
        "voice_enabled": ("VOICE_ENABLED", False),
        "wake_word": ("WAKE_WORD", "jarvis"),
        "stt_provider": ("STT_PROVIDER", "auto"),
        "tts_provider": ("TTS_PROVIDER", "auto"),
        "embedding_model": ("EMBEDDING_MODEL", ""),
        "embedding_base_url": ("EMBEDDING_BASE_URL", ""),
        "dynamic_tool_discovery": ("DYNAMIC_TOOL_DISCOVERY", False),
    }

    cfg = Config()
    cfg["deployment_profile"] = profile_name
    for key, (suffix, default) in settings.items():
        raw = os.environ.get("HARNESS_" + suffix, stored.get(key, default))
        if isinstance(default, bool):
            cfg[key] = _parse_bool(raw)
        else:
            cfg[key] = type(default)(raw)
        if key == "thinking_budget" and cfg[key] == 0:
            continue
        if type(default) is int and cfg[key] <= 0:
            raise ValueError(f"{key} must be positive")

    if cfg.reasoning_effort not in EFFORT_LEVELS:
        raise ValueError("Invalid reasoning_effort: " + cfg.reasoning_effort)

    cfg["fallback_providers"] = _parse_json_or_default(
        os.environ.get("HARNESS_FALLBACK_PROVIDERS", stored.get("fallback_providers", [])),
        [],
    )
    cfg["role_models"] = _parse_json_or_default(
        os.environ.get("HARNESS_ROLE_MODELS", stored.get("role_models", {})),
        {},
    )
    cfg["llm_capabilities"] = _parse_json_or_default(
        os.environ.get("HARNESS_LLM_CAPABILITIES", stored.get("llm_capabilities", {})),
        {},
    )

    runtime = workspace / ".harness"
    runtime.mkdir(exist_ok=True)
    ext_runtime = PROJECT_ROOT / ".harness"
    ext_runtime.mkdir(exist_ok=True)

    runtime_db_override = os.environ.get("HARNESS_RUNTIME_DB", stored.get("runtime_db", ""))
    runtime_db_path = Path(runtime_db_override) if runtime_db_override else (ext_runtime / "jarvis.sqlite")

    cfg.update(
        PROJECT_ROOT=workspace,
        EXTENSION_ROOT=PROJECT_ROOT,
        TOOLS_REGISTRY_DIR=TOOLS_REGISTRY_DIR,
        PLUGINS_DIR=PLUGINS_DIR,
        STATE_FILE=runtime / "state.json",
        LOG_FILE=runtime / "harness.log",
        CHECKPOINT_DB=runtime / "checkpoints.sqlite",
        RUNTIME_DB=runtime_db_path,
        DAEMON_DIR=ext_runtime / "daemon",
    )
    return cfg
