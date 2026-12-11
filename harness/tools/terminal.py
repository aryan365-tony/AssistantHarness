"""Bounded chunk-streaming terminal engine with tmux/PTY sessions, disk artifacts, and PID-reuse safety."""
from __future__ import annotations

import asyncio
import codecs
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from ..ctx import get_active_task_ctx


class TerminalArgs(BaseModel):
    command: str = Field(description="The shell command to run.")
    timeout: int = Field(default=600, description="Max seconds to wait (default 600).")
    cwd: str | None = Field(default=None, description="Optional working directory override.")
    shell: str | None = Field(default=None, description="Optional shell binary (e.g., /bin/bash, /bin/sh).")
    background: bool = Field(default=False, description="Run detached in background and return a job_id immediately.")


class TerminalSessionArgs(BaseModel):
    action: str = Field(description="One of: create, send, read, list, close.")
    session_id: str | None = Field(default=None, description="Target session ID.")
    input_text: str | None = Field(default=None, description="Command or interactive input to send (append \\n to execute).")
    cwd: str | None = Field(default=None, description="Initial working directory for create.")
    shell: str | None = Field(default=None, description="Shell for create (default /bin/bash on Linux).")
    wait_seconds: float = Field(default=0.4, ge=0.0, le=30.0, description="Seconds to collect output after send.")


class TerminalJobsArgs(BaseModel):
    action: str = Field(description="One of: list, inspect, tail, kill, reconcile, range.")
    job_id: str | None = Field(default=None, description="Background job ID.")
    tail_lines: int = Field(default=80, ge=1, le=500, description="Number of log lines to read for tail.")
    start_byte: int = Field(default=0, ge=0, description="Start byte offset for range retrieval.")
    max_bytes: int = Field(default=8192, ge=128, le=65536, description="Max bytes for range retrieval.")


class BoundedStreamBuffer:
    """Fixed-memory chunked stream consumer backing full output to disk without OOM on 100MiB/single-line output."""

    def __init__(self, log_path: Path | None = None, *, head_bytes: int = 16384, tail_bytes: int = 16384):
        self.log_path = log_path
        self.head_bytes = max(1024, int(head_bytes))
        self.tail_bytes = max(1024, int(tail_bytes))
        self.head = bytearray()
        self.tail = bytearray()
        self.total_bytes = 0
        self.is_binary = False
        self._file = None
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._file = open(log_path, "wb")

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if not self.is_binary and b"\x00" in chunk[:1024]:
            self.is_binary = True
        self.total_bytes += len(chunk)
        if self._file is not None:
            self._file.write(chunk)
        if len(self.head) < self.head_bytes:
            take = self.head_bytes - len(self.head)
            self.head.extend(chunk[:take])
        # Rolling tail buffer bounded strictly to tail_bytes
        if len(chunk) >= self.tail_bytes:
            self.tail = bytearray(chunk[-self.tail_bytes:])
        else:
            self.tail.extend(chunk)
            excess = len(self.tail) - self.tail_bytes
            if excess > 0:
                del self.tail[:excess]

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.flush()
                self._file.close()
            finally:
                self._file = None

    def render_text(self, max_chars: int) -> str:
        if self.total_bytes == 0:
            return ""
        if self.is_binary:
            where = f" Full binary output saved to {self.log_path}." if self.log_path else ""
            return f"[binary output: {self.total_bytes} bytes.{where}]"

        dec_h = codecs.getincrementaldecoder("utf-8")(errors="replace")
        head_str = dec_h.decode(bytes(self.head), final=True)
        if self.total_bytes <= self.head_bytes and len(head_str) <= max_chars:
            return head_str

        dec_t = codecs.getincrementaldecoder("utf-8")(errors="replace")
        tail_str = dec_t.decode(bytes(self.tail), final=True)
        if self.total_bytes <= self.head_bytes + self.tail_bytes:
            # No gap between head and tail if overlap exists
            overlap = max(0, len(self.head) + len(self.tail) - self.total_bytes)
            if overlap < len(self.tail):
                combined = head_str + codecs.getincrementaldecoder("utf-8")(errors="replace").decode(bytes(self.tail[overlap:]), final=True)
                if len(combined) <= max_chars:
                    return combined

        room = max(200, (max_chars - 240) // 2)
        h_part = head_str[:room]
        t_part = tail_str[-room:]
        where = f" Full log: {self.log_path}" if self.log_path else ""
        return f"{h_part}\n[... {self.total_bytes} total bytes streamed.{where}]\n{t_part}"


def _kill_process_tree(pid: int | None, pgid: int | None = None) -> None:
    if not pid:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=5)
        except Exception:
            pass
        return
    target_pgid = pgid or pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(target_pgid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return
        if sig == signal.SIGTERM:
            time.sleep(0.15)


def _proc_start_time_ticks(pid: int | None) -> int | None:
    """Read Linux /proc/<pid>/stat field 22 (starttime) to guard against PID reuse."""
    if not pid or sys.platform == "win32":
        return None
    stat_file = Path(f"/proc/{pid}/stat")
    if not stat_file.exists():
        return None
    try:
        raw = stat_file.read_text(errors="replace")
        rparen = raw.rfind(")")
        if rparen == -1:
            return None
        rest = raw[rparen + 2:].split()
        # rest[0] is state (field 3), so field 22 is index 19
        return int(rest[19]) if len(rest) > 19 else None
    except Exception:
        return None


def _pid_alive(pid: int | None, expected_starttime: int | None = None) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        proc = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True)
        return str(pid) in (proc.stdout or "")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.exists():
        try:
            raw = stat_file.read_text(errors="replace")
            rparen = raw.rfind(")")
            rest = raw[rparen + 2:].split() if rparen != -1 else []
            if rest and rest[0] == "Z":
                return False
            if expected_starttime is not None and len(rest) > 19:
                if int(rest[19]) != int(expected_starttime):
                    return False  # PID reused by a different process!
        except Exception:
            pass
    return True


