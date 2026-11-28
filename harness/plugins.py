"""Plugin system: drop Python files in plugins/ to add tools/hooks."""
from __future__ import annotations
import importlib.util, sys
from pathlib import Path

def load_plugins(ctx):
    plugins_dir = ctx.config.PLUGINS_DIR
    loaded = []
    if not plugins_dir.exists():
        return loaded
    for plugin_file in sorted(plugins_dir.rglob("*.py")):
        if plugin_file.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"plugin_{plugin_file.stem}", plugin_file)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[f"plugin_{plugin_file.stem}"] = mod
            spec.loader.exec_module(mod)
            if hasattr(mod, "register"):
                mod.register(ctx.registry, ctx)
                info = getattr(mod, "PLUGIN_INFO", {"name": plugin_file.stem})
                loaded.append(info)
            else:
                ctx.display.error(f"Plugin {plugin_file.name} has no register() function")
        except Exception as e:
            ctx.display.error(f"Plugin {plugin_file.name} failed to load: {type(e).__name__}: {e}")
    return loaded


def load_created_tools(ctx):
    for path in sorted(ctx.config.TOOLS_REGISTRY_DIR.glob("*.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"created_tool_{path.stem}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if hasattr(module, "register"):
                module.register(ctx.registry, ctx)      # tool files that need ctx.llm / ctx.display
            elif ctx.registry.get(module.tool.name) is None:
                ctx.registry.register(module.tool)
        except Exception as exc:
            ctx.display.error(f"Could not load tool {path.name}: {exc}")
