"""Harness configuration."""
from __future__ import annotations
import os, json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HARNESS_DIR = PROJECT_ROOT / ".harness"
TOOLS_REGISTRY_DIR = PROJECT_ROOT / "tools_registry"
PLUGINS_DIR = PROJECT_ROOT / "plugins"
STATE_FILE = HARNESS_DIR / "state.json"
LOG_FILE = HARNESS_DIR / "harness.log"
CHECKPOINT_DB = HARNESS_DIR / "checkpoints.sqlite"

DEFAULT_BASE_URL = "http://127.0.0.1:8000/v1"
DEFAULT_MODEL = "local-model"

EFFORT_LEVELS = ("server", "minimal", "low", "medium", "high")

class Config(dict):
    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k)
    def __setattr__(self, k, v):
        self[k] = v

def load_config() -> Config:
    # Installation owns provider settings and extensions. The current directory
    # owns the code, command working directory, and recoverable sessions.
    workspace = Path.cwd().resolve()
    settings = {
        "base_url": ("LLM_BASE_URL", DEFAULT_BASE_URL),
        "model": ("LLM_MODEL", DEFAULT_MODEL),
        "api_key": ("LLM_API_KEY", "not-needed"),
        "max_steps": ("MAX_STEPS", 80),
        "sub_agent_max_steps": ("SUB_AGENT_MAX_STEPS", 30),
        "terminal_timeout": ("TERMINAL_TIMEOUT", 600),
        "max_tool_output_chars": ("MAX_TOOL_OUTPUT", 20000),
        "context_budget_chars": ("CONTEXT_BUDGET", 70000),
        "max_tokens": ("MAX_TOKENS", 8192),
        "thinking_budget": ("THINKING_BUDGET", 256),
        "reasoning_effort": ("REASONING_EFFORT", "server"),
        "temperature": ("TEMPERATURE", 0.7),
        "show_reasoning": ("SHOW_REASONING", False),
        "stream_reasoning": ("STREAM_REASONING", True),
    }
    path = PROJECT_ROOT / "harness.config.json"
    stored = json.loads(path.read_text()) if path.exists() else {}
    cfg = Config()
    for key, (suffix, default) in settings.items():
        raw = os.environ.get("HARNESS_" + suffix, stored.get(key, default))
        if isinstance(default, bool):
            cfg[key] = str(raw).lower() in {"true", "1", "yes", "on"}
        else:
            cfg[key] = type(default)(raw)
        if key == "thinking_budget" and cfg[key] == 0:
            continue
        if type(default) is int and cfg[key] <= 0:
            raise ValueError(f"{key} must be positive")
    if cfg.reasoning_effort not in EFFORT_LEVELS:
        raise ValueError("Invalid reasoning_effort: " + cfg.reasoning_effort)
    runtime = workspace / ".harness"
    runtime.mkdir(exist_ok=True)
    cfg.update(PROJECT_ROOT=workspace, EXTENSION_ROOT=PROJECT_ROOT,
               TOOLS_REGISTRY_DIR=TOOLS_REGISTRY_DIR, PLUGINS_DIR=PLUGINS_DIR,
               STATE_FILE=runtime / "state.json", LOG_FILE=runtime / "harness.log",
               CHECKPOINT_DB=runtime / "checkpoints.sqlite")
    return cfg
