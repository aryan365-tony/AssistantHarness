"""Todo/task tracking tool (persisted to .harness/state.json)."""
from __future__ import annotations
import json
from pathlib import Path
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

class TodoArgs(BaseModel):
    action: str = Field(description="One of: add, list, update, done, clear.")
    task: str | None = Field(default=None, description="Task text (for add).")
    id: int | None = Field(default=None, description="Todo id (for update/done).")
    status: str | None = Field(default=None, description="New status: pending, in_progress, done (for update).")
    notes: str | None = Field(default=None, description="Notes to attach to the task (optional).")

def _load(state_file):
    if state_file.exists():
        try:
            return json.loads(state_file.read_text())
        except (ValueError, OSError) as exc:
            raise ValueError(f"Cannot read saved todos at {state_file}: {exc}") from exc
    return {"todos": [], "next_id": 1}

def _save(state_file, data):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temp = state_file.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2))
    temp.replace(state_file)

from ..ctx import get_active_task_ctx


def make_todo_tool(ctx):

    async def manage_todo(action: str, task=None, id=None, status=None, notes=None) -> str:
        tctx = get_active_task_ctx()
        state_file = (tctx.state_file if tctx and tctx.state_file is not None else ctx.config.STATE_FILE)
        data = _load(state_file)
        todos = data.get("todos", [])
        action = (action or "").lower()
        if action == "add":
            if not task:
                return "Error: 'task' is required for add."
            tid = data.get("next_id", 1)
            todos.append({"id": tid, "task": task, "status": "pending", "notes": notes or ""})
            data["next_id"] = tid + 1
            _save(state_file, data)
            return f"Added todo #{tid}: {task}"
        elif action == "list":
            if not todos:
                return "(no todos)"
            lines = []
            for t in todos:
                mark = {"pending": "[ ]", "in_progress": "[~]", "done": "[x]"}.get(t["status"], "[?]")
                lines.append(f"{mark} #{t['id']}: {t['task']}" + (f" ({t['notes']})" if t.get("notes") else ""))
            return "\n".join(lines)
        elif action == "update":
            if id is None:
                return "Error: 'id' is required for update."
            for t in todos:
                if t["id"] == id:
                    if status:
                        t["status"] = status
                    if notes:
                        t["notes"] = notes
                    _save(state_file, data)
                    return f"Updated todo #{id}: status={t['status']}"
            return f"Error: todo #{id} not found."
        elif action == "done":
            if id is None:
                return "Error: 'id' is required for done."
            for t in todos:
                if t["id"] == id:
                    t["status"] = "done"
                    _save(state_file, data)
                    return f"Done todo #{id}: {t['task']}"
            return f"Error: todo #{id} not found."
        elif action == "clear":
            data["todos"] = []
            data["next_id"] = 1
            _save(state_file, data)
            return "Cleared all todos."
        else:
            return f"Error: unknown action '{action}'. Use add, list, update, done, clear."

    return StructuredTool.from_function(
        coroutine=manage_todo, name="manage_todo",
        description="Manage the task todo list. Actions: add (task), list, update (id, status, notes), done (id), clear.",
        args_schema=TodoArgs,
    )
