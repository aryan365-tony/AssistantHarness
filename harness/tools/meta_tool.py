"""Meta-tool lifecycle: create, test, version, rollback, and inspect dynamic Python tools."""
from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .registry import ToolMetadata


class CreateToolArgs(BaseModel):
    name: str = Field(description="Tool name: lowercase letters/numbers/underscores, e.g. 'fetch_github_repo'.")
    description: str = Field(description="What the tool does (shown to the LLM).")
    parameters: dict = Field(description="JSON Schema object for the parameters.")
    code: str = Field(description="Python source of the tool implementation body inside run(...).")
    test_code: str | None = Field(default=None, description="Optional pytest test function(s) importing 'tool' or 'run' from the module.")
    dependencies: list[str] | None = Field(default=None, description="Optional Python module names required by this tool.")
    category: str = Field(default="custom", description="Capability category.")


class ManageToolArgs(BaseModel):
    action: str = Field(description="One of: versions, rollback, inspect, unregister.")
    name: str = Field(description="Tool name.")
    version: int | None = Field(default=None, description="Target version number for rollback.")


_TYPE_MAP = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
}


def _py_type(t):
    return _TYPE_MAP.get(t, "str")


def _indent(code: str) -> str:
    lines = code.strip("\n").splitlines()
    return "\n".join("    " + l if l.strip() else l for l in lines)


def _build_file(name: str, description: str, parameters: dict, code: str) -> str:
    props = parameters.get("properties", {}) if isinstance(parameters, dict) else {}
    required = set(parameters.get("required", [])) if isinstance(parameters, dict) else set()
    param_names = list(props.keys())
    fields = []
    for pname, pschema in props.items():
        ptype = _py_type(pschema.get("type", "string") if isinstance(pschema, dict) else "string")
        pdesc = pschema.get("description", "") if isinstance(pschema, dict) else ""
        if pname in required:
            fields.append(f"    {pname}: {ptype} = Field(description={json.dumps(pdesc)})")
        else:
            fields.append(f"    {pname}: {ptype} | None = Field(default=None, description={json.dumps(pdesc)})")
    fields_str = "\n".join(fields) if fields else "    pass"
    sig = ", ".join(param_names) if param_names else ""
    body = code
    try:
        tree = ast.parse(code)
        has_top_return = any(isinstance(n, ast.Return) for n in tree.body)
        fn_names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
        if not has_top_return:
            if "run" in fn_names:
                body = f"{code.rstrip()}\nreturn run({sig})"
            elif name in fn_names:
                body = f"{code.rstrip()}\nreturn {name}({sig})"
    except SyntaxError:
        pass
    return f'''"""LLM-created tool: {name}"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
{fields_str}

def run({sig}):
    """{description}"""
{_indent(body)}

tool = StructuredTool.from_function(
    func=run, name={json.dumps(name)},
    description={json.dumps(description)},
    args_schema=_Args,
)
'''


def _check_dependencies(deps: list[str] | None) -> list[str]:
    missing = []
    for dep in deps or []:
        mod_name = dep.split("[")[0].split(">=")[0].split("==")[0].strip().replace("-", "_")
        if mod_name and importlib.util.find_spec(mod_name) is None:
            missing.append(dep)
    return missing


