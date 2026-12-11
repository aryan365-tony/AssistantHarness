"""Graphical-session desktop worker over Unix domain socket IPC + daemon client adapter."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .tools.desktop import DesktopImage, DesktopSession
from .tools.desktop_linux import LinuxDesktop
from .tools.sysinfo import detect_display_environment


def default_desktop_socket(daemon_dir: Path | None = None) -> Path:
    env = os.environ.get("HARNESS_DESKTOP_SOCKET")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and Path(xdg).exists():
        return Path(xdg) / "jarvis-desktop.sock"
    base = daemon_dir or (Path.cwd() / ".harness" / "daemon")
    base.mkdir(parents=True, exist_ok=True)
    return base / "desktop.sock"


def _send_line(sock_path: Path, payload: dict[str, Any], timeout: float = 12.0) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    if not buf:
        raise RuntimeError("Desktop worker closed connection without a response.")
    return json.loads(bytes(buf).decode("utf-8").splitlines()[0])


class DesktopWorkerServer:
    """Runs inside the graphical user session and serves structured AT-SPI/X11/Wayland operations."""

    def __init__(self, socket_path: Path | str, capture_dir: Path | str, *, vision: bool = False):
        self.socket_path = Path(socket_path)
        self.capture_dir = Path(capture_dir)
        self.vision = vision
        self.backend = LinuxDesktop()
        self.session = DesktopSession(self.backend, self.backend, self.capture_dir, vision=vision)
        self._running = False
        self._srv: socket.socket | None = None

    def _capabilities(self) -> dict[str, Any]:
        env = detect_display_environment()
        atspi_ok = False
        atspi_err = ""
        try:
            self.backend._atspi()
            atspi_ok = True
        except Exception as exc:
            atspi_err = str(exc)
        return {
            **env,
            "atspi": atspi_ok,
            "atspi_error": atspi_err,
            "vision": self.vision,
            "pid": os.getpid(),
        }

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op", "")
        try:
            if op == "ping":
                return {"ok": True, "result": {"pong": True, "pid": os.getpid(), "ts": time.time()}}
            if op == "capabilities":
                return {"ok": True, "result": self._capabilities()}
            if op == "windows":
                return {"ok": True, "result": self.session.windows()}
            if op == "apps":
                return {"ok": True, "result": {"apps": self.backend.apps()}}
            if op == "focus_window":
                return {"ok": True, "result": self.session.focus_window(req["title"])}
            if op == "observe":
                tree = self.session.observe(role_filter=req.get("role_filter"), query=req.get("query"))
                return {"ok": True, "result": {"snapshot": self.session.snapshot_id, "tree": tree}}
            if op == "act":
                res = self.session.act(
                    req["snapshot"], req["action"],
                    element=req.get("element"), value=req.get("value"),
                    x=req.get("x"), y=req.get("y"), screenshot_id=req.get("screenshot_id"),
                )
                return {"ok": True, "result": res}
            if op == "wait":
                return {"ok": True, "result": self.session.wait(req["text"], timeout=float(req.get("timeout", 4.0)))}
            if op == "clipboard":
                return {"ok": True, "result": self.session.clipboard(req["action"], req.get("text"))}
            if op == "screenshot":
                out = self.session.screenshot(
                    req["snapshot"],
                    annotate=bool(req.get("annotate", False)),
                    ocr=bool(req.get("ocr", False)),
                )
                if isinstance(out, DesktopImage):
                    return {"ok": True, "result": {"image_path": str(out.path), "description": out.description}}
                return {"ok": True, "result": {"text": out}}
            if op == "launch_app":
                cmd = req.get("command") or []
                if isinstance(cmd, str):
                    cmd = [cmd]
                if not cmd or not shutil.which(cmd[0]):
                    return {"ok": False, "error": f"Application binary not found: {cmd}"}
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return {"ok": True, "result": {"pid": proc.pid, "command": cmd}}
            return {"ok": False, "error": f"Unknown desktop worker op: {op}"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def serve_forever(self, max_requests: int | None = None) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.socket_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        srv.listen(16)
        srv.settimeout(0.5)
        self._srv = srv
        self._running = True
        handled = 0
        try:
            while self._running:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                with conn:
                    raw = bytearray()
                    while True:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        raw.extend(chunk)
                        if b"\n" in chunk:
                            break
                    if raw:
                        try:
                            req = json.loads(bytes(raw).decode("utf-8").splitlines()[0])
                            resp = self.handle_request(req)
                        except Exception as exc:
                            resp = {"ok": False, "error": f"Invalid IPC request: {exc}"}
                        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                        handled += 1
                        if max_requests is not None and handled >= max_requests:
                            break
        finally:
            self.stop()

    def stop(self) -> None:
        self._running = False
        if self._srv is not None:
            try:
                self._srv.close()
            except Exception:
                pass
            self._srv = None
        self.session.close()
        self.socket_path.unlink(missing_ok=True)


class DesktopWorkerClient:
    """IPC client used by the headless daemon to talk to the graphical-session worker."""

    def __init__(self, socket_path: Path | str):
        self.socket_path = Path(socket_path)
        self.snapshot_id = ""

    def is_available(self) -> bool:
        if not self.socket_path.exists():
            return False
        try:
            res = self._call("ping", timeout=2.0)
            return bool(res.get("pong"))
        except Exception:
            return False

    def _call(self, op: str, timeout: float = 12.0, **kwargs) -> Any:
        if not self.socket_path.exists():
            raise RuntimeError(
                f"Graphical desktop worker is not running ({self.socket_path}). "
                "Start it inside the graphical session with: python3 -m harness desktop-worker"
            )
        resp = _send_line(self.socket_path, {"op": op, **kwargs}, timeout=timeout)
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or "Desktop worker error")
        return resp["result"]

    def capabilities(self) -> dict[str, Any]:
        return self._call("capabilities")

    def observe(self, role_filter: str | None = None, query: str | None = None) -> str:
        res = self._call("observe", role_filter=role_filter, query=query)
        self.snapshot_id = res.get("snapshot", "")
        return res["tree"]

    def act(self, snapshot, action, element=None, value=None, x=None, y=None, screenshot_id=None):
        res = self._call(
            "act", snapshot=snapshot, action=action, element=element,
            value=value, x=x, y=y, screenshot_id=screenshot_id,
        )
        if isinstance(res, dict) and res.get("snapshot"):
            self.snapshot_id = res["snapshot"]
        return res

    def wait(self, text, timeout=4):
        res = self._call("wait", text=text, timeout=timeout)
        if isinstance(res, dict) and res.get("snapshot"):
            self.snapshot_id = res["snapshot"]
        return res

    def windows(self):
        return self._call("windows")

    def focus_window(self, title):
        res = self._call("focus_window", title=title)
        if isinstance(res, dict) and res.get("snapshot"):
            self.snapshot_id = res["snapshot"]
        return res

    def clipboard(self, action: str, text: str | None = None):
        return self._call("clipboard", action=action, text=text)

    def screenshot(self, snapshot, *, annotate: bool = False, ocr: bool = False):
        res = self._call("screenshot", snapshot=snapshot, annotate=annotate, ocr=ocr)
        if "image_path" in res:
            return DesktopImage(Path(res["image_path"]), res["description"])
        return res.get("text", "")

    def close(self):
        pass


def main(argv: list[str] | None = None) -> None:
    import argparse
    p = argparse.ArgumentParser(description="JARVIS graphical-session desktop worker (stdlib + PyGObject)")
    p.add_argument("--socket", default=None)
    p.add_argument("--capture-dir", default=None)
    p.add_argument("--vision", action="store_true")
    args = p.parse_args(argv)

    sock = Path(args.socket) if args.socket else default_desktop_socket()
    cap_dir = Path(args.capture_dir) if args.capture_dir else (Path.cwd() / ".harness" / "desktop")
    cap_dir.mkdir(parents=True, exist_ok=True)
    try:
        import gi
        gi.require_version("Atspi", "2.0")
    except Exception:
        sys_py = "/usr/bin/python3"
        if sys.executable != sys_py and Path(sys_py).exists():
            root = str(Path(__file__).resolve().parent.parent)
            env = {**os.environ, "PYTHONPATH": root}
            cmd = [sys_py, "-m", "harness", "desktop-worker", "--socket", str(sock), "--capture-dir", str(cap_dir)]
            if args.vision:
                cmd.append("--vision")
            os.execve(sys_py, cmd, env)

    srv = DesktopWorkerServer(sock, cap_dir, vision=bool(args.vision))
    print(f"JARVIS desktop-worker listening on {sock}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
