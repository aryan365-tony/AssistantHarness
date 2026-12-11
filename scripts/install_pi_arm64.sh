#!/usr/bin/env bash
# Native Ubuntu ARM64 (Raspberry Pi 4) deployment script for JARVIS v0.3.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"

PROFILE="${1:-auto}"
INSTALL_DESKTOP="${INSTALL_DESKTOP:-0}"
INSTALL_BROWSER="${INSTALL_BROWSER:-0}"

ARCH="$(uname -m)"
echo "=== JARVIS v0.3 Ubuntu Deployment ==="
echo "Repo: $REPO_DIR | Arch: $ARCH | Profile: $PROFILE"

if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update
  sudo apt-get install -y python3 python3-venv python3-pip git sqlite3 curl tmux
  if [ "$INSTALL_DESKTOP" = "1" ]; then
    sudo apt-get install -y at-spi2-core gir1.2-atspi-2.0 python3-gi xdotool xclip tesseract-ocr
  fi
  if [ "$INSTALL_BROWSER" = "1" ]; then
    sudo apt-get install -y chromium-browser || sudo apt-get install -y chromium || true
  fi
fi

/usr/bin/python3 -m venv --system-site-packages .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -e .

if [ "$INSTALL_DESKTOP" = "1" ]; then
  ./.venv/bin/pip install -e ".[desktop,vision]"
fi
if [ "$INSTALL_BROWSER" = "1" ]; then
  ./.venv/bin/pip install -e ".[browser]"
fi

if [ ! -f harness.config.json ] && [ -f harness.config.example.json ]; then
  cp harness.config.example.json harness.config.json
fi

# ARM64 compatibility guard for bundled x86-64 github-mcp-server binary
if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
  if [ -f bin/github-mcp-server ] && file bin/github-mcp-server | grep -q "x86-64"; then
    echo "NOTE: bin/github-mcp-server is x86-64 and cannot execute natively on $ARCH."
    if [ -f .mcp.json ]; then
      ./.venv/bin/python -c "
import json
from pathlib import Path
p = Path('.mcp.json')
data = json.loads(p.read_text())
if 'mcpServers' in data and 'github' in data['mcpServers']:
    data['mcpServers']['github']['disabled'] = True
    p.write_text(json.dumps(data, indent=2))
    print('Disabled incompatible x86-64 github MCP entry in .mcp.json')
"
    fi
  fi
fi

echo "=== Running diagnostics ==="
HARNESS_PROFILE="$PROFILE" ./.venv/bin/harness doctor || true

if command -v systemctl >/dev/null 2>&1; then
  SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
  mkdir -p "$SYSTEMD_USER_DIR"
  sed "s|__REPO_DIR__|$REPO_DIR|g" deploy/systemd/jarvis-daemon.service > "$SYSTEMD_USER_DIR/jarvis-daemon.service"
  sed "s|__REPO_DIR__|$REPO_DIR|g" deploy/systemd/jarvis-desktop.service > "$SYSTEMD_USER_DIR/jarvis-desktop.service"
  systemctl --user daemon-reload || true
  echo "Systemd user units installed in $SYSTEMD_USER_DIR"
  echo "Enable daemon:         systemctl --user enable --now jarvis-daemon.service"
  echo "Enable desktop worker: systemctl --user enable --now jarvis-desktop.service"
fi

echo "=== Done ==="