def _run_tool_tests(tool_path: Path, name: str, test_code: str | None) -> tuple[bool, str]:
    """Run user-supplied pytest tests or a baseline import/schema smoke check in an isolated subprocess."""
    with tempfile.TemporaryDirectory() as tmp:
        test_file = Path(tmp) / f"test_{name}.py"
        if test_code and test_code.strip():
            # Expose 'tool.py' in tmp dir in case LLM writes `from tool import run`
            (Path(tmp) / "tool.py").write_text(
                f"import importlib, importlib.util\n"
                f"importlib.invalidate_caches()\n"
                f"_spec = importlib.util.spec_from_file_location('target_tool', {str(tool_path)!r})\n"
                f"_mod = importlib.util.module_from_spec(_spec)\n"
                f"_spec.loader.exec_module(_mod)\n"
                f"run = _mod.run\n"
                f"tool = _mod.tool\n",
                encoding="utf-8",
            )
            harness_header = (
                f"import sys, importlib, importlib.util\n"
                f"sys.path.insert(0, {str(tmp)!r})\n"
                f"importlib.invalidate_caches()\n"
                f"spec = importlib.util.spec_from_file_location('target_tool', {str(tool_path)!r})\n"
                f"mod = importlib.util.module_from_spec(spec)\n"
                f"spec.loader.exec_module(mod)\n"
                f"run = mod.run\n"
                f"tool = mod.tool\n\n"
            )
            test_file.write_text(harness_header + test_code, encoding="utf-8")
            cmd = [sys.executable, "-B", "-m", "pytest", str(test_file), "-q"]
        else:
            test_file.write_text(
                f"import importlib, importlib.util\n"
                f"importlib.invalidate_caches()\n"
                f"from langchain_core.tools import StructuredTool\n"
                f"spec = importlib.util.spec_from_file_location('target_tool', {str(tool_path)!r})\n"
                f"mod = importlib.util.module_from_spec(spec)\n"
                f"spec.loader.exec_module(mod)\n"
                f"assert isinstance(mod.tool, StructuredTool)\n"
                f"assert mod.tool.name == {name!r}\n",
                encoding="utf-8",
            )
            cmd = [sys.executable, "-B", str(test_file)]
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
        out = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, out[:1500]


def make_meta_tool(ctx):
    def _next_version(name: str) -> int:
        db = getattr(ctx, "db", None)
        if db is None:
            return 1
        row = db.query_one("SELECT MAX(version) AS v FROM tool_versions WHERE tool_name=?", (name,))
        return int((row["v"] if row else 0) or 0) + 1

    def _record_version(name: str, version: int, path: Path, backup: str, content: str,
                        meta: dict[str, Any], tests_passed: bool) -> None:
        db = getattr(ctx, "db", None)
        if db is None:
            return
        checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        db.execute("UPDATE tool_versions SET active=0 WHERE tool_name=?", (name,))
        db.execute(
            "INSERT INTO tool_versions(tool_name, version, file_path, backup_path, checksum, metadata, tests_passed, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (name, version, str(path), backup, checksum, json.dumps(meta), 1 if tests_passed else 0, time.time()),
        )

    async def create_tool(
        name: str,
        description: str,
        parameters: dict,
        code: str,
        test_code: str | None = None,
        dependencies: list[str] | None = None,
        category: str = "custom",
    ) -> str:
        if not re.match(r"^[a-z][a-z0-9_]{2,63}$", name or ""):
            return f"Error: invalid tool name '{name}'. Use lowercase letters, numbers, underscores (3-64 chars)."
        if not description or len(description) < 10:
            return "Error: description must be at least 10 characters."
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            return "Error: parameters must be a JSON Schema object with type 'object'."
        props = parameters.get("properties", {})
        if not isinstance(props, dict):
            return "Error: parameters.properties must be an object."

        missing_deps = _check_dependencies(dependencies)
        if missing_deps:
            return f"Error: missing Python dependencies for '{name}': {', '.join(missing_deps)}"

        existing_file = ctx.config.TOOLS_REGISTRY_DIR / f"{name}.py"
        updating = existing_file.exists() or ctx.registry.get(name) is not None
        if updating and not existing_file.exists():
            return f"Error: builtin/plugin tool {name!r} already exists and cannot be overwritten."

        try:
            file_content = _build_file(name, description, parameters, code)
            compile(file_content, f"<tool {name}>", "exec")
        except SyntaxError as e:
            return f"Error: code has syntax error: {e}"

        ctx.config.TOOLS_REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
        versions_dir = ctx.config.TOOLS_REGISTRY_DIR / ".versions" / name
        versions_dir.mkdir(parents=True, exist_ok=True)

        version = _next_version(name)
        backup_path = ""
        if existing_file.exists():
            backup_file = versions_dir / f"v{max(1, version - 1)}.backup.py"
            shutil.copy2(existing_file, backup_file)
            backup_path = str(backup_file)

        # Stage and test BEFORE activating
        staged = versions_dir / f"v{version}.py"
        staged.write_text(file_content, encoding="utf-8")
        ok, test_out = _run_tool_tests(staged, name, test_code)
        if not ok:
            staged.unlink(missing_ok=True)
            return f"Error: tool '{name}' failed verification tests and was NOT registered:\n{test_out}"

        existing_file.write_text(file_content, encoding="utf-8")
        old_dont = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            importlib.invalidate_caches()
            spec = importlib.util.spec_from_file_location(f"created_tool_{name}", existing_file)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[f"created_tool_{name}"] = mod
            spec.loader.exec_module(mod)
            tool = mod.tool
            if not isinstance(tool, StructuredTool):
                raise TypeError("tool file did not produce a StructuredTool named 'tool'")
            meta = ToolMetadata(
                name=name,
                version=f"{version}.0.0",
                description=description,
                dependencies=tuple(dependencies or ()),
                category=category or "custom",
                verification_method="pytest" if test_code else "import_smoke",
                source="created",
            )
            ctx.registry.register(tool, metadata=meta, replace=updating)
            ctx.registry.activate([name])
            _record_version(name, version, existing_file, backup_path, file_content, meta.to_dict(), True)
        except Exception as e:
            if backup_path and Path(backup_path).exists():
                shutil.copy2(backup_path, existing_file)
            else:
                existing_file.unlink(missing_ok=True)
            return f"Error importing tool (rolled back): {type(e).__name__}: {e}"
        finally:
            sys.dont_write_bytecode = old_dont

        return (
            f"Tool '{name}' v{version} tested, created, and registered.\n"
            f"File: {existing_file}\n"
            f"Verification: passed ({'pytest' if test_code else 'smoke check'})\n"
            f"Parameters: {json.dumps(list(props.keys()))}\n"
            f"You can now call '{name}' in subsequent steps."
        )

    return StructuredTool.from_function(
        coroutine=create_tool,
        name="create_tool",
        description=(
            "Create or update a Python tool. Supply name, description, JSON Schema parameters, Python body, "
            "and optional test_code/dependencies. Tests run before registration; failures roll back automatically."
        ),
        args_schema=CreateToolArgs,
    )


