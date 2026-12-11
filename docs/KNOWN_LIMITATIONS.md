# Known Limitations & Pending Verifications

1. **Physical Raspberry Pi 4 ARM64 hardware not attached**: All implementation and tests were executed on `x86_64` Ubuntu 24.04 (WSL2). Native `aarch64` boot, thermal throttling behavior under physical Pi load, and physical Pi idle RAM/CPU remain unmeasured (`null` in `reports/performance_results.json`).
2. **Linux AT-SPI (`python3-gi` / `gir1.2-atspi-2.0`) & `xdotool` not installed in current container**: `tests/test_desktop_linux.py` and desktop benchmarks validate `LinuxDesktop` against mocked AT-SPI objects and mocked `xdotool`; real GTK/Qt desktop app validation on an Ubuntu X11/Wayland desktop is pending.
3. **Wayland synthetic input**: On Wayland without `ydotool`/portal remote-desktop integration, `key` and `click_xy` raise explicit X11 capability errors; native AT-SPI actions remain supported.
4. **Live Windows UIA execution**: Windows backend (`desktop_win32.py`, `desktop_uia.ps1`) is preserved and unit-tested via `tests/test_desktop.py`, not live-tested on a Windows host in this session.
5. **Bundled `bin/github-mcp-server`**: Existing binary is x86-64 Linux ELF and will not execute natively on ARM64 without replacing it with an ARM64 build.
6. **Voice hardware & sustained 24h/72h soak tests**: Voice pipeline was verified with `EnergyVAD`, `WakeWordDetector`, and mocked STT/TTS over real WAV PCM16 bytes; physical microphone/speaker and 24h/72h soak tests are pending.
7. **Live Cloud LLM coverage**: Live cloud endpoint (`Inkling-2-Mini-UD-Q4_K_XL.gguf`) passed health check and a live multi-step tool-use smoke test (`write_file` + `read_file`), while the 53-case deterministic benchmark suite used a local scripted OpenAI-compatible SSE server for repeatability.
