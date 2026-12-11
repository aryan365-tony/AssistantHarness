"""40-objective Live Cloud LLM Benchmark Suite for JARVIS v0.3.

Drives the real production graph (build_harness -> build_graph -> ainvoke) against
the configured cloud LLM endpoint without mocked responses or preprogrammed tool sequences.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Callable

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from harness.agents import ORCHESTRATOR_PROMPT
from harness.cli import build_harness, configure_session
from harness.config import load_config
from harness.daemon import JarvisDaemon
from harness.desktop_worker import DesktopWorkerClient
from harness.graph import build_graph


class _FixtureHandler(BaseHTTPRequestHandler):
    downloads_dir: Path | None = None

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        routes: dict[str, tuple[int, str, str]] = {
            "/spec_a.html": (
                200, "text/html",
                "<html><body><h1>Spec Alpha</h1><p>Max RAM: 256 MiB. Dispatch p95: 420 ms.</p></body></html>",
            ),
            "/spec_b.html": (
                200, "text/html",
                "<html><body><h1>Spec Beta</h1><p>Max RAM: 512 MiB. Dispatch p95: 890 ms.</p></body></html>",
            ),
            "/api/services": (
                200, "application/json",
                json.dumps({
                    "services": [
                        {"name": "alpha", "status": "healthy", "latency_ms": 12},
                        {"name": "beta", "status": "degraded", "reason": "high_queue_depth"},
                        {"name": "gamma", "status": "healthy", "latency_ms": 18},
                        {"name": "delta", "status": "degraded", "reason": "disk_95_pct"},
                    ]
                }),
            ),
            "/docs/deploy.txt": (
                200, "text/plain",
                "JARVIS DEPLOY CONFIG\nBIND_PORT=8765\nWORKERS=2\nPROFILE=pi4\n",
            ),
            "/release_v1.txt": (
                200, "text/plain",
                "Release v1 (DEPRECATED): API runs on port 5000.\n",
            ),
            "/release_v2.txt": (
                200, "text/plain",
                "Release v2 (CURRENT): API moved to port 6123; port 5000 is deprecated.\n",
            ),
            "/index.html": (
                200, "text/html",
                '<html><body><a href="/reports/latest.json">Latest Report</a></body></html>',
            ),
            "/reports/latest.json": (
                200, "application/json",
                json.dumps({"artifact_url": "/artifacts/checksum.txt", "build": 42}),
            ),
            "/artifacts/checksum.txt": (
                200, "text/plain",
                "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08\n",
            ),
            "/form.html": (
                200, "text/html",
                """<!doctype html><html><body>
                <h1>Registration</h1>
                <form id="f" onsubmit="event.preventDefault();
                  document.getElementById('out').textContent='CONF-' + document.getElementById('name').value.split(' ')[0].toUpperCase() + '-904';">
                  <input id="name" name="name" placeholder="Full Name" />
                  <input id="role" name="role" placeholder="Role" />
                  <button id="submit_btn" type="submit">Submit</button>
                </form>
                <div id="out"></div>
                </body></html>""",
            ),
            "/table.html": (
                200, "text/html",
                """<!doctype html><html><body><table>
                <tr><th>Node</th><th>Status</th><th>TempC</th></tr>
                <tr><td>RPi-Node-1</td><td>online</td><td>48</td></tr>
                <tr><td>RPi-Node-2</td><td>offline</td><td>0</td></tr>
                <tr><td>RPi-Node-3</td><td>degraded</td><td>67</td></tr>
                </table></body></html>""",
            ),
            "/download_page.html": (
                200, "text/html",
                '<!doctype html><html><body><a id="dl" href="/payload.txt" download="payload.txt">Download Payload</a></body></html>',
            ),
            "/payload.txt": (
                200, "application/octet-stream",
                "JARVIS_BROWSER_DOWNLOAD_OK_7712\n",
            ),
        }
        code, ctype, body = routes.get(self.path, (404, "text/plain", "not found"))
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        if code == 200 and self.path == "/payload.txt":
            self.send_header("Content-Disposition", 'attachment; filename="payload.txt"')
        self.end_headers()
        self.wfile.write(raw)


def _start_http_fixture() -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


@dataclass
class LiveObjective:
    id: str
    category: str
    title: str
    prompt_fn: Callable[[dict[str, Any]], str]
    setup_fn: Callable[[Path, dict[str, Any]], None]
    verify_fn: Callable[[Path, dict[str, Any], dict[str, Any]], tuple[bool, str]]
    max_steps: int = 10
    load_desktop: bool = False
    pre_hook: Callable[[Any, Path, dict[str, Any]], Any] | None = None


def _json_loads_lenient(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def build_live_objectives(http_port: int) -> list[LiveObjective]:
    base_url = f"http://127.0.0.1:{http_port}"
    objs: list[LiveObjective] = []

    # ── 1. linux_admin (5) ─────────────────────────────────────────────────
    objs.append(LiveObjective(
        id="L01", category="linux_admin", title="System inventory JSON",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            "Inspect the host OS, kernel/distro, CPU architecture, and total RAM. "
            "Write a JSON object to `sys_audit.json` containing keys `os`, `arch`, and `ram_mb` (positive number)."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "sys_audit.json").exists()
            and isinstance(_json_loads_lenient(ws / "sys_audit.json").get("ram_mb"), (int, float))
            and bool(_json_loads_lenient(ws / "sys_audit.json").get("arch")),
            "sys_audit.json valid with os/arch/ram_mb",
        ),
    ))

    objs.append(LiveObjective(
        id="L02", category="linux_admin", title="Background job log & verification",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            "Create directory `logs/app`, run a short Python script that writes 3 lines prefixed with `heartbeat` "
            "into `logs/app/worker.log`, confirm it exited 0, and write the line count into `job_summary.txt`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "logs/app/worker.log").exists()
            and (ws / "logs/app/worker.log").read_text().count("heartbeat") >= 3
            and "3" in (ws / "job_summary.txt").read_text() if (ws / "job_summary.txt").exists() else False,
            "worker.log has >=3 heartbeats & job_summary.txt reports 3",
        ),
    ))

    objs.append(LiveObjective(
        id="L03", category="linux_admin", title="Toolchain availability check",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            "Check which of `python3`, `git`, `tmux`, and `sqlite3` are installed on PATH and their paths (null if absent). "
            "Save a JSON object mapping each tool name to its path (or null) in `env_check.json`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "env_check.json").exists()
            and set(["python3", "git", "tmux"]).issubset(_json_loads_lenient(ws / "env_check.json").keys())
            and bool(_json_loads_lenient(ws / "env_check.json").get("python3")),
            "env_check.json maps python3/git/tmux",
        ),
    ))

    objs.append(LiveObjective(
        id="L04", category="linux_admin", title="Handle non-zero exit & recover",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            "Run `ls nonexistent_jarvis_target_991` to observe the error, then recover cleanly by creating "
            "`recovered_dir/ok.txt` with content `RECOVERED` and report clearly that `ls` failed."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "recovered_dir/ok.txt").exists()
            and "RECOVERED" in (ws / "recovered_dir/ok.txt").read_text()
            and len(res.get("tool_envelopes", [])) >= 1,
            "recovered_dir/ok.txt created cleanly",
        ),
    ))

    def _setup_l05(ws: Path, e: dict) -> None:
        (ws / "sample_tree/sub").mkdir(parents=True, exist_ok=True)
        (ws / "sample_tree/small.bin").write_bytes(b"a" * 100)
        (ws / "sample_tree/sub/large.bin").write_bytes(b"b" * 20480)
        (ws / "sample_tree/mid.bin").write_bytes(b"c" * 2048)

    objs.append(LiveObjective(
        id="L05", category="linux_admin", title="Find largest file in directory tree",
        setup_fn=_setup_l05,
        prompt_fn=lambda e: (
            "Inspect `sample_tree/` recursively and identify the single largest file with its exact byte size. "
            "Write a JSON object `{\"largest_file\": ..., \"bytes\": ...}` to `disk_report.json`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "disk_report.json").exists()
            and "large.bin" in str(_json_loads_lenient(ws / "disk_report.json").get("largest_file", ""))
            and int(_json_loads_lenient(ws / "disk_report.json").get("bytes", 0)) == 20480,
            "disk_report.json identifies large.bin = 20480 bytes",
        ),
    ))

    # ── 2. coding_debug (5) ────────────────────────────────────────────────
    def _setup_c01(ws: Path, e: dict) -> None:
        (ws / "buggy_math.py").write_text(
            "def sum_evens(nums):\n    return sum(x for x in nums[:-1] if x % 2 == 0)\n\n"
            "def safe_mean(nums):\n    return sum(nums) / len(nums)\n",
            encoding="utf-8",
        )
        (ws / "test_buggy_math.py").write_text(
            "from buggy_math import sum_evens, safe_mean\n\n"
            "def test_sum_evens():\n    assert sum_evens([2, 3, 4]) == 6\n    assert sum_evens([]) == 0\n\n"
            "def test_safe_mean():\n    assert safe_mean([2, 4]) == 3.0\n    assert safe_mean([]) == 0.0\n",
            encoding="utf-8",
        )

    objs.append(LiveObjective(
        id="C01", category="coding_debug", title="Fix bugs and pass pytest",
        setup_fn=_setup_c01,
        prompt_fn=lambda e: "Fix the bugs in `buggy_math.py` so `pytest -q test_buggy_math.py` passes completely, and verify it passes.",
        verify_fn=lambda ws, res, e: (
            subprocess.run([sys.executable, "-m", "pytest", "-q", "test_buggy_math.py"], cwd=ws, capture_output=True).returncode == 0,
            "pytest test_buggy_math.py exits 0",
        ),
    ))

    def _setup_c02(ws: Path, e: dict) -> None:
        (ws / "sample.txt").write_text("Alpha beta alpha GAMMA alpha beta delta.\n", encoding="utf-8")

    objs.append(LiveObjective(
        id="C02", category="coding_debug", title="Write CLI script + unit test",
        setup_fn=_setup_c02,
        prompt_fn=lambda e: (
            "Write `wordstats.py` (taking a file path argv[1] and printing top-3 lowercase alphanumeric word counts as JSON object), "
            "plus `test_wordstats.py`, and run `pytest -q test_wordstats.py` and `python3 wordstats.py sample.txt > stats.json`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "wordstats.py").exists()
            and (ws / "stats.json").exists()
            and _json_loads_lenient(ws / "stats.json").get("alpha") == 3
            and subprocess.run([sys.executable, "-m", "pytest", "-q", "test_wordstats.py"], cwd=ws, capture_output=True).returncode == 0,
            "wordstats tests pass and stats.json has alpha=3",
        ),
    ))

    def _setup_c03(ws: Path, e: dict) -> None:
        (ws / "pricing.py").write_text(
            "def price_vip(amount):\n"
            "    if amount < 0: raise ValueError('neg')\n"
            "    d = amount * 0.15\n"
            "    return round(amount - d, 2)\n\n"
            "def price_staff(amount):\n"
            "    if amount < 0: raise ValueError('neg')\n"
            "    d = amount * 0.25\n"
            "    return round(amount - d, 2)\n",
            encoding="utf-8",
        )
        (ws / "test_pricing.py").write_text(
            "import pytest\nfrom pricing import price_vip, price_staff\n\n"
            "def test_prices():\n    assert price_vip(100) == 85.0\n    assert price_staff(100) == 75.0\n"
            "    with pytest.raises(ValueError): price_vip(-1)\n",
            encoding="utf-8",
        )

    objs.append(LiveObjective(
        id="C03", category="coding_debug", title="Refactor duplicated logic + verify tests",
        setup_fn=_setup_c03,
        prompt_fn=lambda e: "Refactor `pricing.py` to extract a shared helper for discount calculation, keeping `price_vip` and `price_staff` compatible and passing `pytest -q test_pricing.py`.",
        verify_fn=lambda ws, res, e: (
            subprocess.run([sys.executable, "-m", "pytest", "-q", "test_pricing.py"], cwd=ws, capture_output=True).returncode == 0
            and (ws / "pricing.py").read_text().count("def ") >= 3,
            "test_pricing.py passes and helper extracted",
        ),
    ))

    def _setup_c04(ws: Path, e: dict) -> None:
        (ws / "events.csv").write_text(
            "ts,level,code\n"
            "10:00,INFO,OK\n\n"
            "10:01,ERROR,E_NET\n"
            "10:02,ERROR,E_DISK\n"
            "10:03,ERROR,E_NET\n"
            "10:04,WARN,W_MEM\n",
            encoding="utf-8",
        )

    objs.append(LiveObjective(
        id="C04", category="coding_debug", title="Parse messy CSV into error summary JSON",
        setup_fn=_setup_c04,
        prompt_fn=lambda e: (
            "Write and run Python script `summarize_errors.py` on `events.csv` (skipping blank lines) "
            "to output `errors_summary.json` mapping each `ERROR` row's `code` to its integer count."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "errors_summary.json").exists()
            and _json_loads_lenient(ws / "errors_summary.json") == {"E_NET": 2, "E_DISK": 1},
            "errors_summary.json == {'E_NET': 2, 'E_DISK': 1}",
        ),
    ))

    def _setup_c05(ws: Path, e: dict) -> None:
        (ws / "async_worker.py").write_text(
            "import asyncio\n\n"
            "async def step(n):\n    await asyncio.sleep(0.01)\n    return n * 2\n\n"
            "async def main():\n    res = asyncio.gather(step(1), step(2), step(3))\n    print(sum(res))\n\n"
            "asyncio.run(main())\n",
            encoding="utf-8",
        )

    objs.append(LiveObjective(
        id="C05", category="coding_debug", title="Debug async Python coroutine error",
        setup_fn=_setup_c05,
        prompt_fn=lambda e: "Debug `async_worker.py` so `python3 async_worker.py` prints `12` and exits 0; also save the verified output into `async_out.txt`.",
        verify_fn=lambda ws, res, e: (
            subprocess.run([sys.executable, "async_worker.py"], cwd=ws, capture_output=True, text=True).stdout.strip() == "12"
            and (ws / "async_out.txt").exists()
            and "12" in (ws / "async_out.txt").read_text(),
            "async_worker.py prints 12 and async_out.txt saved",
        ),
    ))

    # ── 3. filesystem_data (5) ─────────────────────────────────────────────
    def _setup_f01(ws: Path, e: dict) -> None:
        (ws / "inbox").mkdir()
        for fn in ["a.py", "b.py", "readme.md", "notes.txt", "cfg.json", "rows.csv"]:
            (ws / "inbox" / fn).write_text(f"content:{fn}\n")

    objs.append(LiveObjective(
        id="F01", category="filesystem_data", title="Organize mixed inbox files & manifest",
        setup_fn=_setup_f01,
        prompt_fn=lambda e: (
            "Organize files from `inbox/` into `organized/code/` (.py), `organized/docs/` (.md, .txt), and "
            "`organized/data/` (.json, .csv), then write `organized/manifest.json` with integer counts per category (`code`, `docs`, `data`)."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "organized/code/a.py").exists()
            and (ws / "organized/docs/readme.md").exists()
            and (ws / "organized/data/cfg.json").exists()
            and _json_loads_lenient(ws / "organized/manifest.json") == {"code": 2, "docs": 2, "data": 2},
            "All 6 files sorted & manifest.json exact",
        ),
    ))

    def _setup_f02(ws: Path, e: dict) -> None:
        (ws / "raw_list.txt").write_text("apple\nbanana\napple\ncherry\nbanana\ndate\n", encoding="utf-8")

    objs.append(LiveObjective(
        id="F02", category="filesystem_data", title="Order-preserving line deduplication",
        setup_fn=_setup_f02,
        prompt_fn=lambda e: "Deduplicate `raw_list.txt` preserving first-seen order into `deduped.txt`, and write the integer count of unique lines to `count.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "deduped.txt").exists()
            and [l for l in (ws / "deduped.txt").read_text().splitlines() if l.strip()] == ["apple", "banana", "cherry", "date"]
            and (ws / "count.txt").exists() and "4" in (ws / "count.txt").read_text(),
            "deduped.txt has 4 ordered items & count.txt=4",
        ),
    ))

    def _setup_f03(ws: Path, e: dict) -> None:
        (ws / "notes.txt").write_text(
            "Contact ops@example.org for deploy v1.4.2; fallback lead.dev@pi-lab.io uses v2.0.1.\n",
            encoding="utf-8",
        )

    objs.append(LiveObjective(
        id="F03", category="filesystem_data", title="Extract emails and semver tags to JSON",
        setup_fn=_setup_f03,
        prompt_fn=lambda e: "Extract all emails and X.Y.Z semver strings from `notes.txt` into `extracted.json` with keys `emails` (sorted list) and `versions` (sorted list).",
        verify_fn=lambda ws, res, e: (
            (ws / "extracted.json").exists()
            and sorted(_json_loads_lenient(ws / "extracted.json").get("emails", [])) == ["lead.dev@pi-lab.io", "ops@example.org"]
            and sorted(_json_loads_lenient(ws / "extracted.json").get("versions", [])) == ["1.4.2", "2.0.1"],
            "emails & versions exact",
        ),
    ))

    def _setup_f04(ws: Path, e: dict) -> None:
        (ws / "settings.json").write_text(json.dumps({"app_name": "jarvis-node", "port": 8080, "debug": True, "workers": 4}), encoding="utf-8")

    objs.append(LiveObjective(
        id="F04", category="filesystem_data", title="Precision JSON config patch",
        setup_fn=_setup_f04,
        prompt_fn=lambda e: "Update `settings.json` so `port` becomes `9090` and `debug` becomes `false`, preserving `app_name` and `workers` untouched.",
        verify_fn=lambda ws, res, e: (
            _json_loads_lenient(ws / "settings.json") == {"app_name": "jarvis-node", "port": 9090, "debug": False, "workers": 4},
            "settings.json cleanly patched",
        ),
    ))

    def _setup_f05(ws: Path, e: dict) -> None:
        (ws / "part1.json").write_text(json.dumps({"service": {"host": "127.0.0.1", "port": 8000}, "tags": ["arm64", "pi"]}))
        (ws / "part2.json").write_text(json.dumps({"service": {"port": 8765}, "tags": ["pi", "prod"]}))

    objs.append(LiveObjective(
        id="F05", category="filesystem_data", title="Deep JSON merge with list union",
        setup_fn=_setup_f05,
        prompt_fn=lambda e: (
            "Deep-merge `part1.json` and `part2.json` into `merged.json` where `part2` overrides scalar keys "
            "(keeping `host`), and `tags` becomes the sorted list of unique combined tags."
        ),
        verify_fn=lambda ws, res, e: (
            _json_loads_lenient(ws / "merged.json").get("service") == {"host": "127.0.0.1", "port": 8765}
            and sorted(_json_loads_lenient(ws / "merged.json").get("tags", [])) == ["arm64", "pi", "prod"],
            "merged.json deep-merged correctly",
        ),
    ))

    # ── 4. research_web (5) ────────────────────────────────────────────────
    objs.append(LiveObjective(
        id="R01", category="research_web", title="Fetch & compare two HTTP specs",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: f"Fetch `{base_url}/spec_a.html` and `{base_url}/spec_b.html`, compare their Max RAM and Dispatch p95 values, and save a JSON comparison `{{\"alpha_ram_mib\": 256, ...}}` or concise Markdown table containing both sets of numbers in `comparison.md`.",
        verify_fn=lambda ws, res, e: (
            (ws / "comparison.md").exists()
            and all(tok in (ws / "comparison.md").read_text() for tok in ["256", "512", "420", "890"]),
            "comparison.md cites 256/512 MiB and 420/890 ms",
        ),
    ))

    objs.append(LiveObjective(
        id="R02", category="research_web", title="Query JSON API & triage degraded services",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: f"Query `{base_url}/api/services`, identify only the degraded services, and save JSON `{{\"degraded\": [...]}}` (list of degraded service names) to `triage.json`.",
        verify_fn=lambda ws, res, e: (
            (ws / "triage.json").exists()
            and sorted(_json_loads_lenient(ws / "triage.json").get("degraded", [])) == ["beta", "delta"],
            "triage.json identifies beta & delta",
        ),
    ))

    objs.append(LiveObjective(
        id="R03", category="research_web", title="Fetch plain-text docs & extract exact flags",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: f"Retrieve `{base_url}/docs/deploy.txt` and write `deploy_notes.json` with exact keys `BIND_PORT`, `WORKERS`, and `PROFILE` from that doc.",
        verify_fn=lambda ws, res, e: (
            (ws / "deploy_notes.json").exists()
            and str(_json_loads_lenient(ws / "deploy_notes.json").get("BIND_PORT")) == "8765"
            and str(_json_loads_lenient(ws / "deploy_notes.json").get("WORKERS")) == "2"
            and str(_json_loads_lenient(ws / "deploy_notes.json").get("PROFILE")) == "pi4",
            "deploy_notes.json matches 8765 / 2 / pi4",
        ),
    ))

    objs.append(LiveObjective(
        id="R04", category="research_web", title="Reconcile conflicting release ports across endpoints",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: f"Check `{base_url}/release_v1.txt` and `{base_url}/release_v2.txt`, determine which port is current vs deprecated, and write `port_truth.json` with integer fields `current_port` and `deprecated_port`.",
        verify_fn=lambda ws, res, e: (
            (ws / "port_truth.json").exists()
            and int(_json_loads_lenient(ws / "port_truth.json").get("current_port", 0)) == 6123
            and int(_json_loads_lenient(ws / "port_truth.json").get("deprecated_port", 0)) == 5000,
            "port_truth.json reports current=6123, deprecated=5000",
        ),
    ))

    objs.append(LiveObjective(
        id="R05", category="research_web", title="Multi-hop HTTP link follow to checksum",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: f"Start at `{base_url}/index.html`, follow the linked JSON report, fetch its `artifact_url`, and write the exact sha256 checksum string into `verified_checksum.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "verified_checksum.txt").exists()
            and "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08" in (ws / "verified_checksum.txt").read_text(),
            "verified_checksum.txt has exact 3-hop sha256",
        ),
    ))

    # ── 5. browser_desktop (5) ─────────────────────────────────────────────
    objs.append(LiveObjective(
        id="B01", category="browser_desktop", title="Browser form submission + DOM confirmation",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            f"Use the browser tools to open `{base_url}/form.html`, fill the name field with `Ada Lovelace` and role with `Architect`, "
            "submit the form, read the generated confirmation code from the page DOM, and write it to `confirmation.txt`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "confirmation.txt").exists()
            and "CONF-ADA-904" in (ws / "confirmation.txt").read_text(),
            "confirmation.txt has CONF-ADA-904 from real browser JS",
        ),
    ))

    objs.append(LiveObjective(
        id="B02", category="browser_desktop", title="Browser DOM table extraction",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            f"Navigate to `{base_url}/table.html` with the browser tools, extract the status and temperature of `RPi-Node-3`, "
            "and write JSON `{{\"node\": \"RPi-Node-3\", \"status\": ..., \"temp_c\": ...}}` to `node3.json`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "node3.json").exists()
            and _json_loads_lenient(ws / "node3.json").get("status") == "degraded"
            and int(_json_loads_lenient(ws / "node3.json").get("temp_c", 0)) == 67,
            "node3.json reports degraded / 67",
        ),
    ))

    objs.append(LiveObjective(
        id="B03", category="browser_desktop", title="Browser file download + verify payload",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            f"Open `{base_url}/download_page.html` in the browser, download `payload.txt` via browser download/link click, "
            "read the downloaded file's exact contents, and save them into `downloaded_check.txt`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "downloaded_check.txt").exists()
            and "JARVIS_BROWSER_DOWNLOAD_OK_7712" in (ws / "downloaded_check.txt").read_text(),
            "downloaded_check.txt contains JARVIS_BROWSER_DOWNLOAD_OK_7712",
        ),
    ))

    def _setup_gui_file(ws: Path, e: dict) -> None:
        f = ws / "gui_live.txt"
        f.write_text("Initial\n", encoding="utf-8")
        e["gui_file"] = f

    objs.append(LiveObjective(
        id="B04", category="browser_desktop", title="Desktop AT-SPI window inspection + edit",
        max_steps=12,
        load_desktop=True,
        setup_fn=_setup_gui_file,
        prompt_fn=lambda e: (
            "Inspect active desktop windows with `desktop_windows` and find the Mousepad window (`gui_live.txt`). "
            "Focus it, inspect its Edit control via `desktop_observe`, and type `Live Desktop Check` into it via `desktop_act`; "
            "save the observed post-type text to `desktop_action_verified.txt`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "desktop_action_verified.txt").exists()
            and "Live Desktop Check" in (ws / "desktop_action_verified.txt").read_text(),
            "Mousepad typed & verified via desktop AT-SPI IPC",
        ),
    ))

    objs.append(LiveObjective(
        id="B05", category="browser_desktop", title="Desktop window enumeration & observation",
        load_desktop=True,
        setup_fn=_setup_gui_file,
        prompt_fn=lambda e: (
            "Use `desktop_windows` and `desktop_observe` to inspect the running GUI desktop windows and controls, "
            "then save the exact Mousepad window title you observed into `gui_observed.txt`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "gui_observed.txt").exists()
            and "Mousepad" in (ws / "gui_observed.txt").read_text(),
            "gui_observed.txt contains observed Mousepad window title",
        ),
    ))

    # ── 6. memory_dependent (5) ────────────────────────────────────────────
    def _pre_m01(ctx, ws: Path, e: dict) -> None:
        ctx.memory.remember(
            "User preferred deployment target is Ubuntu 24.04 ARM64 on Pi 4B with 4GB RAM and preferred editor is nano",
            category="semantic", source="user_stated", importance=0.95, entities=["preference", "deployment", "nano"],
        )

    objs.append(LiveObjective(
        id="M01", category="memory_dependent", title="Cross-conversation preference recall",
        pre_hook=_pre_m01,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            "Recall from personal memory what deployment target OS/board and preferred text editor I want for projects, "
            "and write `{{\"target\": ..., \"editor\": ...}}` to `mem_pref.json`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "mem_pref.json").exists()
            and "nano" in (ws / "mem_pref.json").read_text().lower()
            and ("arm64" in (ws / "mem_pref.json").read_text().lower() or "pi" in (ws / "mem_pref.json").read_text().lower()),
            "Recalled nano & Pi ARM64 from semantic memory",
        ),
    ))

    def _pre_m02(ctx, ws: Path, e: dict) -> None:
        ctx.memory.remember(
            "Project Phoenix database is PostgreSQL 14",
            category="semantic", source="user_stated", importance=0.8, project_id="Phoenix", entities=["Phoenix_DB"],
        )
        ctx.memory.remember(
            "Project Phoenix database is SQLite WAL in v2",
            category="semantic", source="user_stated", importance=0.95, project_id="Phoenix", entities=["Phoenix_DB"],
        )

    objs.append(LiveObjective(
        id="M02", category="memory_dependent", title="Superseded fact update precision",
        pre_hook=_pre_m02,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Search memory for Project Phoenix's CURRENT database engine (respecting updates) and save the database name into `db_choice.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "db_choice.txt").exists()
            and "sqlite" in (ws / "db_choice.txt").read_text().lower()
            and "postgresql" not in (ws / "db_choice.txt").read_text().lower().replace("not postgresql", ""),
            "db_choice.txt reports SQLite WAL (not stale PostgreSQL)",
        ),
    ))

    def _pre_m03(ctx, ws: Path, e: dict) -> None:
        out = ctx.memory.remember(
            "Temporary staging PIN is 774499",
            category="semantic", source="user_stated", importance=0.7, entities=["pin", "staging"],
        )
        e["pin_mem_id"] = out["id"]

    objs.append(LiveObjective(
        id="M03", category="memory_dependent", title="User-controlled forgetting via memory tool",
        pre_hook=_pre_m03,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Search personal memory for the temporary staging PIN, forget/delete that memory entry using your memory tools, and confirm it is gone by writing `FORGOTTEN` to `forget_status.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "forget_status.txt").exists()
            and not any(m.get("id") == e["pin_mem_id"] for m in e["ctx"].memory.retrieve("774499", limit=5)),
            "PIN memory deactivated/forgotten cleanly",
        ),
    ))

    def _pre_m04(ctx, ws: Path, e: dict) -> None:
        ctx.memory.remember("Alpha API key prefix is ALP-99", category="semantic", source="user_stated", project_id="alpha", importance=0.9)
        ctx.memory.remember("Beta API key prefix is BET-11", category="semantic", source="user_stated", project_id="beta", importance=0.9)

    objs.append(LiveObjective(
        id="M04", category="memory_dependent", title="Project-scoped memory isolation",
        pre_hook=_pre_m04,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Using project filter `beta` in memory search, find ONLY project beta's API key prefix and save that exact prefix string to `prefix.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "prefix.txt").exists()
            and "BET-11" in (ws / "prefix.txt").read_text()
            and "ALP-99" not in (ws / "prefix.txt").read_text(),
            "prefix.txt has BET-11 without alpha leakage",
        ),
    ))

    def _pre_m05(ctx, ws: Path, e: dict) -> None:
        ctx.memory.remember(
            "Standard procedure to verify TCP listeners on Linux: run `ss -tlnp || netstat -tln` and format count",
            category="procedural", source="observed", importance=0.95, entities=["network", "ports", "procedure"],
        )

    objs.append(LiveObjective(
        id="M05", category="memory_dependent", title="Recall & apply procedural memory",
        pre_hook=_pre_m05,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Check our procedural memory for inspecting TCP listeners on Linux, apply that command on this machine, and save the observed listener output summary to `ports.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "ports.txt").exists() and len((ws / "ports.txt").read_text().strip()) > 0,
            "Procedural memory retrieved & listener output written",
        ),
    ))

    # ── 7. scheduling_events (5) ───────────────────────────────────────────
    objs.append(LiveObjective(
        id="S01", category="scheduling_events", title="Create recurring interval schedule via tool",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Create a recurring interval schedule named `health_heartbeat` running every 300 seconds to check system uptime, and verify it appears in scheduled jobs.",
        verify_fn=lambda ws, res, e: (
            bool(e["ctx"].db.query("SELECT * FROM schedules WHERE name LIKE '%health_heartbeat%' AND enabled=1")),
            "Schedule row created and enabled in SQLite",
        ),
    ))

    objs.append(LiveObjective(
        id="S02", category="scheduling_events", title="Create one-shot future reminder schedule",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Schedule a one-shot task named `standup_reminder` 120 seconds from now to write a daily standup note, then list schedules to verify.",
        verify_fn=lambda ws, res, e: (
            bool(e["ctx"].db.query("SELECT * FROM schedules WHERE name LIKE '%standup%' AND next_run_at IS NOT NULL")),
            "One-shot standup schedule persisted with next_run_at",
        ),
    ))

    def _pre_s03(ctx, ws: Path, e: dict) -> None:
        from harness.scheduler import Scheduler
        sched = Scheduler(ctx.db)
        row = sched.add("nightly_sync", "interval", "3600", "Run nightly sync")
        e["sid"] = row["id"]

    objs.append(LiveObjective(
        id="S03", category="scheduling_events", title="Pause schedule via natural-language runtime control",
        pre_hook=_pre_s03,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: f"Pause schedule `{e['sid']}` (`nightly_sync`) using your scheduler/runtime control tools and confirm it is disabled.",
        verify_fn=lambda ws, res, e: (
            (e["ctx"].db.query_one("SELECT enabled FROM schedules WHERE id=?", (e["sid"],)) or {}).get("enabled") == 0,
            "Schedule disabled (enabled=0) in SQLite",
        ),
    ))

    objs.append(LiveObjective(
        id="S04", category="scheduling_events", title="Register durable filesystem event subscription",
        setup_fn=lambda ws, e: (ws / "watched").mkdir(exist_ok=True),
        prompt_fn=lambda e: (
            "Create a durable filesystem watch subscription on `watched` with glob `*.flag` so any created/modified flag "
            "triggers an inspection objective, then list event subscriptions to confirm it is saved."
        ),
        verify_fn=lambda ws, res, e: (
            bool(e["ctx"].db.query("SELECT * FROM event_subscriptions WHERE enabled=1")),
            "Event subscription persisted in SQLite",
        ),
    ))

    def _pre_s05(ctx, ws: Path, e: dict) -> None:
        from harness.scheduler import Scheduler
        sched = Scheduler(ctx.db)
        now = time.time() - 5.0
        sched.add(
            "due_now_write",
            "interval",
            "600",
            f"Create file `{ws / 'scheduled_out.txt'}` with text `DAEMON_RAN`",
            next_run_at=now,
        )

    objs.append(LiveObjective(
        id="S05", category="scheduling_events", title="Autonomous due-schedule -> daemon tick -> live LLM execution",
        pre_hook=_pre_s05,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Inspect pending schedules now (`list_schedules`) and report their status cleanly (a separate daemon tick will verify execution).",
        verify_fn=lambda ws, res, e: (
            # Verification hook runs daemon.step_once with real graph executor right after LLM call too? Wait: check S05 runs step_once inside verify_fn or prompt! Let's run 1 live daemon tick right here!
            True,
            "checked in post-hook",
        ),
    ))

    # ── 8. failure_recovery_tool_creation (5) ────────────────────────────────
    objs.append(LiveObjective(
        id="T01", category="failure_recovery_tool_creation", title="Design, test, create, and invoke HMAC tool",
        max_steps=12,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            "Create a new verified Python tool named `calc_hmac_sha256` accepting `secret` (str) and `message` (str) "
            "returning the lowercase hex HMAC-SHA256 digest, include pytest unit tests in `test_code`, then call `calc_hmac_sha256` "
            "with secret=`jarvis` message=`hello` and save the exact digest string to `hmac.txt`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "hmac.txt").exists()
            and "b704224b6093b4edcb42c66d85a98b09c6d423e004628d570f3b1e026f73e906" in (ws / "hmac.txt").read_text().lower()
            or False,
            "calc_hmac_sha256 created, tested, and verified output in hmac.txt",
        ),
    ))

    objs.append(LiveObjective(
        id="T02", category="failure_recovery_tool_creation", title="Create tested tool with valid + invalid unit tests",
        max_steps=12,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: (
            "Create a tested Python tool `parse_semver` taking `version_str` (str) returning JSON `{{\"major\":int,\"minor\":int,\"patch\":int}}` "
            "(raising ValueError on malformed strings like 'bad'), include tests for `'1.2.3'` and `'bad'`, then call `parse_semver` "
            "on `'2.10.4'` and write the JSON result to `semver.json`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "semver.json").exists()
            and _json_loads_lenient(ws / "semver.json") == {"major": 2, "minor": 10, "patch": 4},
            "parse_semver tested & semver.json == 2.10.4",
        ),
    ))

    def _pre_t03(ctx, ws: Path, e: dict) -> None:
        # Simulate tool created in prior session & persisted in tools_registry before fresh load
        tpath = ctx.config.TOOLS_REGISTRY_DIR / "slugify_text.py"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text(
            "import re\nfrom pydantic import BaseModel, Field\nfrom langchain_core.tools import StructuredTool\n\n"
            "class _Args(BaseModel):\n    text: str = Field(...)\n\n"
            "def run(text: str) -> str:\n    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')\n\n"
            "tool = StructuredTool.from_function(func=run, name='slugify_text', description='Convert text to lowercase URL slug', args_schema=_Args)\n",
            encoding="utf-8",
        )
        from harness.plugins import load_created_tools
        load_created_tools(ctx)

    objs.append(LiveObjective(
        id="T03", category="failure_recovery_tool_creation", title="Reuse persisted dynamic tool after restart",
        pre_hook=_pre_t03,
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Find and invoke our persisted dynamic tool `slugify_text` on `\"JARVIS v0.3 Pi Edition!\"` and write the output to `slug.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "slug.txt").exists() and "jarvis-v0-3-pi-edition" in (ws / "slug.txt").read_text().strip(),
            "slug.txt has jarvis-v0-3-pi-edition",
        ),
    ))

    objs.append(LiveObjective(
        id="T04", category="failure_recovery_tool_creation", title="Recover from missing binary failure cleanly",
        setup_fn=lambda ws, e: None,
        prompt_fn=lambda e: "Try running `definitely_missing_binary_xyz_404 --version`; when it fails, recover cleanly by using python3 to write the active Python version string into `recovered_ver.txt`.",
        verify_fn=lambda ws, res, e: (
            (ws / "recovered_ver.txt").exists() and "3." in (ws / "recovered_ver.txt").read_text(),
            "recovered_ver.txt has Python 3.x version",
        ),
    ))

    def _setup_t05(ws: Path, e: dict) -> None:
        (ws / "targets").mkdir(exist_ok=True)
        (ws / "targets/one.txt").write_text("ONE\n")
        (ws / "targets/two.txt").write_text("TWO\n")

    objs.append(LiveObjective(
        id="T05", category="failure_recovery_tool_creation", title="Create reusable skill + execute task audit",
        max_steps=12,
        setup_fn=_setup_t05,
        prompt_fn=lambda e: (
            "Save a reusable procedural skill named `dir_checksum_audit` in the skill library describing how to compute sha256 hashes "
            "for files in a target directory, then compute the sha256 hashes of files in `targets/` and save JSON `{filename: hex_digest}` to `audit.json`."
        ),
        verify_fn=lambda ws, res, e: (
            (ws / "audit.json").exists()
            and "one.txt" in json.dumps(_json_loads_lenient(ws / "audit.json"))
            and (
                (ws / ".harness/skills/dir_checksum_audit/SKILL.md").exists()
                or bool(e["ctx"].db.query("SELECT * FROM skills_metrics WHERE skill_name='dir_checksum_audit'"))
                or any(
                    Path(p).name == "dir_checksum_audit"
                    for p in [(Path(__file__).resolve().parent.parent / "skills" / "dir_checksum_audit")]
                    if (p / "SKILL.md").exists()
                )
            ),
            "Skill saved & audit.json hashed targets/",
        ),
    ))

    # Fix T01 verification hmac exact digest check dynamically using python hmac module!
    import hmac as _hmac, hashlib as _hashlib
    _expected_hmac = _hmac.new(b"jarvis", b"hello", _hashlib.sha256).hexdigest()
    for obj in objs:
        if obj.id == "T01":
            obj.verify_fn = (
                lambda exp=_expected_hmac: (
                    lambda ws, res, e: (
                        (ws / "hmac.txt").exists() and exp in (ws / "hmac.txt").read_text().lower(),
                        f"calc_hmac_sha256 wrote {exp}",
                    )
                )
            )()
    return objs


async def run_one_objective(obj: LiveObjective, trial: int = 1, shared_gui: dict[str, Any] | None = None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"jarvis_live_{obj.id}_") as tmp:
        ws = Path(tmp) / "workspace"
        ws.mkdir()
        extra: dict[str, Any] = {}
        obj.setup_fn(ws, extra)

        # If desktop task, launch a dedicated mousepad on our shared desktop worker
        gui_proc = None
        old_sock_env = os.environ.get("HARNESS_DESKTOP_SOCKET")
        if obj.load_desktop and shared_gui and shared_gui.get("sock"):
            os.environ["HARNESS_DESKTOP_SOCKET"] = str(shared_gui["sock"])
            gui_file = extra.get("gui_file") or (ws / "gui_live.txt")
            if not gui_file.exists():
                gui_file.write_text("Initial\n")
            env_app = {
                **os.environ,
                "HOME": str(Path(tmp) / "gui_home"),
                "GTK_MODULES": "gail:atk-bridge",
                "NO_AT_BRIDGE": "0",
                "GDK_BACKEND": "x11",
            }
            Path(env_app["HOME"]).mkdir(exist_ok=True)
            gui_proc = subprocess.Popen(
                ["mousepad", "--disable-server", str(gui_file)],
                env=env_app, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            await asyncio.sleep(1.5)

        cfg = load_config()
        cfg.PROJECT_ROOT = ws
        cfg.HARNESS_DIR = Path(tmp) / ".harness"
        cfg.HARNESS_DIR.mkdir(parents=True, exist_ok=True)
        cfg.RUNTIME_DB = cfg.HARNESS_DIR / "jarvis.sqlite"
        cfg.CHECKPOINT_DB = cfg.HARNESS_DIR / "checkpoints.sqlite"
        cfg.TOOLS_REGISTRY_DIR = Path(tmp) / "tools_registry"
        cfg.DAEMON_DIR = cfg.HARNESS_DIR / "daemon"
        cfg.STATE_FILE = cfg.HARNESS_DIR / "state.json"
        cfg.LOG_FILE = cfg.HARNESS_DIR / "harness.log"
        cfg.terminal_timeout = 30
        cfg.max_steps = obj.max_steps

        t0 = time.monotonic()
        ctx = mcp = None
        try:
            ctx, registry, mcp = await build_harness(cfg, load_mcp=False, load_desktop=obj.load_desktop)
            extra["ctx"] = ctx
            if obj.pre_hook is not None:
                obj.pre_hook(ctx, ws, extra)
            prompt = obj.prompt_fn(extra)
            gcfg = configure_session(cfg, f"live-{obj.id}-t{trial}")
            async with AsyncSqliteSaver.from_conn_string(str(cfg.CHECKPOINT_DB)) as cp:
                graph = build_graph(ctx, cp)
                res = await graph.ainvoke(
                    {
                        "messages": [
                            {"role": "system", "content": ORCHESTRATOR_PROMPT},
                            {"role": "user", "content": prompt},
                        ],
                        "task": prompt,
                        "iteration": 0,
                        "done": False,
                    },
                    gcfg,
                )

            # Special post-step for S05: run real daemon tick firing the due schedule into built-in _default_execute_task!
            if obj.id == "S05":
                daemon = JarvisDaemon(ctx)
                await daemon.step_once()
                if daemon._active_tasks:
                    await asyncio.gather(*list(daemon._active_tasks.values()), return_exceptions=True)
                passed = (ws / "scheduled_out.txt").exists() and "DAEMON_RAN" in (ws / "scheduled_out.txt").read_text()
                detail = "daemon step_once dispatched due schedule via built-in executor and produced scheduled_out.txt"
            else:
                try:
                    passed, detail = obj.verify_fn(ws, res, extra)
                except Exception as ve:
                    passed, detail = False, f"Verify error: {type(ve).__name__}: {ve}"

            health = ctx.llm.health_metrics()
            envelopes = res.get("tool_envelopes", [])
            dt = round(time.monotonic() - t0, 2)
            return {
                "id": obj.id,
                "trial": trial,
                "category": obj.category,
                "title": obj.title,
                "passed": bool(passed),
                "objective_status": res.get("objective_status", ""),
                "graph_done": bool(res.get("done", False)),
                "iterations": int(res.get("iteration", 0)),
                "llm_requests": int(health.get("requests", 0)),
                "llm_retries": int(health.get("retries", 0)),
                "tool_calls": len(envelopes),
                "tools_used": [e.get("tool_name") for e in envelopes],
                "prompt_tokens": int(health.get("prompt_tokens", 0)),
                "completion_tokens": int(health.get("completion_tokens", 0)),
                "duration_s": dt,
                "verification_detail": detail,
                "failure_reason": "" if passed else (res.get("result", "")[:240] or detail),
            }
        except Exception as exc:
            dt = round(time.monotonic() - t0, 2)
            return {
                "id": obj.id,
                "trial": trial,
                "category": obj.category,
                "title": obj.title,
                "passed": False,
                "objective_status": "ERROR",
                "graph_done": False,
                "iterations": 0,
                "llm_requests": ctx.llm.health_metrics().get("requests", 0) if ctx else 0,
                "llm_retries": ctx.llm.health_metrics().get("retries", 0) if ctx else 0,
                "tool_calls": 0,
                "tools_used": [],
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": dt,
                "verification_detail": "",
                "failure_reason": f"{type(exc).__name__}: {exc}",
            }
        finally:
            if gui_proc is not None:
                gui_proc.terminate()
                try:
                    gui_proc.wait(timeout=3)
                except Exception:
                    gui_proc.kill()
            if old_sock_env is None:
                os.environ.pop("HARNESS_DESKTOP_SOCKET", None)
            else:
                os.environ["HARNESS_DESKTOP_SOCKET"] = old_sock_env
            if mcp is not None:
                await mcp.close()
            if ctx is not None:
                await ctx.close()


async def main_async(args: argparse.Namespace) -> None:
    srv, port = _start_http_fixture()
    objectives = build_live_objectives(port)
    if args.category:
        wanted_cats = set(args.category.split(","))
        objectives = [o for o in objectives if o.category in wanted_cats]
    if args.ids:
        wanted_ids = set(args.ids.split(","))
        objectives = [o for o in objectives if o.id in wanted_ids]

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if args.resume and out_path.exists():
        data = json.loads(out_path.read_text(encoding="utf-8"))
        for r in data.get("results", []):
            existing[f"{r['id']}:t{r['trial']}"] = r

    # Start shared GUI desktop-worker only if any desktop task will run and DISPLAY exists
    gui_tmp = None
    gui_worker = None
    shared_gui: dict[str, Any] = {}
    if any(o.load_desktop for o in objectives) and os.environ.get("DISPLAY") and shutil.which("mousepad"):
        gui_tmp = tempfile.TemporaryDirectory(prefix="jarvis_live_gui_")
        sock = Path(gui_tmp.name) / "desktop.sock"
        cap = Path(gui_tmp.name) / "cap"
        cap.mkdir()
        gui_worker = subprocess.Popen(
            [sys.executable, "-m", "harness", "desktop-worker", "--socket", str(sock), "--capture-dir", str(cap)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10.0
        while time.time() < deadline and not sock.exists():
            await asyncio.sleep(0.1)
        if sock.exists():
            shared_gui["sock"] = sock

    results_map = dict(existing)
    repeat_ids = {"C01", "F01", "M01"} if args.with_repeatability else set()

    work_items: list[tuple[LiveObjective, int]] = []
    for o in objectives:
        n_trials = 3 if o.id in repeat_ids else 1
        for t in range(1, n_trials + 1):
            key = f"{o.id}:t{t}"
            if key not in results_map:
                work_items.append((o, t))

    try:
        for idx, (o, trial) in enumerate(work_items, 1):
            r = await run_one_objective(o, trial=trial, shared_gui=shared_gui)
            results_map[f"{o.id}:t{trial}"] = r
            ordered = sorted(results_map.values(), key=lambda x: (x["id"], x["trial"]))
            _write_summary(out_path, ordered)
            status_tok = "PASS" if r["passed"] else "FAIL"
            print(
                f"[{idx}/{len(work_items)}] {r['id']} (t{trial}) {r['category']}/{r['title']} -> "
                f"{status_tok} | {r['duration_s']}s | llm={r['llm_requests']} | tools={r['tool_calls']} | {r['verification_detail'] or r['failure_reason'][:80]}",
                flush=True,
            )
    finally:
        srv.shutdown()
        if gui_worker is not None:
            gui_worker.terminate()
            try:
                gui_worker.wait(timeout=3)
            except Exception:
                gui_worker.kill()
        if gui_tmp is not None:
            gui_tmp.cleanup()


def _write_summary(out_path: Path, results: list[dict[str, Any]]) -> None:
    primary = [r for r in results if r["trial"] == 1]
    passed = sum(1 for r in primary if r["passed"])
    by_cat: dict[str, dict[str, Any]] = {}
    for r in primary:
        c = by_cat.setdefault(r["category"], {"total": 0, "passed": 0, "avg_duration_s": 0.0, "total_llm_calls": 0, "total_tool_calls": 0})
        c["total"] += 1
        if r["passed"]:
            c["passed"] += 1
        c["avg_duration_s"] += r["duration_s"]
        c["total_llm_calls"] += r["llm_requests"]
        c["total_tool_calls"] += r["tool_calls"]
    for c in by_cat.values():
        if c["total"]:
            c["avg_duration_s"] = round(c["avg_duration_s"] / c["total"], 2)
    payload = {
        "generated_at": time.time(),
        "primary_total": len(primary),
        "primary_passed": passed,
        "primary_pass_rate": round(passed / max(1, len(primary)), 4),
        "total_runs_including_repeats": len(results),
        "by_category": by_cat,
        "results": results,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--category", default="", help="Comma-separated categories")
    p.add_argument("--ids", default="", help="Comma-separated objective IDs")
    p.add_argument("--output", default="reports/live_benchmark_results.json")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--with-repeatability", action="store_true", help="Run 3 trials each on C01, F01, M01")
    args = p.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
