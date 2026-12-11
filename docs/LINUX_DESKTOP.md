# Linux Desktop & Browser Computer Use

## Hierarchical Strategy

1. **Filesystem / Terminal (`read_file`, `write_file`, `terminal`)** — file creation, packages, services.
2. **Playwright Browser (`browser_*`)** — structured web navigation, DOM inspection, forms, tabs, uploads/downloads.
3. **AT-SPI Accessibility Tree (`desktop_observe`, `desktop_act`, `desktop_wait`)** — native desktop GUI controls on X11 and Wayland.
4. **Visual & OCR Fallback (`desktop_screenshot`, `click_xy`)** — annotated bounding-box screenshots, screen-change hash deduplication, and `pytesseract` OCR when the tree lacks custom-drawn targets.

## Environment Detection (`detect_display_environment()`)

- **X11 (`DISPLAY` set, no `WAYLAND_DISPLAY`)**: Full AT-SPI tree + `xdotool` keyboard/pointer fallback + Pillow `ImageGrab` window screenshots.
- **Wayland (`WAYLAND_DISPLAY` set)**: Native AT-SPI actions (`click`, `type` via `EditableText`, `select`, `toggle`, `expand`, `collapse`, `focus`, `scroll_into_view`). Screenshots use `grim` when installed and permitted by the compositor; without `grim` or X11, screenshot/pointer fallback raises an explicit error rather than pretending to work.
- **Headless**: Daemon and Playwright Chromium run normally; desktop tools report missing AT-SPI bus cleanly without crashing the daemon.

## Browser Subsystem (`harness/tools/browser.py`)

- Uses `launch_persistent_context` under `.harness/browser/profile`.
- Automatically discovers `/usr/bin/chromium`, `/usr/bin/chromium-browser`, `google-chrome`, or `HARNESS_CHROMIUM_BIN` before falling back to Playwright's downloaded Chromium.
- Enforces `browser_idle_close_seconds` via `ResourceManager`/`JarvisDaemon` ticks so Chromium does not stay resident indefinitely on a 2–4 GB Raspberry Pi.
