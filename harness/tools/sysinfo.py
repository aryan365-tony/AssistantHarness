"""Linux & cross-platform system capability discovery (hardware, OS, desktop, services, dev tools)."""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _run_quick(cmd: list[str], timeout: float = 3.0) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def _read_os_release() -> dict[str, str]:
    p = Path("/etc/os-release")
    out: dict[str, str] = {}
    if not p.exists():
        return out
    for line in p.read_text(errors="replace").splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def _meminfo() -> dict[str, Any]:
    p = Path("/proc/meminfo")
    if not p.exists():
        return {}
    vals: dict[str, int] = {}
    for line in p.read_text(errors="replace").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            parts = v.strip().split()
            if parts and parts[0].isdigit():
                vals[k.strip()] = int(parts[0]) // 1024  # MiB
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    return {
        "total_mib": total,
        "available_mib": avail,
        "used_mib": max(0, total - avail),
        "swap_total_mib": vals.get("SwapTotal", 0),
        "swap_free_mib": vals.get("SwapFree", 0),
    }


def _thermals() -> list[dict[str, Any]]:
    zones = []
    base = Path("/sys/class/thermal")
    if not base.exists():
        return zones
    for z in sorted(base.glob("thermal_zone*")):
        try:
            t_raw = (z / "temp").read_text().strip()
            ztype = (z / "type").read_text().strip() if (z / "type").exists() else z.name
            zones.append({"zone": z.name, "type": ztype, "celsius": round(int(t_raw) / 1000.0, 1)})
        except Exception:
            pass
    return zones


def detect_display_environment() -> dict[str, Any]:
    wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    x11_disp = os.environ.get("DISPLAY", "")
    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if not session_type:
        if wayland and not x11_disp:
            session_type = "wayland"
        elif x11_disp and not wayland:
            session_type = "x11"
        elif wayland and x11_disp:
            session_type = "wayland+xwayland"
        else:
            session_type = "headless"
    return {
        "session_type": session_type,
        "display": x11_disp,
        "wayland_display": os.environ.get("WAYLAND_DISPLAY", ""),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
        "dbus_session": bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS")),
        "xdotool": bool(shutil.which("xdotool")),
        "ydotool": bool(shutil.which("ydotool")),
        "grim": bool(shutil.which("grim")),
        "xvfb": bool(shutil.which("Xvfb") or shutil.which("xvfb-run")),
    }


def inspect_system(section: str = "all") -> dict[str, Any]:
    sec = (section or "all").lower()
    report: dict[str, Any] = {}
    want = lambda name: sec == "all" or sec == name

    if want("os"):
        osr = _read_os_release()
        report["os"] = {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "distro": osr.get("PRETTY_NAME", platform.platform()),
            "python": platform.python_version(),
            "is_arm64": platform.machine().lower() in {"aarch64", "arm64"},
            "cpu_count": os.cpu_count(),
            "loadavg": list(os.getloadavg()) if hasattr(os, "getloadavg") else [],
        }
    if want("memory"):
        report["memory"] = _meminfo()
    if want("disk"):
        du = shutil.disk_usage(Path.cwd())
        report["disk"] = {
            "total_gib": round(du.total / (1024 ** 3), 2),
            "used_gib": round(du.used / (1024 ** 3), 2),
            "free_gib": round(du.free / (1024 ** 3), 2),
        }
    if want("desktop"):
        report["desktop"] = detect_display_environment()
    if want("network") and sys.platform != "win32":
        report["network"] = _run_quick(["ip", "-brief", "addr"]).splitlines()[:20]
    if want("processes") and sys.platform != "win32":
        report["processes"] = _run_quick(["ps", "-eo", "pid,ppid,%cpu,%mem,comm", "--sort=-%mem"]).splitlines()[:15]
    if want("services") and sys.platform != "win32" and shutil.which("systemctl"):
        report["services"] = {
            "systemd_running": _run_quick(["systemctl", "is-system-running"]),
            "user_units": _run_quick(["systemctl", "--user", "list-units", "--type=service", "--state=running", "--no-pager"]).splitlines()[:15],
        }
    if want("sensors") and sys.platform != "win32":
        report["sensors"] = _thermals()
    if want("devices") and sys.platform != "win32":
        report["devices"] = {
            "usb": _run_quick(["lsusb"]).splitlines()[:15] if shutil.which("lsusb") else [],
            "block": _run_quick(["lsblk", "-o", "NAME,SIZE,TYPE,MOUNTPOINT"]).splitlines()[:20] if shutil.which("lsblk") else [],
        }
    if want("devtools"):
        tools = {}
        for bin_name in ("git", "python3", "pip", "gcc", "node", "npm", "docker", "chromium", "chromium-browser",
                         "google-chrome", "firefox", "ffmpeg", "tesseract", "arecord", "aplay", "piper"):
            path = shutil.which(bin_name)
            if path:
                tools[bin_name] = path
        report["devtools"] = tools
    if want("packages") and sys.platform != "win32" and shutil.which("dpkg-query"):
        pkgs = _run_quick(["dpkg-query", "-f", "${Package}\t${Version}\n", "-W"]).splitlines()
        report["packages"] = {"installed_count": len(pkgs), "sample": pkgs[:25]}
    return report


def make_sysinfo_tool():
    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel, Field

    class SystemInspectArgs(BaseModel):
        section: str = Field(
            default="all",
            description="Section to inspect: all, os, memory, disk, desktop, network, processes, services, sensors, devices, devtools, packages.",
        )

    def system_inspect(section: str = "all") -> str:
        return json.dumps(inspect_system(section), indent=2)

    return StructuredTool.from_function(
        func=system_inspect,
        name="system_inspect",
        description="Inspect host OS, architecture, RAM, disk, network, processes, systemd services, thermals, USB/storage, display server, and installed dev tools.",
        args_schema=SystemInspectArgs,
    )
