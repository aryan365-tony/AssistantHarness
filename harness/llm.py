"""Reliable LLM provider layer: circuit breaker, capability probing, retries, JSON repair, accounting."""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx
from openai import APIConnectionError, APITimeoutError, AsyncOpenAI, InternalServerError, RateLimitError


@dataclass
class ProviderCapabilities:
    tools: bool = True
    streaming: bool = True
    parallel_tools: bool = True
    vision: bool = False
    structured_output: bool = True
    reasoning: bool = True
    stream_usage: bool = False
    embeddings: bool = False
    context_window: int = 32768

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, context_window: int = 32768) -> "ProviderCapabilities":
        data = data or {}
        return cls(
            tools=bool(data.get("tools", True)),
            streaming=bool(data.get("streaming", True)),
            parallel_tools=bool(data.get("parallel_tools", True)),
            vision=bool(data.get("vision", False)),
            structured_output=bool(data.get("structured_output", True)),
            reasoning=bool(data.get("reasoning", True)),
            stream_usage=bool(data.get("stream_usage", False)),
            embeddings=bool(data.get("embeddings", False)),
            context_window=int(data.get("context_window", context_window)),
        )


class CircuitBreaker:
    """Protects runtime from hammering an unavailable LLM endpoint."""

    def __init__(self, failure_threshold: int = 4, recovery_timeout: float = 20.0):
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout = float(recovery_timeout)
        self.state = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
        self.consecutive_failures = 0
        self.opened_at = 0.0

    def allow_request(self) -> bool:
        if self.state == "CLOSED":
            return True
        if self.state == "OPEN":
            if (time.monotonic() - self.opened_at) >= self.recovery_timeout:
                self.state = "HALF_OPEN"
                return True
            return False
        return True  # HALF_OPEN allows probe

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.state = "CLOSED"

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.state == "HALF_OPEN" or self.consecutive_failures >= self.failure_threshold:
            self.state = "OPEN"
            self.opened_at = time.monotonic()


def is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, (APITimeoutError, APIConnectionError, RateLimitError, InternalServerError,
                        httpx.TimeoutException, httpx.ConnectError, httpx.ReadError, TimeoutError,
                        ConnectionError)):
        return True
    status = getattr(exc, "status_code", None)
    if status is not None and int(status) in {408, 409, 425, 429, 500, 502, 503, 504}:
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in (
        "timeout", "timed out", "rate limit", "too many requests",
        "temporarily unavailable", "connection reset", "connection refused",
        "bad gateway", "service unavailable", "gateway timeout",
        "stream ended", "incomplete chunked",
    ))


