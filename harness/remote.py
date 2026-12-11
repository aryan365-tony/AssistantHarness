"""Multi-device remote execution node registry and SSH/HTTP adapters."""
from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import time
from typing import Any

import httpx
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field


class RemoteDeviceManager:
    """Manage explicit remote devices (Windows laptops, Ubuntu desktops, Linux servers)."""

    def __init__(self, db: Any):
        self.db = db

    def register(self, device_id: str, name: str, *, platform: str = "linux",
                 transport: str = "http", endpoint: str,
                 capabilities: list[str] | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        if transport not in {"http", "ssh", "local"}:
            raise ValueError("transport must be http, ssh, or local")
        self.db.execute(
            "INSERT OR REPLACE INTO devices(id, name, platform, transport, endpoint, capabilities, status, last_seen_at, metadata) "
            "VALUES (?, ?, ?, ?, ?, ?, 'registered', ?, ?)",
            (device_id, name, platform, transport, endpoint, json.dumps(capabilities or []),
             time.time(), json.dumps(metadata or {})),
        )
        return self.get(device_id)  # type: ignore[return-value]

    def get(self, device_id: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM devices WHERE id=?", (device_id,))
        if row:
            row["capabilities"] = json.loads(row["capabilities"] or "[]")
            row["metadata"] = json.loads(row["metadata"] or "{}")
        return row

    def list(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM devices ORDER BY name ASC")
        for r in rows:
            r["capabilities"] = json.loads(r["capabilities"] or "[]")
            r["metadata"] = json.loads(r["metadata"] or "{}")
        return rows

    async def check_health(self, device_id: str, timeout: float = 5.0) -> dict[str, Any]:
        dev = self.get(device_id)
        if not dev:
            return {"ok": False, "error": f"Unknown device '{device_id}'"}
        now = time.time()
        try:
            if dev["transport"] == "http":
                async with httpx.AsyncClient(timeout=timeout) as c:
                    r = await c.get(dev["endpoint"].rstrip("/") + "/api/status")
                ok = r.status_code == 200
                info = r.json() if ok else {"status_code": r.status_code}
            elif dev["transport"] == "ssh":
                if not shutil.which("ssh"):
                    raise RuntimeError("ssh client not installed")
                proc = await asyncio.create_subprocess_exec(
                    "ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={int(timeout)}",
                    dev["endpoint"], "uname -sm",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout + 2)
                ok = proc.returncode == 0
                info = {"stdout": out.decode().strip(), "stderr": err.decode().strip()}
            else:
                ok = True
                info = {"local": True}
            status = "online" if ok else "offline"
            self.db.execute("UPDATE devices SET status=?, last_seen_at=? WHERE id=?", (status, now, device_id))
            return {"ok": ok, "device_id": device_id, "status": status, "info": info}
        except Exception as exc:
            self.db.execute("UPDATE devices SET status='offline', last_seen_at=? WHERE id=?", (now, device_id))
            return {"ok": False, "device_id": device_id, "status": "offline", "error": f"{type(exc).__name__}: {exc}"}

    async def execute_task(self, device_id: str, command_or_prompt: str, *, mode: str = "auto",
                           timeout: float = 60.0) -> dict[str, Any]:
        dev = self.get(device_id)
        if not dev:
            return {"ok": False, "error": f"Unknown device '{device_id}'"}
        if dev["transport"] == "http":
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(
                    dev["endpoint"].rstrip("/") + "/api/tasks",
                    json={"title": command_or_prompt[:120], "prompt": command_or_prompt},
                )
            return {"ok": r.status_code in (200, 201), "status_code": r.status_code, "response": r.json()}
        if dev["transport"] == "ssh":
            if not shutil.which("ssh"):
                return {"ok": False, "error": "ssh client not installed"}
            cmd = command_or_prompt if mode == "shell" else f"harness run {shlex.quote(command_or_prompt)}"
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-o", "BatchMode=yes", dev["endpoint"], cmd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return {
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "stdout": out.decode("utf-8", errors="replace"),
                "stderr": err.decode("utf-8", errors="replace"),
            }
        return {"ok": False, "error": f"Unsupported transport for remote execution: {dev['transport']}"}


class RemoteRunArgs(BaseModel):
    device_id: str
    task_or_command: str
    mode: str = Field(default="auto", description="'auto' (task via API/harness) or 'shell' (over SSH).")


def make_remote_tools(ctx) -> list[StructuredTool]:
    mgr = RemoteDeviceManager(ctx.db)
    ctx.remote = mgr

    async def remote_devices() -> str:
        return json.dumps({"devices": mgr.list()}, indent=2)

    async def remote_run(device_id: str, task_or_command: str, mode: str = "auto") -> str:
        return json.dumps(await mgr.execute_task(device_id, task_or_command, mode=mode), indent=2)

    return [
        StructuredTool.from_function(coroutine=remote_devices, name="remote_devices",
            description="List registered remote execution nodes (Windows laptops, Ubuntu desktops, servers) and their capabilities."),
        StructuredTool.from_function(coroutine=remote_run, name="remote_run",
            description="Execute a task or shell command on a registered remote device.", args_schema=RemoteRunArgs),
    ]
