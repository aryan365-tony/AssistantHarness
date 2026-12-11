"""LangChain schemas for desktop computer-use (Windows UIA, Linux AT-SPI, or graphical desktop-worker IPC)."""
from __future__ import annotations

import json
import sys
from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .desktop import DesktopSession, UIAWorker


class ObserveArgs(BaseModel):
    role_filter: str | None = Field(default=None, description='Optional role filter (e.g., Button, Edit, MenuItem).')
    query: str | None = Field(default=None, description='Optional case-insensitive text filter on name/value.')


class ActionArgs(BaseModel):
    snapshot: str = Field(description='Snapshot token returned by the last desktop tool.')
    action: Literal['click', 'type', 'focus', 'toggle', 'select', 'expand', 'collapse',
                    'scroll_into_view', 'scroll_up', 'scroll_down', 'key', 'click_xy']
    element: str | None = Field(default=None, description='Current element ID. Omit for key or click_xy.')
    value: str | None = Field(default=None, max_length=4000, description='Replacement text or key chord.')
    x: int | None = Field(default=None, description='Image-relative x coordinate for click_xy.')
    y: int | None = Field(default=None, description='Image-relative y coordinate for click_xy.')
    screenshot_id: str | None = Field(default=None, description='Current screenshot ID for click_xy.')


class WaitArgs(BaseModel):
    text: str = Field(min_length=1, max_length=200, description='Wait for this text in an accessible name or value.')
    timeout: float = Field(default=4, gt=0, le=12, description='Maximum polling interval in seconds.')


class ScreenshotArgs(BaseModel):
    snapshot: str = Field(description='Current snapshot token from desktop_observe or desktop_act.')
    annotate: bool = Field(default=False, description='Draw element bounding boxes on the screenshot.')
    ocr: bool = Field(default=False, description='Run OCR text extraction on the screenshot.')


class FocusWindowArgs(BaseModel):
    title: str = Field(min_length=1, max_length=256, description='Visible window title or a unique substring.')


class ClipboardArgs(BaseModel):
    action: Literal['read', 'write']
    text: str | None = Field(default=None, description='Text to copy when action=write.')


DESKTOP_TOOL_NAMES = frozenset({
    'desktop_observe', 'desktop_act', 'desktop_wait', 'desktop_screenshot',
    'desktop_windows', 'desktop_focus_window', 'desktop_clipboard',
})


def register_desktop(ctx):
    vision = bool(ctx.config.get('desktop_vision', False))
    endpoint_vision = True
    if getattr(ctx, 'llm', None) is not None and getattr(ctx.llm, 'capabilities', None) is not None:
        endpoint_vision = bool(ctx.llm.capabilities.vision or vision)

    session = None
    if sys.platform == 'win32':
        from .desktop_win32 import WindowsDesktop
        platform, worker = WindowsDesktop(), UIAWorker()
        session = DesktopSession(
            platform, worker, ctx.config.CHECKPOINT_DB.parent / 'desktop',
            vision=vision, endpoint_vision=endpoint_vision,
        )
    elif sys.platform.startswith('linux'):
        from ..desktop_worker import DesktopWorkerClient, default_desktop_socket
        sock_path = default_desktop_socket(ctx.config.get('DAEMON_DIR'))
        client = DesktopWorkerClient(sock_path)
        if client.is_available():
            session = client
            ctx.desktop_client = client
        else:
            from .desktop_linux import LinuxDesktop
            platform = worker = LinuxDesktop()
            session = DesktopSession(
                platform, worker, ctx.config.CHECKPOINT_DB.parent / 'desktop',
                vision=vision, endpoint_vision=endpoint_vision,
            )
    else:
        return None

    def _observe(role_filter: str | None = None, query: str | None = None) -> str:
        return session.observe(role_filter=role_filter, query=query)

    def _screenshot(snapshot: str, annotate: bool = False, ocr: bool = False):
        return session.screenshot(snapshot, annotate=annotate, ocr=ocr)

    def _clipboard(action: str, text: str | None = None) -> str:
        return json.dumps(session.clipboard(action, text))

    ctx.registry.register(StructuredTool.from_function(
        func=_observe, name='desktop_observe', args_schema=ObserveArgs,
        description='Read the foreground app as an accessibility tree (optionally filtered by role/query). Start here.'))
    ctx.registry.register(StructuredTool.from_function(
        func=session.act, name='desktop_act', args_schema=ActionArgs,
        description='Perform one action on a current element, then check the UI. Use exact snapshot and element IDs. '
                    'An unverified result may still have acted. Inspect the returned tree before retrying.'))
    ctx.registry.register(StructuredTool.from_function(
        func=session.wait, name='desktop_wait', args_schema=WaitArgs,
        description='Wait briefly for accessible text to appear in the active app. Returns a fresh snapshot.'))
    ctx.registry.register(StructuredTool.from_function(
        func=session.windows, name='desktop_windows', description='List visible windows by title on the desktop.'))
    ctx.registry.register(StructuredTool.from_function(
        func=session.focus_window, name='desktop_focus_window', args_schema=FocusWindowArgs,
        description='Bring a uniquely matching window forward, verify it, and return its accessibility tree.'))
    ctx.registry.register(StructuredTool.from_function(
        func=_clipboard, name='desktop_clipboard', args_schema=ClipboardArgs,
        description='Read or write the desktop clipboard text.'))
    if vision:
        ctx.registry.register(StructuredTool.from_function(
            func=_screenshot, name='desktop_screenshot', args_schema=ScreenshotArgs,
            description='Capture the active window for vision/OCR when the accessibility tree is insufficient.'))
    return session