def repair_tool_call_arguments(raw: str) -> str:
    if not raw or not raw.strip():
        return "{}"
    txt = raw.strip()
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, dict):
            return txt
    except ValueError:
        pass
    txt = re.sub(r"^```(?:json)?\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt).strip()
    lo, hi = txt.find("{"), txt.rfind("}")
    if lo != -1 and hi > lo:
        candidate = txt[lo:hi + 1]
        candidate_clean = re.sub(r",\s*([}\]])", r"\1", candidate)
        for attempt in (candidate, candidate_clean):
            try:
                parsed = json.loads(attempt)
                if isinstance(parsed, dict):
                    return attempt
            except ValueError:
                pass
    if txt.startswith("{"):
        open_b = txt.count("{") - txt.count("}")
        if 0 < open_b <= 3:
            candidate = txt + ("}" * open_b)
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return candidate
            except ValueError:
                pass
    return raw


@dataclass
class EndpointStats:
    requests: int = 0
    failures: int = 0
    retries: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    total_latency_ms: float = 0.0
    last_error: str = ""
    last_healthy_at: float | None = None
    last_checked_at: float | None = None
    healthy: bool = True


class LLMClient:
    def __init__(self, base_url: str, model: str, api_key: str = "not-needed",
                 max_tokens: int = 8192, temperature: float = 0.7, *,
                 timeout: float = 180.0, max_retries: int = 3,
                 capabilities: dict[str, Any] | ProviderCapabilities | None = None,
                 fallback_providers: list[dict[str, Any]] | None = None,
                 role_models: dict[str, dict[str, Any]] | None = None,
                 telemetry: Any = None,
                 circuit_threshold: int = 4,
                 circuit_recovery_s: float = 20.0):
        self.base_url = base_url
        self.api_key = api_key
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self._http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout, connect=15.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self.client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=self.timeout,
            max_retries=0,
            http_client=self._http_client,
        )
        self.thinking_budget = 256
        self.reasoning_effort = "server"
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.capabilities = (
            capabilities if isinstance(capabilities, ProviderCapabilities)
            else ProviderCapabilities.from_dict(capabilities)
        )
        self.fallback_providers = list(fallback_providers or [])
        self.role_models = dict(role_models or {})
        self.telemetry = telemetry
        self.stats = EndpointStats()
        self.circuit = CircuitBreaker(failure_threshold=circuit_threshold, recovery_timeout=circuit_recovery_s)
        self._fallback_clients: dict[str, AsyncOpenAI] = {}

    async def aclose(self) -> None:
        for fc in self._fallback_clients.values():
            try:
                await fc.close()
            except Exception:
                pass
        self._fallback_clients.clear()
        await self.client.close()

    def request_options(self, effort: str | None = None):
        effort = effort or self.reasoning_effort
        options: dict[str, Any] = {
            "chat_template_kwargs": {"reasoning_effort": effort},
            "top_k": 0, "min_p": 0.0, "top_p": 1.0, "repeat_penalty": 1.0,
            "presence_penalty": 0.0, "frequency_penalty": 0.0, "cache_prompt": True,
        }
        if self.thinking_budget > 0 and effort != "none":
            scale = {"minimal": 0.5, "low": 1, "medium": 4, "high": 8, "xhigh": 12}
            options["thinking_budget_tokens"] = max(1, int(self.thinking_budget * scale.get(effort, 1)))
        return options

    def _effective_for_role(self, role: str | None) -> tuple[str, str]:
        if role and role in self.role_models:
            ov = self.role_models[role] or {}
            return (str(ov.get("model") or self.model), str(ov.get("reasoning_effort") or self.reasoning_effort))
        return self.model, self.reasoning_effort

    def _record_usage(self, role: str, model: str, usage: Any, latency_ms: float, status: str = "ok") -> None:
        self.stats.requests += 1
        self.stats.total_latency_ms += latency_ms
        pt = ct = cached = tt = 0
        if usage is not None:
            pt = int(getattr(usage, "prompt_tokens", 0) or (usage.get("prompt_tokens", 0) if isinstance(usage, dict) else 0) or 0)
            ct = int(getattr(usage, "completion_tokens", 0) or (usage.get("completion_tokens", 0) if isinstance(usage, dict) else 0) or 0)
            tt = int(getattr(usage, "total_tokens", 0) or (usage.get("total_tokens", 0) if isinstance(usage, dict) else 0) or (pt + ct))
            details = getattr(usage, "prompt_tokens_details", None) or (usage.get("prompt_tokens_details") if isinstance(usage, dict) else None)
            if details is not None:
                cached = int(getattr(details, "cached_tokens", 0) or (details.get("cached_tokens", 0) if isinstance(details, dict) else 0) or 0)
        self.stats.prompt_tokens += pt
        self.stats.completion_tokens += ct
        self.stats.cached_tokens += cached
        self.stats.total_tokens += tt
        if self.telemetry is not None:
            try:
                self.telemetry.record_llm(
                    role=role, model=model, prompt_tokens=pt, completion_tokens=ct,
                    cached_tokens=cached, total_tokens=tt, latency_ms=latency_ms, status=status,
                )
            except Exception:
                pass

    def health_metrics(self) -> dict[str, Any]:
        avg_ms = round(self.stats.total_latency_ms / self.stats.requests, 1) if self.stats.requests else 0.0
        return {
            "base_url": self.base_url,
            "model": self.model,
            "healthy": self.stats.healthy,
            "circuit_state": self.circuit.state,
            "requests": self.stats.requests,
            "failures": self.stats.failures,
            "retries": self.stats.retries,
            "avg_latency_ms": avg_ms,
            "prompt_tokens": self.stats.prompt_tokens,
            "completion_tokens": self.stats.completion_tokens,
            "cached_tokens": self.stats.cached_tokens,
            "total_tokens": self.stats.total_tokens,
            "last_error": self.stats.last_error,
        }

    def _get_fallback_client(self, spec: dict[str, Any]) -> AsyncOpenAI:
        key = f"{spec.get('base_url')}|{spec.get('model')}"
        if key not in self._fallback_clients:
            self._fallback_clients[key] = AsyncOpenAI(
                base_url=spec["base_url"],
                api_key=spec.get("api_key", self.api_key),
                timeout=float(spec.get("timeout", self.timeout)),
                max_retries=0,
            )
        return self._fallback_clients[key]

    async def _sleep_backoff(self, attempt: int) -> None:
        base = min(30.0, 0.75 * (2 ** attempt))
        jitter = random.uniform(0.0, 0.35 * base)
        await asyncio.sleep(base + jitter)

    async def health_check(self, timeout: float = 5.0) -> dict[str, Any]:
        t0 = time.monotonic()
        url = self.base_url.rstrip("/") + "/models"
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.get(url, headers={"Authorization": f"Bearer {self.api_key}"})
            latency = round((time.monotonic() - t0) * 1000, 1)
            ok = r.status_code == 200
            models = []
            if ok:
                try:
                    data = r.json()
                    raw_models = data.get("data") or data.get("models") or []
                    models = [m.get("id") or m.get("name") for m in raw_models if isinstance(m, dict) and (m.get("id") or m.get("name"))]
                except Exception:
                    pass
            self.stats.last_checked_at = time.time()
            self.stats.healthy = ok
            if ok:
                self.stats.last_healthy_at = self.stats.last_checked_at
                self.circuit.record_success()
            return {
                "ok": ok, "status_code": r.status_code, "latency_ms": latency,
                "models": models[:20], "base_url": self.base_url, "circuit_state": self.circuit.state,
            }
        except Exception as exc:
            self.stats.last_checked_at = time.time()
            self.stats.healthy = False
            self.stats.last_error = f"{type(exc).__name__}: {exc}"
            return {
                "ok": False, "status_code": None, "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": self.stats.last_error, "base_url": self.base_url, "circuit_state": self.circuit.state,
            }

    async def probe_capabilities(self, timeout: float = 8.0) -> dict[str, Any]:
        """Probe endpoint for models and embeddings support without fabricating availability."""
        h = await self.health_check(timeout=timeout)
        emb_ok = False
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(
                    self.base_url.rstrip("/") + "/embeddings",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": self.model, "input": "ping"},
                )
            emb_ok = r.status_code == 200
        except Exception:
            emb_ok = False
        self.capabilities.embeddings = emb_ok
        return {"health": h, "embeddings": emb_ok, "vision": self.capabilities.vision}

    async def _run_stream_once(
        self, client: AsyncOpenAI, model: str, effort: str, messages: list[dict],
        tools: list[dict] | None, on_reasoning: Callable[[str], Awaitable[None]] | None,
        on_content: Callable[[str], Awaitable[None]] | None,
        max_tokens: int | None, temperature: float | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = dict(
            model=model,
            messages=messages,
            max_tokens=max_tokens or self.max_tokens,
            temperature=temperature if temperature is not None else self.temperature,
            stream=True,
        )
        if effort != "server" and self.capabilities.reasoning:
            kwargs["extra_body"] = self.request_options(effort)
        if tools and self.capabilities.tools:
            kwargs["tools"] = tools
        if self.capabilities.stream_usage:
            kwargs["stream_options"] = {"include_usage": True}

        stream = await client.chat.completions.create(**kwargs)
        reasoning = ""
        content = ""
        tool_calls: dict[int, dict] = {}
        finish_reason = None
        usage = None
        async for chunk in stream:
            if getattr(chunk, "usage", None) is not None:
                usage = chunk.usage
            if not getattr(chunk, "choices", None):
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
                        tool_calls[idx] = {
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }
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

        normalized_calls = []
        for idx, tc in sorted(tool_calls.items()):
            tc_copy = {
                "id": tc["id"] or f"call_{idx}_{int(time.time() * 1000)}",
                "type": tc["type"] or "function",
                "function": {
                    "name": tc["function"]["name"],
                    "arguments": repair_tool_call_arguments(tc["function"]["arguments"]),
                },
            }
            normalized_calls.append(tc_copy)

        return {
            "content": content,
            "reasoning": reasoning,
            "tool_calls": normalized_calls,
            "usage": usage,
            "model": model,
        }

    async def stream_chat(self, messages: list[dict], tools: list[dict] | None = None,
                          on_reasoning: Callable[[str], Awaitable[None]] | None = None,
                          on_content: Callable[[str], Awaitable[None]] | None = None,
                          max_tokens: int | None = None,
                          temperature: float | None = None,
                          role: str = "orchestrator") -> dict:
        model, effort = self._effective_for_role(role)
        providers: list[tuple[AsyncOpenAI, str, bool]] = []
        if self.circuit.allow_request():
            providers.append((self.client, model, True))
        for spec in self.fallback_providers:
            if spec.get("base_url") and spec.get("model"):
                providers.append((self._get_fallback_client(spec), spec["model"], False))
        if not providers:
            raise ConnectionError("Primary LLM circuit breaker is OPEN and no fallback provider is configured.")

        last_exc: BaseException | None = None
        for is_first_idx, (client, p_model, is_primary) in enumerate(providers):
            attempts = (self.max_retries + 1) if is_primary else 2
            for attempt in range(attempts):
                t0 = time.monotonic()
                try:
                    if self.capabilities.streaming:
                        res = await self._run_stream_once(
                            client, p_model, effort, messages, tools,
                            on_reasoning, on_content, max_tokens, temperature,
                        )
                    else:
                        res = await self._chat_once(client, p_model, effort, messages, tools, max_tokens, temperature)
                        if res["content"] and on_content:
                            await on_content(res["content"])
                    latency_ms = (time.monotonic() - t0) * 1000
                    if is_primary:
                        self.circuit.record_success()
                    self.stats.healthy = True
                    self.stats.last_healthy_at = time.time()
                    self._record_usage(role, p_model, res.get("usage"), latency_ms, "ok")
                    return {
                        "content": res["content"],
                        "reasoning": res.get("reasoning", ""),
                        "tool_calls": res["tool_calls"],
                    }
                except Exception as exc:
                    last_exc = exc
                    latency_ms = (time.monotonic() - t0) * 1000
                    self.stats.failures += 1
                    self.stats.last_error = f"{type(exc).__name__}: {exc}"
                    if is_primary and is_transient_error(exc):
                        self.circuit.record_failure()
                    if is_transient_error(exc) and attempt + 1 < attempts:
                        self.stats.retries += 1
                        await self._sleep_backoff(attempt)
                        continue
                    self._record_usage(role, p_model, None, latency_ms, f"error:{type(exc).__name__}")
                    break
            if last_exc is not None and not is_transient_error(last_exc):
                break
        self.stats.healthy = False
        assert last_exc is not None
        raise last_exc

    async def _chat_once(self, client: AsyncOpenAI, model: str, effort: str,
                         messages: list[dict], tools: list[dict] | None,
                         max_tokens: int | None, temperature: float | None) -> dict[str, Any]:
        kwargs: dict[str, Any] = dict(
            model=model,
            messages=messages,
            max_tokens=max_tokens or self.max_tokens,
            temperature=temperature if temperature is not None else self.temperature,
        )
        if effort != "server" and self.capabilities.reasoning:
            kwargs["extra_body"] = self.request_options(effort)
        if tools and self.capabilities.tools:
            kwargs["tools"] = tools
        resp = await client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message
        tcs = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                tcs.append({
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": repair_tool_call_arguments(tc.function.arguments or "{}"),
                    },
                })
        return {
            "content": msg.content or "",
            "reasoning": getattr(msg, "reasoning_content", None) or "",
            "tool_calls": tcs,
            "usage": getattr(resp, "usage", None),
        }

    async def chat(self, messages: list[dict], tools: list[dict] | None = None,
                   max_tokens: int | None = None, temperature: float | None = None,
                   role: str = "orchestrator") -> dict:
        model, effort = self._effective_for_role(role)
        if not self.circuit.allow_request():
            raise ConnectionError("LLM circuit breaker is OPEN.")
        last_exc: BaseException | None = None
        for attempt in range(self.max_retries + 1):
            t0 = time.monotonic()
            try:
                res = await self._chat_once(self.client, model, effort, messages, tools, max_tokens, temperature)
                self.circuit.record_success()
                self._record_usage(role, model, res.get("usage"), (time.monotonic() - t0) * 1000, "ok")
                return {
                    "content": res["content"],
                    "reasoning": res["reasoning"],
                    "tool_calls": res["tool_calls"],
                }
            except Exception as exc:
                last_exc = exc
                self.stats.failures += 1
                self.stats.last_error = f"{type(exc).__name__}: {exc}"
                if is_transient_error(exc):
                    self.circuit.record_failure()
                if is_transient_error(exc) and attempt < self.max_retries:
                    self.stats.retries += 1
                    await self._sleep_backoff(attempt)
                    continue
                self._record_usage(role, model, None, (time.monotonic() - t0) * 1000, f"error:{type(exc).__name__}")
                raise
        assert last_exc is not None
        raise last_exc

    async def structured_chat(self, messages: list[dict], schema_model: Any,
                              max_tokens: int = 2000, role: str = "planner") -> Any:
        instruction = (
            f"Respond ONLY with valid JSON matching this schema: "
            f"{json.dumps(schema_model.model_json_schema(), ensure_ascii=False)}"
        )
        augmented = list(messages) + [{"role": "system", "content": instruction}]
        resp = await self.chat(augmented, max_tokens=max_tokens, temperature=0.2, role=role)
        raw = resp.get("content", "")
        for attempt in range(2):
            cleaned = repair_tool_call_arguments(raw)
            try:
                return schema_model.model_validate_json(cleaned)
            except Exception as exc:
                if attempt == 1:
                    raise ValueError(f"Structured output validation failed: {exc}") from exc
                repair_prompt = augmented + [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": f"Your JSON failed validation ({exc}). Return ONLY corrected valid JSON."},
                ]
                resp = await self.chat(repair_prompt, max_tokens=max_tokens, temperature=0.1, role=role)
                raw = resp.get("content", "")
