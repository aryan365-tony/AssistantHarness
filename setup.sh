#!/usr/bin/env bash
# One-shot setup: create a venv (with system-site-packages on Linux for AT-SPI/PyGObject) and install JARVIS.
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
VENV_FLAGS=""
if [ "$(uname -s)" = "Linux" ]; then
  VENV_FLAGS="--system-site-packages"
fi

"$PYTHON" -m venv $VENV_FLAGS .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -e .

echo
echo "Setup complete. Next steps:"
echo "  1. Edit harness.config.json (or set HARNESS_LLM_MODEL / HARNESS_LLM_BASE_URL)"
echo "  2. Run diagnostics: ./.venv/bin/harness doctor"
echo "  3. Start chat:      ./.venv/bin/harness chat"
echo "  4. Start daemon:    ./.venv/bin/harness daemon start --web"