@dataclass
class PTYSession:
    session_id: str
    shell: str
    cwd: str
    pid: int
    master_fd: int | None
    process: asyncio.subprocess.Process | None = None
    buffer: str = ""
    created_at: float = field(default_factory=time.time)
    last_activity_at: float = field(default_factory=time.time)
    mode: str = "pty"  # pty | tmux | pipe
    tmux_name: str = ""
    start_ticks: int | None = None

    def read_available(self, max_bytes: int = 65536) -> str:
        if self.mode == "tmux" and self.tmux_name:
            proc = subprocess.run(
                ["tmux", "capture-pane", "-p", "-t", self.tmux_name, "-S", "-200"],
                capture_output=True, text=True, timeout=3,
            )
            text = proc.stdout or ""
            self.last_activity_at = time.time()
            return text[-max_bytes:]
        if self.master_fd is None:
            return ""
        chunks: list[bytes] = []
        while True:
            try:
                data = os.read(self.master_fd, max_bytes)
                if not data:
                    break
                chunks.append(data)
                if len(data) < max_bytes:
                    break
            except BlockingIOError:
                break
            except OSError:
                break
        if chunks:
            text = b"".join(chunks).decode("utf-8", errors="replace")
            self.buffer = (self.buffer + text)[-65536:]
            self.last_activity_at = time.time()
            return text
        return ""

    def write(self, data: str) -> None:
        if self.mode == "tmux" and self.tmux_name:
            # Send literal text, converting trailing \n to Enter
            if data.endswith("\n"):
                body = data[:-1]
                if body:
                    subprocess.run(["tmux", "send-keys", "-t", self.tmux_name, "-l", body], timeout=3)
                subprocess.run(["tmux", "send-keys", "-t", self.tmux_name, "Enter"], timeout=3)
            else:
                subprocess.run(["tmux", "send-keys", "-t", self.tmux_name, "-l", data], timeout=3)
            self.last_activity_at = time.time()
            return
        if self.master_fd is not None:
            os.write(self.master_fd, data.encode("utf-8", errors="replace"))
            self.last_activity_at = time.time()
        elif self.process is not None and self.process.stdin is not None:
            self.process.stdin.write(data.encode("utf-8", errors="replace"))
            self.last_activity_at = time.time()

    def is_alive(self) -> bool:
        if self.mode == "tmux" and self.tmux_name:
            p = subprocess.run(["tmux", "has-session", "-t", self.tmux_name], capture_output=True, timeout=2)
            return p.returncode == 0
        return _pid_alive(self.pid, self.start_ticks)

    def close(self) -> None:
        if self.mode == "tmux" and self.tmux_name:
            try:
                subprocess.run(["tmux", "kill-session", "-t", self.tmux_name], capture_output=True, timeout=3)
            except Exception:
                pass
            return
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None
        _kill_process_tree(self.pid, self.pid)


