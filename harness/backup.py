"""Consistent online SQLite backup, verification, and clean-environment restoration."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any


def _sqlite_backup(src_path: Path, dst_path: Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(src_path)) as src, sqlite3.connect(str(dst_path)) as dst:
        src.backup(dst)
        dst.execute("PRAGMA integrity_check").fetchone()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def create_backup(config: Any, out_dir: Path | str) -> dict[str, Any]:
    """Create a consistent backup of SQLite databases, skills, dynamic tools, and sanitized config."""
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    files_manifest: list[dict[str, Any]] = []

    for key, fname in (("RUNTIME_DB", "jarvis.sqlite"), ("CHECKPOINT_DB", "checkpoints.sqlite")):
        src = Path(config[key])
        if src.exists():
            dst = dest / "db" / fname
            _sqlite_backup(src, dst)
            files_manifest.append({"rel": f"db/{fname}", "sha256": _sha256_file(dst), "bytes": dst.stat().st_size})

    for key, folder in (("TOOLS_REGISTRY_DIR", "tools_registry"), ("PLUGINS_DIR", "plugins")):
        src_dir = Path(config[key])
        if src_dir.exists():
            dst_dir = dest / folder
            shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for p in sorted(dst_dir.rglob("*")):
                if p.is_file():
                    rel = str(p.relative_to(dest))
                    files_manifest.append({"rel": rel, "sha256": _sha256_file(p), "bytes": p.stat().st_size})

    ext_skills = Path(config.EXTENSION_ROOT) / "skills"
    if ext_skills.exists():
        dst_skills = dest / "skills"
        shutil.copytree(ext_skills, dst_skills, dirs_exist_ok=True)
        for p in sorted(dst_skills.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(dest))
                files_manifest.append({"rel": rel, "sha256": _sha256_file(p), "bytes": p.stat().st_size})

    # Sanitized config without API keys
    sanitized = {
        k: ("***REDACTED***" if k == "api_key" else (str(v) if isinstance(v, Path) else v))
        for k, v in config.items()
    }
    cfg_out = dest / "config.sanitized.json"
    cfg_out.write_text(json.dumps(sanitized, indent=2), encoding="utf-8")

    manifest = {
        "created_at": time.time(),
        "version": "0.3.0",
        "files": files_manifest,
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {"ok": True, "backup_dir": str(dest), "files_count": len(files_manifest)}


def verify_backup(backup_dir: Path | str) -> dict[str, Any]:
    src = Path(backup_dir)
    man_path = src / "manifest.json"
    if not man_path.exists():
        return {"ok": False, "error": "manifest.json missing"}
    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    for entry in manifest.get("files", []):
        p = src / entry["rel"]
        if not p.exists():
            errors.append(f"missing: {entry['rel']}")
            continue
        if _sha256_file(p) != entry["sha256"]:
            errors.append(f"checksum mismatch: {entry['rel']}")
            continue
        if entry["rel"].endswith(".sqlite"):
            with sqlite3.connect(str(p)) as conn:
                res = conn.execute("PRAGMA integrity_check").fetchone()
                if not res or res[0] != "ok":
                    errors.append(f"sqlite integrity_check failed: {entry['rel']}")
    return {"ok": len(errors) == 0, "checked": len(manifest.get("files", [])), "errors": errors}


def restore_backup(backup_dir: Path | str, target_root: Path | str) -> dict[str, Any]:
    check = verify_backup(backup_dir)
    if not check["ok"]:
        return {"ok": False, "error": "Backup verification failed", "details": check}
    src = Path(backup_dir)
    target = Path(target_root)
    (target / ".harness").mkdir(parents=True, exist_ok=True)
    for fname in ("jarvis.sqlite", "checkpoints.sqlite"):
        db_src = src / "db" / fname
        if db_src.exists():
            _sqlite_backup(db_src, target / ".harness" / fname)
    for folder in ("tools_registry", "plugins", "skills"):
        f_src = src / folder
        if f_src.exists():
            shutil.copytree(f_src, target / folder, dirs_exist_ok=True)
    return {"ok": True, "restored_to": str(target), "verified_files": check["checked"]}
