"""Raspberry Pi resource-aware runtime manager, log rotation, and artifact quota enforcement."""
from __future__ import annotations

import logging
import os
import shutil
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


def configure_rotating_logger(log_path: Path, max_bytes: int = 2_000_000, backup_count: int = 3) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("jarvis")
    if not logger.handlers:
        handler = RotatingFileHandler(str(log_path), maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    return logger


def _read_proc_mem() -> dict[str, float]:
    p = Path("/proc/meminfo")
    if not p.exists():
        return {"total_mb": 0.0, "available_mb": 0.0, "used_pct": 0.0}
    vals: dict[str, int] = {}
    for line in p.read_text(errors="replace").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            parts = v.strip().split()
            if parts and parts[0].isdigit():
                vals[k.strip()] = int(parts[0]) // 1024
    total = float(vals.get("MemTotal", 0))
    avail = float(vals.get("MemAvailable", vals.get("MemFree", 0)))
    used_pct = round(((total - avail) / total) * 100.0, 1) if total > 0 else 0.0
    return {"total_mb": total, "available_mb": avail, "used_pct": used_pct}


def _read_process_rss_mb() -> float:
    status = Path("/proc/self/status")
    if status.exists():
        for line in status.read_text(errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return round(int(parts[1]) / 1024.0, 2)
    return 0.0


def _read_cpu_sample() -> tuple[int, int] | None:
    stat = Path("/proc/stat")
    if not stat.exists():
        return None
    line = stat.read_text(errors="replace").splitlines()[0]
    parts = [int(x) for x in line.split()[1:]]
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    total = sum(parts)
    return idle, total


def _read_max_temp_c() -> float | None:
    base = Path("/sys/class/thermal")
    if not base.exists():
        return None
    temps = []
    for f in base.glob("thermal_zone*/temp"):
        try:
            temps.append(int(f.read_text().strip()) / 1000.0)
        except Exception:
            pass
    return round(max(temps), 1) if temps else None


class ResourceManager:
    """Monitors CPU/RAM/disk/temperature and throttles concurrency & cleans stale artifacts."""

    def __init__(self, config: Any, db: Any = None):
        self.config = config
        self.db = db
        self._prev_cpu = _read_cpu_sample()
        self._last_maintenance = 0.0

    def snapshot(self) -> dict[str, Any]:
        mem = _read_proc_mem()
        rss = _read_process_rss_mb()
        du = shutil.disk_usage(self.config.PROJECT_ROOT)
        load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
        temp = _read_max_temp_c()

        cpu_pct = None
        cur = _read_cpu_sample()
        if cur is not None and self._prev_cpu is not None:
            d_idle = cur[0] - self._prev_cpu[0]
            d_total = cur[1] - self._prev_cpu[1]
            if d_total > 0:
                cpu_pct = round((1.0 - (d_idle / d_total)) * 100.0, 1)
        self._prev_cpu = cur

        return {
            "profile": self.config.get("deployment_profile", "desktop"),
            "cpu_pct": cpu_pct,
            "load_1m": round(load1, 2),
            "process_rss_mb": rss,
            "mem_total_mb": mem["total_mb"],
            "mem_available_mb": mem["available_mb"],
            "mem_used_pct": mem["used_pct"],
            "disk_free_gb": round(du.free / (1024 ** 3), 2),
            "temp_c": temp,
            "timestamp": time.time(),
        }

    def recommended_concurrency(self, snap: dict[str, Any] | None = None) -> int:
        snap = snap or self.snapshot()
        base = int(self.config.get("max_concurrent_tasks", 2))
        if snap["mem_available_mb"] and snap["mem_available_mb"] < 350:
            return 1
        if snap["mem_used_pct"] > 88.0:
            return 1
        if snap.get("temp_c") is not None and snap["temp_c"] >= 80.0:
            return 1
        if snap.get("cpu_pct") is not None and snap["cpu_pct"] > 85.0:
            return max(1, base // 2)
        return max(1, base)

    def prune_artifacts(self, extra_dirs: list[Path] | None = None) -> dict[str, Any]:
        """Enforce artifact disk quota by deleting oldest spilled outputs/screenshots/logs first."""
        quota_bytes = int(self.config.get("artifact_quota_mb", 256)) * 1024 * 1024
        dirs = [
            Path(self.config.CHECKPOINT_DB).parent / "outputs",
            Path(self.config.CHECKPOINT_DB).parent / "desktop",
            Path(self.config.CHECKPOINT_DB).parent / "terminal_logs",
        ]
        if extra_dirs:
            dirs.extend(extra_dirs)
        files: list[tuple[float, int, Path]] = []
        total = 0
        for d in dirs:
            if not d.exists():
                continue
            for p in d.rglob("*"):
                if p.is_file():
                    try:
                        st = p.stat()
                        files.append((st.st_mtime, st.st_size, p))
                        total += st.st_size
                    except OSError:
                        pass
        removed = 0
        freed = 0
        if total > quota_bytes:
            files.sort(key=lambda x: x[0])  # oldest first
            for _, sz, p in files:
                if total <= quota_bytes * 0.85:
                    break
                try:
                    p.unlink(missing_ok=True)
                    total -= sz
                    freed += sz
                    removed += 1
                except OSError:
                    pass
        return {"total_bytes": total, "removed_files": removed, "freed_bytes": freed}

    def run_periodic_maintenance(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and (now - self._last_maintenance) < 300:
            return {"skipped": True}
        self._last_maintenance = now
        res: dict[str, Any] = {"artifacts": self.prune_artifacts()}
        if self.db is not None:
            res["db"] = self.db.maintain()
        return res
