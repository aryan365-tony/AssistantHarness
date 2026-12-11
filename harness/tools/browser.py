"""Playwright-backed browser automation with task-isolated contexts, network retry, dialogs, and Pi idle cleanup."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from ..ctx import get_active_task_ctx
from .desktop import DesktopImage


def find_chromium_executable() -> str | None:
    for cand in (
        os.environ.get("HARNESS_CHROMIUM_BIN", ""),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
    ):
        if cand and Path(cand).exists():
            return cand
    return None


class BrowserManager:
    """Memory-conscious Playwright Chromium controller with isolated per-task contexts and idle closing."""

    def __init__(self, profile_dir: Path | str, downloads_dir: Path | str,
                 *, headless: bool = True, idle_close_seconds: int = 120):
        self.profile_dir = Path(profile_dir)
        self.downloads_dir = Path(downloads_dir)
        self.headless = headless
        self.idle_close_seconds = max(15, int(idle_close_seconds))
        self._lock = asyncio.Lock()
        self._pw = None
        self._browser = None
        self._default_context = None
        self._task_contexts: dict[str, dict[str, Any]] = {}
        self._last_used = 0.0

    def _current_ctx_key(self) -> str:
        tctx = get_active_task_ctx()
        return tctx.browser_context_id if (tctx and tctx.browser_context_id) else "default"

    async def _ensure_context(self, ctx_key: str | None = None) -> dict[str, Any]:
        key = ctx_key or self._current_ctx_key()
        self._last_used = time.monotonic()
        if key in self._task_contexts:
            return self._task_contexts[key]

        from playwright.async_api import async_playwright

        if self._pw is None:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self.downloads_dir.mkdir(parents=True, exist_ok=True)
            self._pw = await async_playwright().start()

        exe = find_chromium_executable()
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage"]

        if key == "default":
            if self._default_context is None:
                kw: dict[str, Any] = {"headless": self.headless, "accept_downloads": True, "args": launch_args}
                if exe:
                    kw["executable_path"] = exe
                self._default_context = await self._pw.chromium.launch_persistent_context(str(self.profile_dir), **kw)
            context = self._default_context
        else:
            if self._browser is None:
                kw = {"headless": self.headless, "args": launch_args}
                if exe:
                    kw["executable_path"] = exe
                self._browser = await self._pw.chromium.launch(**kw)
            context = await self._browser.new_context(accept_downloads=True)

        def _attach_page_listeners(p, slot_ref):
            p.on("dialog", lambda d: asyncio.create_task(d.dismiss()))

            async def _on_dl(dl):
                if slot_ref.get("manual_download"):
                    return
                try:
                    dest = self.downloads_dir / dl.suggested_filename
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    await dl.save_as(str(dest))
                    slot_ref["recent_downloads"].append({
                        "saved_path": str(dest),
                        "suggested_filename": dl.suggested_filename,
                        "size_bytes": dest.stat().st_size if dest.exists() else 0,
                    })
                except Exception:
                    pass

            p.on("download", lambda dl: slot_ref["pending_dl_tasks"].append(asyncio.create_task(_on_dl(dl))))

        pages = list(context.pages)
        slot: dict[str, Any] = {
            "context": context, "pages": pages, "active_idx": 0, "persistent": key == "default",
            "recent_downloads": [], "pending_dl_tasks": [], "manual_download": False,
            "attach_fn": _attach_page_listeners,
        }
        if not pages:
            page = await context.new_page()
            _attach_page_listeners(page, slot)
            pages.append(page)
        else:
            for existing_p in pages:
                _attach_page_listeners(existing_p, slot)

        self._task_contexts[key] = slot
        return slot

    def _page(self, slot: dict[str, Any]):
        pages = slot["pages"]
        if not pages:
            raise RuntimeError("No active browser page.")
        slot["active_idx"] = max(0, min(slot["active_idx"], len(pages) - 1))
        return pages[slot["active_idx"]]

    async def close_if_idle(self) -> bool:
        async with self._lock:
            if (self._default_context is not None or self._browser is not None) and (
                time.monotonic() - self._last_used
            ) >= self.idle_close_seconds:
                await self._close_unlocked()
                return True
            return False

    async def close_task_context(self, ctx_key: str) -> None:
        async with self._lock:
            slot = self._task_contexts.pop(ctx_key, None)
            if slot and not slot.get("persistent"):
                try:
                    await slot["context"].close()
                except Exception:
                    pass

    async def _close_unlocked(self) -> None:
        for key, slot in list(self._task_contexts.items()):
            try:
                await slot["context"].close()
            except Exception:
                pass
        self._task_contexts.clear()
        self._default_context = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None

    async def close(self) -> None:
        async with self._lock:
            await self._close_unlocked()

    async def navigate(self, url: str, wait_until: str = "domcontentloaded") -> dict[str, Any]:
        async with self._lock:
            slot = await self._ensure_context()
            page = self._page(slot)
            last_err = None
            for attempt in range(2):
                try:
                    resp = await page.goto(url, wait_until=wait_until, timeout=30000)
                    return {
                        "url": page.url,
                        "title": await page.title(),
                        "status": resp.status if resp else None,
                        "tab_index": slot["active_idx"],
                        "context": self._current_ctx_key(),
                    }
                except Exception as exc:
                    last_err = exc
                    if attempt == 0:
                        await asyncio.sleep(0.5)
            raise RuntimeError(f"Browser navigation failed: {last_err}") from last_err

    async def inspect(self, max_elements: int = 40) -> dict[str, Any]:
        async with self._lock:
            slot = await self._ensure_context()
            page = self._page(slot)
            data = await page.evaluate(
                """(limit) => {
                    const out = [];
                    const els = document.querySelectorAll('a,button,input,select,textarea,[role="button"],[role="link"]');
                    for (const el of els) {
                        if (out.length >= limit) break;
                        const rect = el.getBoundingClientRect();
                        if (rect.width <= 0 && rect.height <= 0) continue;
                        const id = el.id ? '#' + el.id : '';
                        const name = el.getAttribute('name') ? `[name="${el.getAttribute('name')}"]` : '';
                        const tag = el.tagName.toLowerCase();
                        out.push({
                            tag,
                            selector: id || (tag + name) || tag,
                            text: (el.innerText || el.value || el.placeholder || el.getAttribute('aria-label') || '').trim().slice(0, 80),
                            type: el.type || '',
                            href: el.href || ''
                        });
                    }
                    return {
                        title: document.title,
                        url: location.href,
                        text_preview: (document.body ? document.body.innerText : '').slice(0, 1800),
                        elements: out
                    };
                }""",
                max_elements,
            )
            data["tab_index"] = slot["active_idx"]
            data["tabs_count"] = len(slot["pages"])
            return data

    async def act(self, action: str, selector: str | None = None,
                  value: str | None = None, timeout_ms: int = 10000) -> dict[str, Any]:
        async with self._lock:
            slot = await self._ensure_context()
            page = self._page(slot)
            act = (action or "").lower()
            before_url = page.url
            before_dl_count = len(slot.get("recent_downloads", []))
            if act == "click":
                await page.click(selector, timeout=timeout_ms)
                await asyncio.sleep(0.25)
                pending = list(slot.get("pending_dl_tasks", []))
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                    slot["pending_dl_tasks"].clear()
            elif act == "fill":
                await page.fill(selector, value or "", timeout=timeout_ms)
            elif act == "type":
                await page.type(selector, value or "", timeout=timeout_ms)
            elif act == "select":
                await page.select_option(selector, value or "", timeout=timeout_ms)
            elif act == "press":
                if selector:
                    await page.press(selector, value or "Enter", timeout=timeout_ms)
                else:
                    await page.keyboard.press(value or "Enter")
            elif act == "wait_selector":
                await page.wait_for_selector(selector, timeout=timeout_ms)
            elif act == "wait_load":
                await page.wait_for_load_state(value or "networkidle", timeout=timeout_ms)
            else:
                raise ValueError(f"Unknown browser action: {action}")
            out: dict[str, Any] = {
                "ok": True, "action": act, "url": page.url,
                "navigated": page.url != before_url, "title": await page.title(),
            }
            new_dls = slot.get("recent_downloads", [])[before_dl_count:]
            if new_dls:
                out["downloads"] = new_dls
            return out

    async def tabs(self, action: str, index: int | None = None, url: str | None = None) -> dict[str, Any]:
        async with self._lock:
            slot = await self._ensure_context()
            ctx = slot["context"]
            pages = slot["pages"]
            act = (action or "").lower()
            if act == "list":
                items = [{"index": i, "url": p.url, "title": await p.title(), "active": i == slot["active_idx"]}
                         for i, p in enumerate(pages)]
                return {"tabs": items}
            if act == "new":
                page = await ctx.new_page()
                if "attach_fn" in slot:
                    slot["attach_fn"](page, slot)
                else:
                    page.on("dialog", lambda d: asyncio.create_task(d.dismiss()))
                if url:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                pages.append(page)
                slot["active_idx"] = len(pages) - 1
                return {"tab_index": slot["active_idx"], "url": page.url}
            if act == "switch":
                if index is None or not (0 <= index < len(pages)):
                    raise ValueError("Invalid tab index.")
                slot["active_idx"] = index
                return {"tab_index": slot["active_idx"], "url": self._page(slot).url}
            if act == "close":
                idx = slot["active_idx"] if index is None else index
                if not (0 <= idx < len(pages)):
                    raise ValueError("Invalid tab index.")
                page = pages.pop(idx)
                await page.close()
                if not pages:
                    pages.append(await ctx.new_page())
                slot["active_idx"] = min(slot["active_idx"], len(pages) - 1)
                return {"tab_index": slot["active_idx"], "tabs_count": len(pages)}
            raise ValueError(f"Unknown tabs action: {action}")

    async def upload_download(self, action: str, selector: str, file_path: str | None = None) -> dict[str, Any]:
        async with self._lock:
            slot = await self._ensure_context()
            page = self._page(slot)
            act = (action or "").lower()
            if act == "upload":
                if not file_path or not Path(file_path).exists():
                    raise FileNotFoundError(f"Upload file not found: {file_path}")
                await page.set_input_files(selector, file_path)
                return {"ok": True, "uploaded": file_path, "url": page.url}
            if act == "download":
                slot["manual_download"] = True
                try:
                    async with page.expect_download(timeout=20000) as dl_info:
                        await page.click(selector)
                    dl = await dl_info.value
                finally:
                    slot["manual_download"] = False
                dest = Path(file_path) if file_path else (self.downloads_dir / dl.suggested_filename)
                dest.parent.mkdir(parents=True, exist_ok=True)
                await dl.save_as(str(dest))
                exists = dest.exists() and dest.stat().st_size >= 0
                return {"ok": exists, "saved_path": str(dest), "size_bytes": dest.stat().st_size if exists else 0,
                        "suggested_filename": dl.suggested_filename}
            raise ValueError("action must be 'upload' or 'download'")

    async def eval_js(self, script: str) -> Any:
        async with self._lock:
            slot = await self._ensure_context()
            return await self._page(slot).evaluate(script)

    async def screenshot(self, path: str | None = None, full_page: bool = False) -> Path:
        async with self._lock:
            slot = await self._ensure_context()
            out = Path(path) if path else (self.downloads_dir / f"browser-{int(time.time() * 1000)}.png")
            out.parent.mkdir(parents=True, exist_ok=True)
            await self._page(slot).screenshot(path=str(out), full_page=full_page)
            return out


class NavigateArgs(BaseModel):
    url: str
    wait_until: str = "domcontentloaded"


class InspectArgs(BaseModel):
    max_elements: int = Field(default=40, ge=5, le=120)


class BrowserActArgs(BaseModel):
    action: str = Field(description="One of: click, fill, type, select, press, wait_selector, wait_load.")
    selector: str | None = None
    value: str | None = None


class TabsArgs(BaseModel):
    action: str = Field(description="One of: list, new, switch, close.")
    index: int | None = None
    url: str | None = None


class UploadDownloadArgs(BaseModel):
    action: str = Field(description="upload or download")
    selector: str
    file_path: str | None = None


class EvalArgs(BaseModel):
    script: str


class BrowserScreenshotArgs(BaseModel):
    path: str | None = None
    full_page: bool = False


def make_browser_tools(ctx) -> tuple[BrowserManager, list[StructuredTool]]:
    base = Path(ctx.config.CHECKPOINT_DB).parent / "browser"
    idle_sec = int(ctx.config.get("browser_idle_close_seconds", 120))
    headless = not bool(os.environ.get("HARNESS_BROWSER_HEADED"))
    mgr = BrowserManager(base / "profile", base / "downloads", headless=headless, idle_close_seconds=idle_sec)

    async def browser_navigate(url: str, wait_until: str = "domcontentloaded") -> str:
        return json.dumps(await mgr.navigate(url, wait_until=wait_until), indent=2)

    async def browser_inspect(max_elements: int = 40) -> str:
        return json.dumps(await mgr.inspect(max_elements=max_elements), indent=2)

    async def browser_act(action: str, selector: str | None = None, value: str | None = None) -> str:
        return json.dumps(await mgr.act(action, selector=selector, value=value), indent=2)

    async def browser_tabs(action: str, index: int | None = None, url: str | None = None) -> str:
        return json.dumps(await mgr.tabs(action, index=index, url=url), indent=2)

    async def browser_upload_download(action: str, selector: str, file_path: str | None = None) -> str:
        return json.dumps(await mgr.upload_download(action, selector=selector, file_path=file_path), indent=2)

    async def browser_eval(script: str) -> str:
        return json.dumps({"result": await mgr.eval_js(script)}, indent=2, default=str)

    async def browser_screenshot(path: str | None = None, full_page: bool = False):
        saved = await mgr.screenshot(path=path, full_page=full_page)
        if ctx.config.get("desktop_vision", False) and ctx.llm.capabilities.vision:
            return DesktopImage(saved, f"Browser screenshot saved at {saved}")
        return json.dumps({"saved": str(saved)})

    tools = [
        StructuredTool.from_function(coroutine=browser_navigate, name="browser_navigate",
            description="Open a URL in Playwright Chromium with persistent profile.", args_schema=NavigateArgs),
        StructuredTool.from_function(coroutine=browser_inspect, name="browser_inspect",
            description="Inspect DOM text and interactive elements (buttons, inputs, links) on the active browser tab.", args_schema=InspectArgs),
        StructuredTool.from_function(coroutine=browser_act, name="browser_act",
            description="Interact with browser DOM elements: click, fill, type, select, press, wait_selector, wait_load.", args_schema=BrowserActArgs),
        StructuredTool.from_function(coroutine=browser_tabs, name="browser_tabs",
            description="Manage browser tabs: list, new, switch, close.", args_schema=TabsArgs),
        StructuredTool.from_function(coroutine=browser_upload_download, name="browser_upload_download",
            description="Upload a local file to a file input or download a file via click.", args_schema=UploadDownloadArgs),
        StructuredTool.from_function(coroutine=browser_eval, name="browser_eval",
            description="Evaluate JavaScript in the active browser page for structured extraction or inspection.", args_schema=EvalArgs),
        StructuredTool.from_function(coroutine=browser_screenshot, name="browser_screenshot",
            description="Capture a browser page screenshot to disk (and attach if vision is enabled).", args_schema=BrowserScreenshotArgs),
    ]
    return mgr, tools
