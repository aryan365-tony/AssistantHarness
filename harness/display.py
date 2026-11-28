"""Rich-based display: thinking stream, tool calls, results, agent banners."""
from __future__ import annotations
import time
from rich.console import Console
from rich.panel import Panel
from rich.markdown import Markdown
from rich.live import Live
from rich.text import Text

class Display:
    def __init__(self, show_reasoning: bool = True, stream_reasoning: bool = True):
        self.console = Console()
        self.show_reasoning = show_reasoning
        self.stream_reasoning = stream_reasoning
        self._live: Live | None = None
        self._buf = ""
        self._last_update = 0.0
        self._reasoning_total = 0

    # ---- reasoning stream ----
    async def reasoning_delta(self, r: str):
        if not self.show_reasoning:
            return
        self._buf = (self._buf + r)[-1800:]
        self._reasoning_total += len(r)
        if not self.stream_reasoning:
            return
        now = time.time()
        if now - self._last_update < 0.08:
            return
        self._last_update = now
        self._render_live()

    def _render_live(self):
        if self._live is None:
            self._live = Live(Panel(Text(self._buf[-1800:]), title="💭 Thinking", border_style="dim"),
                              console=self.console, refresh_per_second=12, transient=True)
            self._live.start()
        else:
            self._live.update(Panel(Text(self._buf[-1800:]), title="💭 Thinking", border_style="dim"))

    def finish_reasoning(self):
        if self._live is not None:
            self._live.stop()
            self._live = None
        if self.show_reasoning and self._buf:
            self.console.print(Panel(Text(self._buf[-1800:]), title="💭 Thinking", border_style="dim", padding=(0, 1)))
        self._buf = ""
        self._reasoning_total = 0

    # ---- tool display ----
    def tool_call(self, name: str, args: dict, agent: str = "orchestrator"):
        arg_str = ", ".join(f"{k}={repr(v)[:120]}" for k, v in args.items())
        self.console.print(Panel(Text(f"{name}({arg_str})"),
                                 title=f"🔧 [{agent}] tool call", border_style="cyan", padding=(0, 1)))

    def tool_result(self, name: str, result: str, agent: str = "orchestrator", elapsed: float = 0):
        preview = result if len(result) <= 1500 else result[:1500] + f"\n... [{len(result)} chars total]"
        self.console.print(Panel(Text(preview), title=f"{agent} · {name} · {elapsed:.2f}s", border_style="green", padding=(0, 1)))

    def agent_banner(self, role: str, task: str):
        self.console.print(Panel(f"[bold]{task[:400]}[/bold]",
                                 title=f"🤖 Sub-agent: {role}", border_style="magenta", padding=(0, 1)))

    def agent_result(self, role: str, summary: str):
        preview = summary if len(summary) <= 2000 else summary[:2000] + "\n..."
        self.console.print(Panel(preview, title=f"✅ [{role}] sub-agent done", border_style="green", padding=(0, 1)))

    def info(self, msg: str):
        self.console.print(f"[dim]{msg}[/dim]")

    def error(self, msg: str):
        self.console.print(f"[bold red]✗ {msg}[/bold red]")

    def final_answer(self, text: str):
        self.console.print(Panel(Markdown(text), title="🏁 Final Answer", border_style="bright_green", padding=(1, 2)))

    def task_start(self, task: str):
        self.console.print(Panel(f"[bold]{task}[/bold]", title="🎯 Task", border_style="bright_blue", padding=(0, 1)))
