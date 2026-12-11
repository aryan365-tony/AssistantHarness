"""LLM-created tool: browser_qa"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    action: str = Field(description="")
    url: str = Field(description="")
    selector: str | None = Field(default=None, description="")
    text: str | None = Field(default=None, description="")
    file_path: str | None = Field(default=None, description="")

def run(action, url, selector, text, file_path):
    """Playwright browser control; test click, type, submit, upload, download, and screenshot on a local page."""
    from playwright.sync_api import sync_playwright
    import json, pathlib
    path = action
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        if action == "click":
            page.goto(url)
            page.click(selector)
            result = {"action":"click","url":page.url}
        elif action == "type":
            page.goto(url)
            page.fill(selector, text or "")
            result = {"action":"type","url":page.url}
        elif action == "submit":
            page.goto(url)
            if text: page.fill(selector, text)
            page.click(selector if selector else "button")
            result = {"action":"submit","url":page.url}
        elif action == "upload":
            page.goto(url)
            page.set_input_files(selector, file_path)
            result = {"action":"upload","url":page.url}
        elif action == "download":
            page.goto(url)
            with page.expect_download() as dl:
                page.click(selector)
            d = dl.value
            d.save_as(file_path or "/tmp/download.txt")
            result = {"action":"download","saved": file_path or "/tmp/download.txt"}
        elif action == "screenshot":
            page.goto(url)
            page.screenshot(path=file_path)
            result = {"action":"screenshot","saved": file_path}
        else:
            result = {"error":"unknown action"}
        browser.close()
    return json.dumps(result)

tool = StructuredTool.from_function(
    func=run, name="browser_qa",
    description="Playwright browser control; test click, type, submit, upload, download, and screenshot on a local page.",
    args_schema=_Args,
)
