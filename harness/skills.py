"""Persistent executable skill library with workflow execution, verification, and metrics."""
from __future__ import annotations

import json
import platform
import time
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .contracts import classify_tool_output


def skills_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "skills"


def _skill_roots(project_root: Path | None = None) -> list[Path]:
    roots = [skills_dir()]
    if project_root:
        local = Path(project_root) / ".harness" / "skills"
        if local.exists():
            roots.append(local)
    return roots


def _parse_skill_md(sk_path: Path, name: str) -> dict[str, Any]:
    text = sk_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    title = lines[0].lstrip("# ").strip() if lines else name
    trigger = ""
    version = 1
    prerequisites = ""
    for line in lines:
        low = line.lower()
        if "trigger" in low and not trigger:
            trigger = line.split(":", 1)[-1].strip()
        elif low.startswith("version:"):
            try:
                version = int(line.split(":", 1)[-1].strip().lstrip("v"))
            except ValueError:
                pass
        elif low.startswith("prerequisites:"):
            prerequisites = line.split(":", 1)[-1].strip()
    wf_path = sk_path.with_name("workflow.json")
    return {
        "name": name,
        "title": title,
        "trigger": trigger,
        "version": version,
        "prerequisites": prerequisites,
        "executable": wf_path.exists(),
        "path": str(sk_path),
    }


def list_skills(project_root: Path | None = None) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for root in _skill_roots(project_root):
        if not root.exists():
            continue
        for sub in sorted(root.iterdir()):
            sk = sub / "SKILL.md"
            if sub.is_dir() and sk.exists():
                seen[sub.name] = _parse_skill_md(sk, sub.name)
    return [seen[k] for k in sorted(seen)]


def skills_context(project_root: Path | None = None) -> str:
    skills = list_skills(project_root)
    if not skills:
        return ""
    lines = ["Available skills (call skill_run for executable workflows or read_skill before acting):"]
    for s in skills:
        tag = " [executable]" if s.get("executable") else ""
        lines.append(f"- {s['name']}{tag}: {s['trigger'] or s['title']}")
    return "\n".join(lines)


class SkillLibrary:
    """Manages versioned skills, executable workflow.json pipelines, and SQLite statistics."""

    def __init__(self, db: Any = None, project_root: Path | None = None):
        self.db = db
        self.project_root = project_root

    def list(self) -> list[dict[str, Any]]:
        items = list_skills(self.project_root)
        if self.db is None:
            return items
        metrics = {r["skill_name"]: r for r in self.db.query("SELECT * FROM skills_metrics")}
        for item in items:
            m = metrics.get(item["name"])
            if m:
                ex = int(m["executions"] or 0)
                succ = int(m["successes"] or 0)
                item["metrics"] = {
                    "executions": ex,
                    "success_rate": round(succ / ex, 3) if ex else None,
                    "avg_duration_s": round(float(m["total_duration"] or 0.0) / ex, 2) if ex else None,
                    "last_success_at": m["last_success_at"],
                    "environment": m["environment"],
                }
        return items

    def read(self, name: str) -> str:
        for item in list_skills(self.project_root):
            if item["name"] == name:
                return Path(item["path"]).read_text(encoding="utf-8", errors="replace")
        return f"Error: skill '{name}' not found."

    def record_execution(self, skill_name: str, success: bool, duration_s: float,
                         failure_pattern: str = "", environment: str | None = None) -> None:
        if self.db is None:
            return
        env = environment or f"{platform.system().lower()}-{platform.machine().lower()}"
        now = time.time()
        row = self.db.query_one("SELECT * FROM skills_metrics WHERE skill_name=?", (skill_name,))
        if row is None:
            patterns = [failure_pattern[:160]] if (not success and failure_pattern) else []
            self.db.execute(
                "INSERT INTO skills_metrics(skill_name, version, executions, successes, failures, "
                "total_duration, last_success_at, last_failure_at, environment, failure_patterns) "
                "VALUES (?, 1, 1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    skill_name, 1 if success else 0, 0 if success else 1,
                    float(duration_s), now if success else None, None if success else now,
                    env, json.dumps(patterns),
                ),
            )
            return
        patterns = json.loads(row["failure_patterns"] or "[]")
        if not success and failure_pattern:
            p = failure_pattern[:160]
            if p not in patterns:
                patterns = (patterns + [p])[-10:]
        self.db.execute(
            "UPDATE skills_metrics SET executions=executions+1, successes=successes+?, "
            "failures=failures+?, total_duration=total_duration+?, "
            "last_success_at=COALESCE(?, last_success_at), "
            "last_failure_at=COALESCE(?, last_failure_at), "
            "environment=?, failure_patterns=? WHERE skill_name=?",
            (
                1 if success else 0, 0 if success else 1, float(duration_s),
                now if success else None, None if success else now,
                env, json.dumps(patterns), skill_name,
            ),
        )

    def save_skill(
        self,
        name: str,
        title: str,
        trigger: str,
        steps: list[str],
        verification: str,
        failure_modes: list[str] | None = None,
        *,
        candidate: bool = False,
        workflow: list[dict[str, Any]] | None = None,
        required_inputs: list[str] | None = None,
    ) -> Path:
        base = (Path(self.project_root) / ".harness" / "skills") if self.project_root else skills_dir()
        target_dir = base / name
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = "SKILL.candidate.md" if candidate else "SKILL.md"
        out = target_dir / filename
        body = [
            f"# {title}",
            f"Trigger: {trigger}",
            "Version: 1",
            "",
            "## Steps",
            *[f"{i}. {s}" for i, s in enumerate(steps, 1)],
            "",
            "## Verification",
            verification,
        ]
        if failure_modes:
            body.extend(["", "## Known Failure Modes", *[f"- {f}" for f in failure_modes]])
        out.write_text("\n".join(body) + "\n", encoding="utf-8")
        if workflow is not None and not candidate:
            wf_file = target_dir / "workflow.json"
            wf_file.write_text(json.dumps({
                "name": name,
                "version": 1,
                "required_inputs": required_inputs or [],
                "steps": workflow,
                "verification": verification,
            }, indent=2), encoding="utf-8")
        return out

    async def execute_skill(self, name: str, inputs: dict[str, Any], registry: Any) -> dict[str, Any]:
        """Deterministically execute an executable skill's workflow.json without extra LLM planning turns."""
        info = next((s for s in list_skills(self.project_root) if s["name"] == name), None)
        if info is None:
            return {"ok": False, "error": f"Skill '{name}' not found."}
        wf_path = Path(info["path"]).with_name("workflow.json")
        if not wf_path.exists():
            return {"ok": False, "error": f"Skill '{name}' has no executable workflow.json; call read_skill instead."}
        wf = json.loads(wf_path.read_text(encoding="utf-8"))
        for req in wf.get("required_inputs", []):
            if req not in inputs:
                return {"ok": False, "error": f"Missing required input '{req}' for skill '{name}'."}

        t0 = time.monotonic()
        ctx_vars = {k: str(v) for k, v in inputs.items()}
        step_outputs = []
        for idx, step in enumerate(wf.get("steps", []), 1):
            tool_name = step.get("tool", "")
            tool = registry.get(tool_name)
            if tool is None:
                dur = time.monotonic() - t0
                self.record_execution(name, False, dur, failure_pattern=f"missing tool {tool_name}")
                return {"ok": False, "error": f"Required tool '{tool_name}' not registered."}

            raw_args = step.get("args", {})
            rendered_args = {}
            for ak, av in raw_args.items():
                if isinstance(av, str):
                    for vk, vv in ctx_vars.items():
                        av = av.replace("{" + vk + "}", vv)
                rendered_args[ak] = av

            raw_res = await tool.ainvoke(rendered_args)
            res_text = raw_res if isinstance(raw_res, str) else json.dumps(raw_res)
            env = classify_tool_output(tool_name, res_text)
            step_outputs.append({"step": idx, "tool": tool_name, "status": env.status, "output": res_text[:800]})
            if not env.ok:
                dur = time.monotonic() - t0
                self.record_execution(name, False, dur, failure_pattern=env.error or f"step {idx} failed")
                return {"ok": False, "skill": name, "failed_step": idx, "error": env.error, "steps": step_outputs}
            if step.get("save_as"):
                ctx_vars[step["save_as"]] = res_text

        dur = time.monotonic() - t0
        self.record_execution(name, True, dur)
        return {"ok": True, "skill": name, "duration_s": round(dur, 3), "steps": step_outputs}


