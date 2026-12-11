# Troubleshooting

- **LLM endpoint unreachable / 404 / timeout**: Run `harness doctor` to inspect endpoint health and latency. Configure `fallback_providers` in `harness.config.json` or resume interrupted runs via `harness resume --thread-id <id>`.
- **AT-SPI missing (`No module named 'gi'`)**: Recreate `.venv` with `--system-site-packages` after installing `sudo apt install at-spi2-core gir1.2-atspi-2.0 python3-gi`.
- **Wayland screenshot/key fallback denied**: Wayland sessions restrict synthetic X11 `xdotool` input and `ImageGrab`. Install `grim` for Wayland screenshots or use native AT-SPI actions (`click`, `type`, `select`, `toggle`).
- **x86-64 `github-mcp-server` on ARM64**: Remove or mark `"disabled": true` for `github` in `.mcp.json` on Raspberry Pi ARM64 if using the bundled x86-64 binary.
- **Stale daemon PID file after hard crash**: `JarvisDaemon.acquire_single_instance()` checks `os.kill(pid, 0)` and recovers stale PID files automatically; `boot_recover()` re-queues expired task leases.
