"""Controlled self-improvement: isolated staging/worktree, regression testing, artifact & rollback."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any


class SelfImprover:
    """Stages runtime code changes in an isolated copy, runs tests, and produces rollbackable upgrade artifacts."""

    def __init__(self, project_root: Path | str, artifacts_dir: Path | str):
        self.project_root = Path(project_root)
        self.artifacts_dir = Path(artifacts_dir)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    def propose_and_test(self, relative_file: str, new_content: str, *, description: str = "") -> dict[str, Any]:
        target_rel = Path(relative_file)
        if target_rel.is_absolute() or ".." in target_rel.parts:
            return {"ok": False, "error": "relative_file must stay inside project_root."}
        live_file = self.project_root / target_rel
        if not live_file.exists():
            return {"ok": False, "error": f"Target file does not exist: {relative_file}"}

        upgrade_id = f"upg-{uuid.uuid4().hex[:10]}"
        artifact_dir = self.artifacts_dir / upgrade_id
        artifact_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory() as stage_dir:
            stage = Path(stage_dir) / "repo"
            shutil.copytree(
                self.project_root,
                stage,
                ignore=shutil.ignore_patterns(".venv", ".git", ".harness", "__pycache__", "*.sqlite*", "JARVIS_UPGRADE_REVIEW.zip"),
            )
            staged_file = stage / target_rel
            staged_file.write_text(new_content, encoding="utf-8")

            t0 = time.monotonic()
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "tests", "-q"],
                cwd=str(stage),
                capture_output=True,
                text=True,
                timeout=180,
            )
            duration = round(time.monotonic() - t0, 2)

        backup_path = artifact_dir / f"{target_rel.name}.rollback"
        shutil.copy2(live_file, backup_path)
        candidate_path = artifact_dir / target_rel.name
        candidate_path.write_text(new_content, encoding="utf-8")
        manifest = {
            "upgrade_id": upgrade_id,
            "relative_file": str(target_rel),
            "description": description,
            "tests_passed": proc.returncode == 0,
            "test_duration_s": duration,
            "test_output": (proc.stdout + "\n" + proc.stderr)[-2000:],
            "backup_path": str(backup_path),
            "candidate_path": str(candidate_path),
            "applied": False,
            "created_at": time.time(),
        }
        (artifact_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest

    def apply(self, upgrade_id: str) -> dict[str, Any]:
        manifest_path = self.artifacts_dir / upgrade_id / "manifest.json"
        if not manifest_path.exists():
            return {"ok": False, "error": f"Upgrade {upgrade_id} not found."}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not manifest.get("tests_passed"):
            return {"ok": False, "error": "Refusing to apply an upgrade whose regression tests failed."}
        live_file = self.project_root / manifest["relative_file"]
        shutil.copy2(manifest["candidate_path"], live_file)
        manifest["applied"] = True
        manifest["applied_at"] = time.time()
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return {"ok": True, "upgrade_id": upgrade_id, "file": str(live_file)}

    def rollback(self, upgrade_id: str) -> dict[str, Any]:
        manifest_path = self.artifacts_dir / upgrade_id / "manifest.json"
        if not manifest_path.exists():
            return {"ok": False, "error": f"Upgrade {upgrade_id} not found."}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        live_file = self.project_root / manifest["relative_file"]
        shutil.copy2(manifest["backup_path"], live_file)
        manifest["applied"] = False
        manifest["rolled_back_at"] = time.time()
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return {"ok": True, "upgrade_id": upgrade_id, "restored": str(live_file)}