class SaveSkillArgs(BaseModel):
    name: str = Field(description="Kebab-case skill name.")
    title: str = Field(description="Skill title.")
    trigger: str = Field(description="When to use this skill.")
    steps: list[str] = Field(description="Ordered workflow steps.")
    verification: str = Field(description="How to verify the workflow succeeded.")
    failure_modes: list[str] | None = Field(default=None, description="Known failure patterns to avoid.")
    candidate: bool = Field(default=False, description="Write as candidate update instead of overwriting active SKILL.md.")
    workflow: list[dict[str, Any]] | None = Field(default=None, description="Optional executable tool steps [{'tool':..., 'args':{...}}].")
    required_inputs: list[str] | None = Field(default=None, description="Required input keys for executable workflow.")


class RunSkillArgs(BaseModel):
    name: str = Field(description="Executable skill name.")
    inputs: dict[str, Any] = Field(default_factory=dict, description="Input dictionary for workflow templates.")


def make_skill_tools(ctx) -> list[StructuredTool]:
    lib = SkillLibrary(getattr(ctx, "db", None), getattr(ctx.config, "PROJECT_ROOT", None))

    def skill_record_outcome(skill_name: str, success: bool, duration_seconds: float = 0.0, notes: str = "") -> str:
        lib.record_execution(skill_name, success, duration_seconds, failure_pattern="" if success else notes)
        return json.dumps({"skill": skill_name, "recorded": True, "success": success})

    def skill_save(
        name: str, title: str, trigger: str, steps: list[str], verification: str,
        failure_modes: list[str] | None = None, candidate: bool = False,
        workflow: list[dict[str, Any]] | None = None, required_inputs: list[str] | None = None,
    ) -> str:
        path = lib.save_skill(
            name, title, trigger, steps, verification, failure_modes,
            candidate=candidate, workflow=workflow, required_inputs=required_inputs,
        )
        return f"Saved {'candidate ' if candidate else ''}skill '{name}' to {path}"

    async def skill_run(name: str, inputs: dict[str, Any] | None = None) -> str:
        res = await lib.execute_skill(name, inputs or {}, ctx.registry)
        return json.dumps(res, indent=2)

    class OutcomeArgs(BaseModel):
        skill_name: str
        success: bool
        duration_seconds: float = 0.0
        notes: str = ""

    return [
        StructuredTool.from_function(
            func=skill_save,
            name="skill_save",
            description="Create or propose a candidate update to a reusable (optionally executable) multi-step skill.",
            args_schema=SaveSkillArgs,
        ),
        StructuredTool.from_function(
            coroutine=skill_run,
            name="skill_run",
            description="Execute a deterministic executable skill workflow.json directly without extra planning turns.",
            args_schema=RunSkillArgs,
        ),
        StructuredTool.from_function(
            func=skill_record_outcome,
            name="skill_record_outcome",
            description="Record whether a skill execution succeeded or failed to improve future workflow selection.",
            args_schema=OutcomeArgs,
        ),
    ]
