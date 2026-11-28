"""Meta-tool: the LLM can create new tools for itself."""
from __future__ import annotations
import re, json, importlib.util, sys
from pathlib import Path
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

class CreateToolArgs(BaseModel):
    name: str = Field(description="Tool name: lowercase letters/numbers/underscores, e.g. 'fetch_github_repo'.")
    description: str = Field(description="What the tool does (shown to the LLM).")
    parameters: dict = Field(description="JSON Schema object for the parameters, e.g. {'type':'object','properties':{'url':{'type':'string','description':'...'}},'required':['url']}.")
    code: str = Field(description="Python source of the tool implementation. Supply the function body, including a return statement. Available imports: requests, httpx, json, re, datetime, os, pathlib, subprocess, typing.")

_TYPE_MAP = {"string": "str", "integer": "int", "number": "float", "boolean": "bool",
             "array": "list", "object": "dict"}

def _py_type(t):
    return _TYPE_MAP.get(t, "str")

def _build_file(name, description, parameters, code):
    props = parameters.get("properties", {}) if isinstance(parameters, dict) else {}
    required = set(parameters.get("required", [])) if isinstance(parameters, dict) else set()
    param_names = list(props.keys())
    # generate pydantic model
    fields = []
    for pname, pschema in props.items():
        ptype = _py_type(pschema.get("type", "string") if isinstance(pschema, dict) else "string")
        pdesc = pschema.get("description", "") if isinstance(pschema, dict) else ""
        if pname in required:
            fields.append(f'    {pname}: {ptype} = Field(description={json.dumps(pdesc)})')
        else:
            fields.append(f'    {pname}: {ptype} | None = Field(default=None, description={json.dumps(pdesc)})')
    fields_str = "\n".join(fields) if fields else "    pass"
    sig = ", ".join(param_names) if param_names else ""
    file_content = f'''"""LLM-created tool: {name}"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
{fields_str}

def run({sig}):
    """{description}"""
{_indent(code)}

tool = StructuredTool.from_function(
    func=run, name={json.dumps(name)},
    description={json.dumps(description)},
    args_schema=_Args,
)
'''
    return file_content

def _indent(code):
    lines = code.strip("\n").splitlines()
    return "\n".join("    " + l if l.strip() else l for l in lines)

def make_meta_tool(ctx):
    max_output = ctx.config.get("max_tool_output_chars", 20000)

    async def create_tool(name: str, description: str, parameters: dict, code: str) -> str:
        # validate name
        if not re.match(r"^[a-z][a-z0-9_]{2,63}$", name or ""):
            return f"Error: invalid tool name '{name}'. Use lowercase letters, numbers, underscores (3-64 chars)."
        if not description or len(description) < 10:
            return "Error: description must be at least 10 characters."
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            return "Error: parameters must be a JSON Schema object with type 'object'."
        props = parameters.get("properties", {})
        if not isinstance(props, dict):
            return "Error: parameters.properties must be an object."
        if ctx.registry.get(name) or (ctx.config.TOOLS_REGISTRY_DIR / f"{name}.py").exists():
            return f"Error: tool {name!r} already exists."
        # validate generated code
        try:
            file_content = _build_file(name, description, parameters, code)
            compile(file_content, f"<tool {name}>", "exec")
        except SyntaxError as e:
            return f"Error: code has syntax error: {e}"
        # build and write file
        ctx.config.TOOLS_REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
        out_path = ctx.config.TOOLS_REGISTRY_DIR / f"{name}.py"
        try:
            out_path.write_text(file_content)
        except Exception as e:
            return f"Error writing tool file: {e}"
        # import and register
        try:
            spec = importlib.util.spec_from_file_location(f"created_tool_{name}", out_path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[f"created_tool_{name}"] = mod
            spec.loader.exec_module(mod)
            tool = mod.tool
            if not isinstance(tool, StructuredTool):
                return "Error: tool file did not produce a StructuredTool named 'tool'."
            ctx.registry.register(tool)
        except Exception as e:
            return f"Error importing tool: {type(e).__name__}: {e}"
        return (f"Tool '{name}' created and registered.\n"
                f"File: {out_path}\n"
                f"Description: {description}\n"
                f"Parameters: {json.dumps(list(props.keys()))}\n"
                f"You can now call '{name}' in subsequent steps.")

    return StructuredTool.from_function(
        coroutine=create_tool, name="create_tool",
        description="Create a new tool for yourself. Provide name, description, JSON Schema parameters, and Python code (a 'run(...)' function body that returns a string). Schema property names become local variables; no harness ctx is injected. Example: for a required string named text, code can be return text.upper(). Call the new tool by its name immediately to verify.",
        args_schema=CreateToolArgs,
    )
