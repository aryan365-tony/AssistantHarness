#!/usr/bin/env bash
# One-shot setup: create a venv and install the harness.
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
"$PYTHON" -m venv .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -e .

echo
echo "Setup complete. Next steps:"
echo "  1. Edit harness.config.json (or set HARNESS_LLM_MODEL / HARNESS_LLM_BASE_URL)"
echo "  2. Start chat: ./.venv/bin/harness"