class TerminalManager:
    """Bounded async terminal execution, tmux/PTY persistent sessions, and PID-verified background jobs."""

    def __init__(self, project_root: Path | str, db: Any = None,
                 default_timeout: int = 600, max_output: int = 20000,
                 max_mem_bytes: int = 65536):
        self.project_root = Path(project_root)
        self.db = db
        self.default_timeout = int(default_timeout)
        self.max_output = int(max_output)
        self.max_mem_bytes = max(4096, int(max_mem_bytes))
        self.sessions: dict[str, PTYSession] = {}
        self._bg_procs: dict[str, asyncio.subprocess.Process] = {}
        self.logs_dir = self.project_root / ".harness" / "terminal_logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if self.db is not None:
            self.reconcile_jobs()

    def _resolve_cwd(self, cwd: str | None) -> Path:
        tctx = get_active_task_ctx()
        base = tctx.working_dir if (tctx and tctx.working_dir is not None) else self.project_root
        if not cwd:
            return base
        p = Path(cwd)
        return p if p.is_absolute() else (base / p)

    @staticmethod
    def _default_shell() -> str:
        if sys.platform == "win32":
            return os.environ.get("COMSPEC", "cmd.exe")
        for cand in ("/bin/bash", "/usr/bin/bash", "/bin/sh"):
            if Path(cand).exists():
                return cand
        return os.environ.get("SHELL", "/bin/sh")

    async def run(self, command: str, timeout: int | None = None,
                  cwd: str | None = None, shell: str | None = None,
                  background: bool = False, max_output: int | None = None) -> str:
        work_dir = self._resolve_cwd(cwd)
        if not work_dir.exists():
            return f"--- ERROR ---\nWorking directory does not exist: {work_dir}"
        if background:
            job = await self.start_background_job(command, cwd=str(work_dir), shell=shell)
            return json.dumps(job, indent=2)

        tctx = get_active_task_ctx()
        effective_timeout = max(1, min(int(timeout or self.default_timeout), 3600))
        cap = int(max_output or self.max_output)
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        if tctx and tctx.env_overrides:
            env.update(tctx.env_overrides)

        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(work_dir),
            "env": env,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
            kwargs["executable"] = shell or self._default_shell()
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        try:
            proc = await asyncio.create_subprocess_shell(command, **kwargs)
        except Exception as exc:
            return f"--- ERROR ---\n{type(exc).__name__}: {exc}"

        pgid = proc.pid if sys.platform != "win32" else None
        run_id = uuid.uuid4().hex[:10]
        out_log = self.logs_dir / f"cmd-{run_id}.stdout.log"
        err_log = self.logs_dir / f"cmd-{run_id}.stderr.log"
        half_mem = max(4096, self.max_mem_bytes // 2)
        out_buf = BoundedStreamBuffer(out_log, head_bytes=half_mem // 2, tail_bytes=half_mem // 2)
        err_buf = BoundedStreamBuffer(err_log, head_bytes=half_mem // 2, tail_bytes=half_mem // 2)

        if tctx is not None:
            tctx.cancellation.on_cancel(lambda: _kill_process_tree(proc.pid, pgid))

        async def _drain_chunks(stream, buf: BoundedStreamBuffer):
            if stream is None:
                return
            while True:
                chunk = await stream.read(8192)
                if not chunk:
                    break
                buf.feed(chunk)

        try:
            await asyncio.wait_for(
                asyncio.gather(_drain_chunks(proc.stdout, out_buf), _drain_chunks(proc.stderr, err_buf), proc.wait()),
                timeout=effective_timeout,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            _kill_process_tree(proc.pid, pgid)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
            out_buf.close()
            err_buf.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            p_out = out_buf.render_text(1500)
            p_err = err_buf.render_text(1000)
            msg = f"--- TIMEOUT after {effective_timeout}s ---\nCommand process tree was terminated."
            if p_out:
                msg += f"\n--- partial stdout ---\n{p_out}"
            if p_err:
                msg += f"\n--- partial stderr ---\n{p_err}"
            return msg
        finally:
            out_buf.close()
            err_buf.close()

        # Remove small log files to keep Raspberry Pi disk clean; retain only if output exceeded memory bound
        if out_buf.total_bytes <= self.max_mem_bytes:
            out_log.unlink(missing_ok=True)
            out_buf.log_path = None
        if err_buf.total_bytes <= self.max_mem_bytes:
            err_log.unlink(missing_ok=True)
            err_buf.log_path = None

        out = out_buf.render_text(cap)
        err = err_buf.render_text(max(500, cap // 2))
        parts = []
        if out:
            parts.append(out.rstrip("\n"))
        if err:
            parts.append(f"--- stderr ---\n{err.rstrip(chr(10))}")
        result = "\n".join(parts) if parts else "(no output)"
        result += f"\n--- exit code: {proc.returncode} ---"
        if len(result) > cap:
            half = cap // 2
            result = result[:half] + f"\n\n... [truncated: {len(result)} chars] ...\n\n" + result[-half:]
        return result

    async def start_background_job(self, command: str, cwd: str | None = None, shell: str | None = None) -> dict[str, Any]:
        job_id = f"job-{uuid.uuid4().hex[:10]}"
        work_dir = str(self._resolve_cwd(cwd))
        log_path = self.logs_dir / f"{job_id}.log"
        meta_path = self.logs_dir / f"{job_id}.meta.json"
        log_file = open(log_path, "ab")
        tctx = get_active_task_ctx()
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        if tctx and tctx.env_overrides:
            env.update(tctx.env_overrides)
        kwargs: dict[str, Any] = {
            "stdout": log_file,
            "stderr": subprocess.STDOUT,
            "stdin": asyncio.subprocess.DEVNULL,
            "cwd": work_dir,
            "env": env,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
            kwargs["executable"] = shell or self._default_shell()
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        proc = await asyncio.create_subprocess_shell(command, **kwargs)
        log_file.close()
        start_ticks = _proc_start_time_ticks(proc.pid)
        meta_path.write_text(json.dumps({
            "job_id": job_id, "pid": proc.pid, "pgid": proc.pid,
            "start_ticks": start_ticks, "command": command, "cwd": work_dir,
        }), encoding="utf-8")
        self._bg_procs[job_id] = proc
        now = time.time()
        if self.db is not None:
            self.db.execute(
                "INSERT INTO background_jobs(id, command, cwd, pid, pgid, status, log_path, started_at) "
                "VALUES (?, ?, ?, ?, ?, 'running', ?, ?)",
                (job_id, command, work_dir, proc.pid, proc.pid, str(log_path), now),
            )
        asyncio.create_task(self._watch_bg(job_id, proc))
        return {
            "job_id": job_id,
            "pid": proc.pid,
            "start_ticks": start_ticks,
            "cwd": work_dir,
            "status": "running",
            "log_path": str(log_path),
        }

    async def _watch_bg(self, job_id: str, proc: asyncio.subprocess.Process) -> None:
        code = await proc.wait()
        if self.db is not None:
            self.db.execute(
                "UPDATE background_jobs SET status='exited', exit_code=?, finished_at=? WHERE id=? AND status='running'",
                (code, time.time(), job_id),
            )

    def _meta_for_job(self, job_id: str) -> dict[str, Any]:
        p = self.logs_dir / f"{job_id}.meta.json"
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def reconcile_jobs(self) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        rows = self.db.query("SELECT * FROM background_jobs ORDER BY started_at DESC LIMIT 100")
        for r in rows:
            meta = self._meta_for_job(r["id"])
            if r["status"] == "running":
                if not _pid_alive(r.get("pid"), meta.get("start_ticks")):
                    self.db.execute(
                        "UPDATE background_jobs SET status='exited_unknown', finished_at=COALESCE(finished_at, ?) WHERE id=?",
                        (time.time(), r["id"]),
                    )
                    r["status"] = "exited_unknown"
        return rows

    def list_jobs(self) -> list[dict[str, Any]]:
        if self.db is not None:
            return self.reconcile_jobs()
        return [{
            "id": jid, "pid": proc.pid,
            "status": "running" if proc.returncode is None else "exited",
            "exit_code": proc.returncode,
        } for jid, proc in self._bg_procs.items()]

    def tail_job(self, job_id: str, lines: int = 80) -> str:
        if self.db is None:
            p = self.logs_dir / f"{job_id}.log"
        else:
            row = self.db.query_one("SELECT * FROM background_jobs WHERE id=?", (job_id,))
            if row is None:
                return f"Error: job '{job_id}' not found."
            p = Path(row["log_path"])
        if not p.exists():
            return "(log file not found)"
        # Read only tail of file if very large
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > 256_000:
                f.seek(size - 256_000)
            content = f.read().decode("utf-8", errors="replace").splitlines()
        return "\n".join(content[-lines:]) or "(empty log)"

    def read_range(self, job_id: str, start_byte: int = 0, max_bytes: int = 8192) -> dict[str, Any]:
        p = self.logs_dir / f"{job_id}.log"
        if self.db is not None:
            row = self.db.query_one("SELECT log_path FROM background_jobs WHERE id=?", (job_id,))
            if row and row.get("log_path"):
                p = Path(row["log_path"])
        if not p.exists():
            return {"error": f"Log file not found for {job_id}"}
        size = p.stat().st_size
        with open(p, "rb") as f:
            f.seek(min(start_byte, size))
            data = f.read(max_bytes)
        return {
            "job_id": job_id,
            "start_byte": start_byte,
            "bytes_read": len(data),
            "total_bytes": size,
            "text": data.decode("utf-8", errors="replace"),
        }

    async def kill_job(self, job_id: str) -> dict[str, Any]:
        proc = self._bg_procs.get(job_id)
        row = self.db.query_one("SELECT * FROM background_jobs WHERE id=?", (job_id,)) if self.db else None
        meta = self._meta_for_job(job_id)
        pid = proc.pid if proc else (row.get("pid") if row else None)
        pgid = row.get("pgid") if row else pid
        if not pid:
            return {"ok": False, "error": f"Job '{job_id}' not found."}
        if not _pid_alive(pid, meta.get("start_ticks")):
            if self.db is not None:
                self.db.execute("UPDATE background_jobs SET status='exited_unknown', finished_at=COALESCE(finished_at, ?) WHERE id=?",
                                (time.time(), job_id))
            return {"ok": False, "job_id": job_id, "error": "Process already exited or PID reused."}
        _kill_process_tree(pid, pgid)
        if proc is not None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
        if self.db is not None:
            self.db.execute("UPDATE background_jobs SET status='killed', finished_at=? WHERE id=?", (time.time(), job_id))
        return {"ok": True, "job_id": job_id, "pid": pid, "status": "killed"}

    def _discover_tmux_sessions(self) -> list[PTYSession]:
        if sys.platform == "win32" or not shutil.which("tmux"):
            return []
        proc = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}|#{session_path}"],
                              capture_output=True, text=True, timeout=2)
        if proc.returncode != 0:
            return []
        out = []
        for line in proc.stdout.splitlines():
            if line.startswith("jarvis-") and "|" in line:
                tname, cwd = line.split("|", 1)
                sid = tname.removeprefix("jarvis-")
                if sid not in self.sessions:
                    sess = PTYSession(session_id=sid, shell=self._default_shell(), cwd=cwd or str(self.project_root),
                                      pid=0, master_fd=None, mode="tmux", tmux_name=tname)
                    self.sessions[sid] = sess
                out.append(self.sessions[sid])
        return out

    def create_session(self, cwd: str | None = None, shell: str | None = None, *, prefer_tmux: bool = True) -> PTYSession:
        work_dir = str(self._resolve_cwd(cwd))
        sh = shell or self._default_shell()
        sid = f"term-{uuid.uuid4().hex[:8]}"
        if prefer_tmux and sys.platform != "win32" and shutil.which("tmux"):
            tname = f"jarvis-{sid}"
            proc = subprocess.run(
                ["tmux", "new-session", "-d", "-s", tname, "-c", work_dir, sh],
                capture_output=True, text=True, timeout=4,
            )
            if proc.returncode == 0:
                sess = PTYSession(session_id=sid, shell=sh, cwd=work_dir, pid=0, master_fd=None,
                                  mode="tmux", tmux_name=tname)
                self.sessions[sid] = sess
                time.sleep(0.1)
                return sess

        if sys.platform != "win32":
            import fcntl
            import pty
            master_fd, slave_fd = pty.openpty()
            flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
            fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            proc = subprocess.Popen(
                [sh, "-i"] if "bash" in sh else [sh],
                stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                cwd=work_dir,
                env={**os.environ, "TERM": "xterm-256color", "PS1": ""},
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)
            sess = PTYSession(
                session_id=sid, shell=sh, cwd=work_dir, pid=proc.pid, master_fd=master_fd,
                mode="pty", start_ticks=_proc_start_time_ticks(proc.pid),
            )
        else:
            proc = subprocess.Popen(
                [sh], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=work_dir, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            sess = PTYSession(session_id=sid, shell=sh, cwd=work_dir, pid=proc.pid, master_fd=None, mode="pipe")
        self.sessions[sid] = sess
        time.sleep(0.1)
        sess.read_available()
        return sess

    async def close(self) -> None:
        # Leave tmux sessions alive if detached; close raw PTY sessions
        for sid, sess in list(self.sessions.items()):
            if sess.mode != "tmux":
                sess.close()
        self.sessions.clear()


def make_terminal_tools(project_root, default_timeout: int = 600, max_output: int = 20000,
                        db: Any = None, manager: TerminalManager | None = None,
                        max_mem_bytes: int = 65536) -> tuple[TerminalManager, list[StructuredTool]]:
    mgr = manager or TerminalManager(
        project_root, db=db, default_timeout=default_timeout,
        max_output=max_output, max_mem_bytes=max_mem_bytes,
    )

    async def run_terminal(command: str, timeout: int = default_timeout,
                           cwd: str | None = None, shell: str | None = None,
                           background: bool = False) -> str:
        return await mgr.run(command, timeout=timeout, cwd=cwd, shell=shell, background=background)

    async def terminal_session(action: str, session_id: str | None = None,
                               input_text: str | None = None, cwd: str | None = None,
                               shell: str | None = None, wait_seconds: float = 0.4) -> str:
        act = (action or "").lower()
        if act == "create":
            sess = mgr.create_session(cwd=cwd, shell=shell)
            return json.dumps({
                "session_id": sess.session_id, "pid": sess.pid, "cwd": sess.cwd,
                "mode": sess.mode, "survives_restart": sess.mode == "tmux",
            })
        if act == "list":
            mgr._discover_tmux_sessions()
            items = [{
                "session_id": s.session_id, "pid": s.pid, "cwd": s.cwd,
                "alive": s.is_alive(), "mode": s.mode, "survives_restart": s.mode == "tmux",
            } for s in mgr.sessions.values()]
            return json.dumps({"sessions": items}, indent=2)
        mgr._discover_tmux_sessions()
        sess = mgr.sessions.get(session_id or "")
        if sess is None:
            return f"Error: session '{session_id}' not found. If it was a non-tmux PTY, it terminated on restart; create a new session."
        if not sess.is_alive():
            return f"Error: session '{session_id}' is no longer alive."
        if act == "send":
            if input_text is None:
                return "Error: 'input_text' is required for send."
            sess.write(input_text)
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
            out = sess.read_available()
            return out or "(no immediate output)"
        if act == "read":
            out = sess.read_available()
            return out or "(no new output)"
        if act == "close":
            sess.close()
            mgr.sessions.pop(sess.session_id, None)
            return f"Closed session {sess.session_id}."
        return f"Error: unknown action '{action}'."

    async def terminal_jobs(action: str, job_id: str | None = None, tail_lines: int = 80,
                            start_byte: int = 0, max_bytes: int = 8192) -> str:
        act = (action or "").lower()
        if act in {"list", "reconcile"}:
            return json.dumps({"jobs": mgr.list_jobs()}, indent=2)
        if not job_id:
            return "Error: 'job_id' is required."
        if act == "inspect":
            jobs = {j["id"]: j for j in mgr.list_jobs()}
            j = jobs.get(job_id)
            if not j:
                return f"Error: job '{job_id}' not found."
            j["pty_reattach_supported"] = False
            return json.dumps(j, indent=2)
        if act == "tail":
            return mgr.tail_job(job_id, lines=tail_lines)
        if act == "range":
            return json.dumps(mgr.read_range(job_id, start_byte=start_byte, max_bytes=max_bytes), indent=2)
        if act == "kill":
            return json.dumps(await mgr.kill_job(job_id), indent=2)
        return f"Error: unknown action '{action}'."

    tools = [
        StructuredTool.from_function(
            coroutine=run_terminal,
            name="terminal",
            description="Run an async shell command with bounded chunk streaming, disk logs, and process-tree cleanup.",
            args_schema=TerminalArgs,
        ),
        StructuredTool.from_function(
            coroutine=terminal_session,
            name="terminal_session",
            description="Manage persistent interactive terminal sessions (tmux when available, else POSIX PTY).",
            args_schema=TerminalSessionArgs,
        ),
        StructuredTool.from_function(
            coroutine=terminal_jobs,
            name="terminal_jobs",
            description="List, inspect, tail logs, read byte ranges, reconcile after restart, or kill background jobs.",
            args_schema=TerminalJobsArgs,
        ),
    ]
    return mgr, tools


def make_terminal_tool(project_root, default_timeout: int = 600, max_output: int = 20000):
    _, tools = make_terminal_tools(project_root, default_timeout, max_output)
    return tools[0]