def make_manage_tool_lifecycle(ctx):
    async def manage_tool(action: str, name: str, version: int | None = None) -> str:
        action = (action or "").lower()
        db = getattr(ctx, "db", None)
        tool_file = ctx.config.TOOLS_REGISTRY_DIR / f"{name}.py"
        versions_dir = ctx.config.TOOLS_REGISTRY_DIR / ".versions" / name

        if action == "inspect":
            meta = ctx.registry.metadata_for(name)
            return json.dumps(meta.to_dict(), indent=2) if meta else f"Tool '{name}' is not registered."
        if action == "versions":
            if db is None:
                files = sorted(p.name for p in versions_dir.glob("*.py")) if versions_dir.exists() else []
                return json.dumps({"tool": name, "files": files})
            rows = db.query(
                "SELECT version, checksum, tests_passed, active, created_at FROM tool_versions "
                "WHERE tool_name=? ORDER BY version DESC",
                (name,),
            )
            return json.dumps({"tool": name, "versions": rows}, indent=2)
        if action == "rollback":
            if version is None:
                return "Error: 'version' is required for rollback."
            target = versions_dir / f"v{version}.py"
            if not target.exists():
                return f"Error: version v{version} not found for '{name}'."
            shutil.copy2(target, tool_file)
            old_dont = sys.dont_write_bytecode
            sys.dont_write_bytecode = True
            try:
                importlib.invalidate_caches()
                spec = importlib.util.spec_from_file_location(f"created_tool_{name}", tool_file)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[f"created_tool_{name}"] = mod
                spec.loader.exec_module(mod)
                ctx.registry.register(mod.tool, replace=True)
            finally:
                sys.dont_write_bytecode = old_dont
            if db is not None:
                db.execute("UPDATE tool_versions SET active=(version=?) WHERE tool_name=?", (version, name))
            return f"Rolled back '{name}' to v{version} and reloaded."
        if action == "unregister":
            ctx.registry.unregister(name)
            return f"Unregistered '{name}'."
        return f"Error: unknown action '{action}'. Use versions, rollback, inspect, unregister."

    return StructuredTool.from_function(
        coroutine=manage_tool,
        name="manage_tool",
        description="Inspect versions, rollback, or unregister dynamically created tools.",
        args_schema=ManageToolArgs,
    )
