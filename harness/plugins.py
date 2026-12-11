"""Plugin system: modular drop-in plugins with reload support and duplicate conflict handling."""
from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

from .tools.registry import ToolMetadata

_LEGACY_DUPLICATE_TOOLS = {
    "file_read", "file_write", "file_edit", "terminal_run", "repo_search",
    "list_skills", "read_skill",
}


def load_plugins(ctx):
    plugins_dir = ctx.config.PLUGINS_DIR
    loaded = []
    if not plugins_dir.exists():
        return loaded
    for plugin_file in sorted(plugins_dir.rglob("*.py")):
        if plugin_file.name.startswith("_"):
            continue
        mod_name = f"plugin_{plugin_file.stem}"
        try:
            before = set(ctx.registry.names())
            importlib.invalidate_caches()
            spec = importlib.util.spec_from_file_location(mod_name, plugin_file)
            mod = importlib.util.module_from_spec(spec)
            mod.__file__ = str(plugin_file)
            sys.modules[mod_name] = mod
            code = compile(plugin_file.read_text(encoding="utf-8"), str(plugin_file), "exec")
            exec(code, mod.__dict__)
            if hasattr(mod, "register"):
                mod.register(ctx.registry, ctx)
                added = sorted(set(ctx.registry.names()) - before)
                for tool_name in added:
                    meta = ctx.registry.metadata_for(tool_name)
                    if meta:
                        meta.source = "plugin"
                        meta.category = "plugin" if meta.category == "general" else meta.category
                info = dict(getattr(mod, "PLUGIN_INFO", {"name": plugin_file.stem}))
                info["module"] = mod_name
                info["tools"] = added
                loaded.append(info)
            else:
                ctx.display.error(f"Plugin {plugin_file.name} has no register() function")
        except Exception as e:
            ctx.display.error(f"Plugin {plugin_file.name} failed to load: {type(e).__name__}: {e}")
    return loaded


def reload_plugins(ctx):
    """Unload previously registered plugin tools and reload plugins cleanly."""
    for info in getattr(ctx, "loaded_plugins", []):
        mod_name = info.get("module")
        mod = sys.modules.get(mod_name) if mod_name else None
        if mod is not None and hasattr(mod, "unregister"):
            try:
                mod.unregister(ctx.registry, ctx)
            except Exception:
                pass
        for tname in info.get("tools", []):
            ctx.registry.unregister(tname)
    ctx.loaded_plugins = load_plugins(ctx)
    return ctx.loaded_plugins


def load_created_tools(ctx, *, include_legacy_duplicates: bool = True):
    tools_dir = ctx.config.TOOLS_REGISTRY_DIR
    if not tools_dir.exists():
        return
    for path in sorted(tools_dir.glob("*.py")):
        if path.name.startswith("_"):
            continue
        if not include_legacy_duplicates and path.stem in _LEGACY_DUPLICATE_TOOLS:
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"created_tool_{path.stem}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if hasattr(module, "register"):
                module.register(ctx.registry, ctx)
            elif ctx.registry.get(module.tool.name) is None:
                meta = ToolMetadata(
                    name=module.tool.name,
                    description=module.tool.description or "",
                    category="custom",
                    source="created",
                )
                ctx.registry.register(module.tool, metadata=meta)
        except Exception as exc:
            ctx.display.error(f"Could not load tool {path.name}: {exc}")
