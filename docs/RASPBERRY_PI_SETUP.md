# Raspberry Pi ARM64 Setup & Deployment

## Prerequisites

Target platform: **Ubuntu Server or Ubuntu Desktop 24.04 ARM64 (`aarch64`)** on Raspberry Pi 4 (2 GB, 4 GB, or 8 GB).

## Automated Installation

```bash
# Headless server install
./scripts/install_pi_arm64.sh pi4

# With Linux AT-SPI desktop, Playwright/Chromium, and voice tools
INSTALL_DESKTOP=1 INSTALL_BROWSER=1 INSTALL_VOICE=1 ./scripts/install_pi_arm64.sh pi4
```

## Deployment Profiles

| Profile | Target RAM | `max_concurrent_tasks` | `max_concurrent_agents` | `browser_idle_close_seconds` | `artifact_quota_mb` |
|---|---|---|---|---|---|
| `pi2` | 2 GB Pi (headless) | 1 | 1 | 30 s | 128 MB |
| `pi4` | 4 GB Pi (lightweight GUI) | 2 | 2 | 90 s | 256 MB |
| `pi8` | 8 GB Pi (multitasking) | 4 | 4 | 180 s | 512 MB |
| `desktop` | Workstation | 4 | 4 | 300 s | 1024 MB |

Profiles are in `deploy/profiles/*.json` and auto-selected when `"deployment_profile": "auto"`.

## Systemd User Service

`scripts/install_pi_arm64.sh` installs `deploy/systemd/jarvis-daemon.service` and `deploy/systemd/jarvis-desktop.service` into `~/.config/systemd/user/`:

```bash
systemctl --user enable --now jarvis-daemon.service
systemctl --user status jarvis-daemon.service
journalctl --user -u jarvis-daemon.service -f
```

For headless 24/7 operation after logout on Ubuntu:

```bash
sudo loginctl enable-linger "$USER"
```

## ARM64 Binary Note

The repository's optional `bin/github-mcp-server` binary is an x86-64 static Go executable (`ELF 64-bit x86-64`). On ARM64, disable or replace the `github` entry in `.mcp.json` with an ARM64 binary or remote MCP server; `MCPManager` isolates individual server failures so the rest of the runtime starts normally.

## Upgrade & Rollback

- Code updates via `SelfImprover` (`harness/self_improve.py`) stage a full copy, run `pytest tests`, save a `.rollback` backup in `.harness/upgrades/<id>/`, and support `rollback(upgrade_id)`.
- Database backup: copy `.harness/jarvis.sqlite` (and `.harness/checkpoints.sqlite`) while daemon is stopped or via `sqlite3 .backup`.
