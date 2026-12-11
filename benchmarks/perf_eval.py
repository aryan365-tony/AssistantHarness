"""Measure actual JARVIS runtime resource usage, startup, queue dispatch, and memory retrieval latency."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from harness.config import Config, detect_total_ram_mb
from harness.daemon import JarvisDaemon
from harness.db import RuntimeDB
from harness.memory import MemoryStore
from harness.resources import _read_process_rss_mb
from harness.tools.desktop import DesktopSession
from harness.tools.desktop_linux import LinuxDesktop
from tests.test_desktop_linux import API as FakeAtspiAPI, Element as FakeAtspiEl


async def measure_performance(output_path: str | Path = "reports/performance_results.json") -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 1. Subprocess startup time (harness daemon status / doctor check)
        t0 = time.perf_counter()
        proc = subprocess.run([sys.executable, "-c", "import harness.cli, harness.daemon, harness.memory, harness.web"], capture_output=True)
        import_s = round(time.perf_counter() - t0, 4)

        db_path = root / "perf.sqlite"
        db = RuntimeDB(db_path)
        cfg = Config(
            PROJECT_ROOT=root, EXTENSION_ROOT=root,
            CHECKPOINT_DB=root / "cp.sqlite", RUNTIME_DB=db_path,
            LOG_FILE=root / "jarvis.log", DAEMON_DIR=root / "daemon",
            deployment_profile="pi4", max_concurrent_tasks=2, artifact_quota_mb=256,
        )
        ctx = SimpleNamespace(config=cfg, db=db, display=Mock())

        # 2. Daemon startup + idle RAM/CPU over 2.5s window
        t_boot = time.perf_counter()
        daemon = JarvisDaemon(ctx, task_executor=lambda t: asyncio.sleep(0, result={"ok": True, "result": "ok"}))
        daemon.boot_recover()
        daemon_startup_s = round(time.perf_counter() - t_boot, 4)
        rss_before_mb = _read_process_rss_mb()

        task = asyncio.create_task(daemon.run_forever(tick_seconds=0.5))
        cpu_t0 = time.process_time()
        wall_t0 = time.perf_counter()
        await asyncio.sleep(2.5)
        cpu_used = time.process_time() - cpu_t0
        wall_used = time.perf_counter() - wall_t0
        cpu_count = os.cpu_count() or 1
        idle_cpu_pct_process = round((cpu_used / wall_used) * 100.0, 2)
        idle_cpu_pct_system = round(idle_cpu_pct_process / cpu_count, 2)
        rss_idle_mb = _read_process_rss_mb()
        daemon.request_stop()
        await task

        # 3. Task queue dispatch latency (50 tasks)
        dispatch_latencies_ms = []
        for i in range(50):
            t_q = time.perf_counter()
            tk = daemon.queue.enqueue_task(f"perf-{i}")
            claimed = daemon.queue.claim_next("perf-worker")
            dispatch_latencies_ms.append((time.perf_counter() - t_q) * 1000.0)
            if claimed:
                daemon.queue.transition(claimed["id"], "COMPLETED", result="ok")

        # 4. Warm 10,000-memory retrieval latency
        mem = MemoryStore(db)
        with db.session() as conn:
            now = time.time()
            for i in range(10000):
                mid = f"p-{i}"
                content = f"Perf memory {i}: service_{i % 300} port {7000 + (i % 100)}"
                if i == 5432:
                    content = "Target backup NVMe drive mounted at /mnt/pi_nvme"
                conn.execute(
                    "INSERT INTO memories(id, category, scope, project_id, task_id, content, source, confidence, "
                    "importance, entities, evidence, valid_from, valid_until, superseded_by, embedding, "
                    "created_at, updated_at, last_retrieved_at, access_count, deleted) "
                    "VALUES (?, 'semantic', 'global', '', '', ?, 'observed', 0.8, 0.5, '[]', '', ?, NULL, NULL, NULL, ?, ?, NULL, 0, 0)",
                    (mid, content, now - (i % 200), now, now - (i % 200)),
                )
                conn.execute(
                    "INSERT INTO memories_fts(id, content, entities, category, project_id) VALUES (?, ?, '', 'semantic', '')",
                    (mid, content),
                )
        mem_latencies_ms = []
        for _ in range(10):
            t_m = time.perf_counter()
            hits = mem.retrieve("backup NVMe drive mounted", limit=5)
            mem_latencies_ms.append((time.perf_counter() - t_m) * 1000.0)
            assert any("pi_nvme" in h["content"] for h in hits)

        # 5. Mock AT-SPI desktop action latency
        entry = FakeAtspiEl("entry", "", flags=["EDITABLE", "FOCUSED", "FOCUSABLE"])
        win = FakeAtspiEl("frame", "Editor", [entry], flags=["ACTIVE"])
        desk_root = FakeAtspiEl("desktop frame", "", [FakeAtspiEl("application", "App", [win])])
        ld = LinuxDesktop(FakeAtspiAPI(desk_root))
        sess = DesktopSession(ld, ld, root / "desk")
        desk_lat_ms = []
        try:
            for i in range(10):
                t_d = time.perf_counter()
                sess.observe()
                tid = next(k for k, n in sess.nodes.items() if n["role"] == "Edit")
                sess.act(sess.snapshot_id, "type", tid, f"val-{i}")
                desk_lat_ms.append((time.perf_counter() - t_d) * 1000.0)
        finally:
            sess.close()

        db_size_kb = round(db_path.stat().st_size / 1024.0, 1)
        db.close()

    report = {
        "environment": {
            "os": platform.platform(),
            "architecture": platform.machine(),
            "cpu_count": cpu_count,
            "total_ram_mib": detect_total_ram_mb(),
            "python_version": platform.python_version(),
            "physical_raspberry_pi": False,
            "measurement_note": "Measured on host x86_64 WSL2 Ubuntu; physical Raspberry Pi 4 ARM64 timings are not measured here.",
        },
        "metrics": {
            "module_import_seconds": import_s,
            "daemon_boot_recover_seconds": daemon_startup_s,
            "idle_process_rss_mib": rss_idle_mb,
            "rss_before_loop_mib": rss_before_mb,
            "idle_cpu_pct_total_system": idle_cpu_pct_system,
            "idle_cpu_pct_single_core": idle_cpu_pct_process,
            "task_queue_dispatch_median_ms": round(statistics.median(dispatch_latencies_ms), 3),
            "task_queue_dispatch_max_ms": round(max(dispatch_latencies_ms), 3),
            "memory_10k_retrieval_median_ms": round(statistics.median(mem_latencies_ms), 2),
            "memory_10k_retrieval_p95_ms": round(sorted(mem_latencies_ms)[int(0.95 * len(mem_latencies_ms))], 2),
            "desktop_atspi_mock_action_median_ms": round(statistics.median(desk_lat_ms), 2),
            "sqlite_10k_db_size_kb": db_size_kb,
            "physical_pi_idle_ram_mib": None,
            "physical_pi_idle_cpu_pct": None,
            "physical_pi_24h_soak": None,
        },
    }
    p = Path(output_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    out = asyncio.run(measure_performance())
    print(json.dumps(out, indent=2))
