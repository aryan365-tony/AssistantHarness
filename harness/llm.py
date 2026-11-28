"""LLM client: OpenAI-compatible endpoint with streaming reasoning support."""
from __future__ import annotations
import json
from typing import Any, Awaitable, Callable
from openai import AsyncOpenAI

class LLMClient:
    def __init__(self, base_url: str, model: str, api_key: str = "not-needed",
                 max_tokens: int = 8192, temperature: float = 0.7):
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=600, max_retries=2)
        self.thinking_budget = 256
        self.reasoning_effort = "server"
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature

    def request_options(self):
        effort = self.reasoning_effort
        options = {"chat_template_kwargs": {"reasoning_effort": effort},
                   "top_k": 0, "min_p": 0.0, "top_p": 1.0, "repeat_penalty": 1.0,
                   "presence_penalty": 0.0, "frequency_penalty": 0.0, "cache_prompt": True}
        if self.thinking_budget > 0:
            scale = {"minimal": 0.5, "low": 1, "medium": 4, "high": 8}
            options["thinking_budget_tokens"] = max(1, int(self.thinking_budget * scale[effort]))
        return options

    async def stream_chat(self, messages: list[dict], tools: list[dict] | None = None,
                          on_reasoning: Callable[[str], Awaitable[None]] | None = None,
                          on_content: Callable[[str], Awaitable[None]] | None = None,
                          max_tokens: int | None = None,
                          temperature: float | None = None) -> dict:
        kwargs: dict[str, Any] = dict(
            model=self.model, messages=messages,
            max_tokens=max_tokens or self.max_tokens,
            temperature=temperature if temperature is not None else self.temperature,
            stream=True,
        )
        if self.reasoning_effort != "server":
            kwargs["extra_body"] = self.request_options()
        if tools:
            kwargs["tools"] = tools
        stream = await self.client.chat.completions.create(**kwargs)
        reasoning = ""
        content = ""
        tool_calls: dict[int, dict] = {}
        finish_reason = None
        async for chunk in stream:
            if not chunk.choices:
                continue
            finish_reason = chunk.choices[0].finish_reason or finish_reason
            delta = chunk.choices[0].delta
            r = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
            if isinstance(r, str) and r:
                reasoning += r
                if on_reasoning:
                    await on_reasoning(r)
            c = getattr(delta, "content", None)
            if c:
                content += c
                if on_content:
                    await on_content(c)
            tcs = getattr(delta, "tool_calls", None)
            if tcs:
                for tc in tcs:
                    idx = tc.index if tc.index is not None else 0
                    if idx not in tool_calls:
                        tool_calls[idx] = {"id": "", "type": "function",
                                           "function": {"name": "", "arguments": ""}}
                    if getattr(tc, "id", None):
                        tool_calls[idx]["id"] = tc.id
                    if getattr(tc, "type", None):
                        tool_calls[idx]["type"] = tc.type
                    fn = getattr(tc, "function", None)
                    if fn:
                        if getattr(fn, "name", None):
                            tool_calls[idx]["function"]["name"] += fn.name
                        if getattr(fn, "arguments", None):
                            tool_calls[idx]["function"]["arguments"] += fn.arguments
        if finish_reason in {"length", "content_filter"}:
            raise RuntimeError(f"Model response interrupted ({finish_reason}). Check the provider settings and resume.")
        if not content.strip() and not tool_calls:
            raise RuntimeError("Model returned neither text nor tool calls. Check the endpoint and resume.")
        return {"content": content, "reasoning": reasoning,
                "tool_calls": [v for v in tool_calls.values()]}

    async def chat(self, messages: list[dict], tools: list[dict] | None = None,
                   max_tokens: int | None = None, temperature: float | None = None) -> dict:
        kwargs: dict[str, Any] = dict(
            model=self.model, messages=messages,
            max_tokens=max_tokens or self.max_tokens,
            temperature=temperature if temperature is not None else self.temperature,
        )
        if self.reasoning_effort != "server":
            kwargs["extra_body"] = self.request_options()
        if tools:
            kwargs["tools"] = tools
        resp = await self.client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message
        tcs = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                tcs.append({"id": tc.id, "type": "function",
                            "function": {"name": tc.function.name, "arguments": tc.function.arguments}})
        return {"content": msg.content or "",
                "reasoning": getattr(msg, "reasoning_content", None) or "",
                "tool_calls": tcs}
