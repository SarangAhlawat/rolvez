# Copyright (C) 2026 Sarang Ahlawat
# SPDX-License-Identifier: AGPL-3.0-or-later
"""LLM client wrapper supporting Google Gemini (`google-genai`) and local Ollama (`/api/chat`)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Callable, TypeVar

import httpx
from google import genai
from google.genai import types
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, Field

from job_agent.config import Settings, get_settings
from job_agent.resilience import SlidingWindowRateLimiter, run_with_retry_and_timeout

if TYPE_CHECKING:
    from job_agent.tools.quota_monitor import QuotaMonitor

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


def _strip_json_fences(raw: str) -> str:
    """Strip optional markdown ```json fences emitted by local models."""
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip() or "{}"


def _lc_messages_to_ollama(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """Convert LangChain BaseMessage objects to Ollama `/api/chat` message dicts."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if isinstance(m, SystemMessage):
            out.append({"role": "system", "content": str(m.content)})
        elif isinstance(m, HumanMessage):
            out.append({"role": "user", "content": str(m.content)})
        elif isinstance(m, AIMessage):
            entry: dict[str, Any] = {"role": "assistant", "content": str(m.content or "")}
            if getattr(m, "tool_calls", None):
                entry["tool_calls"] = [
                    {
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": tc.get("args", {})},
                    }
                    for tc in m.tool_calls
                ]
            out.append(entry)
        elif isinstance(m, ToolMessage):
            out.append({"role": "tool", "content": str(m.content)})
        else:
            out.append({"role": "user", "content": str(m.content)})
    return out


class OllamaChatModel(BaseChatModel):
    """Minimal LangChain BaseChatModel backed by Ollama's `/api/chat` REST API (zero extra deps)."""

    model: str = "qwen2.5:3b"
    base_url: str = "http://localhost:11434"
    temperature: float = 0.2
    timeout_seconds: float = 90.0
    bound_tools: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "ollama-chat"

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        **kwargs: Any,
    ) -> OllamaChatModel:
        formatted = [convert_to_openai_tool(t) for t in tools]
        return self.model_copy(update={"bound_tools": formatted})

    def _build_payload(self, messages: list[BaseMessage]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _lc_messages_to_ollama(messages),
            "stream": False,
            "options": {"temperature": self.temperature},
        }
        if self.bound_tools:
            payload["tools"] = self.bound_tools
        return payload

    @staticmethod
    def _parse_response(data: dict[str, Any]) -> ChatResult:
        msg = data.get("message") or {}
        content = (msg.get("content") or "").strip()
        raw_tcs = msg.get("tool_calls") or []
        tool_calls: list[dict[str, Any]] = []
        for tc in raw_tcs:
            fn = tc.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            tool_calls.append(
                {
                    "name": fn.get("name", ""),
                    "args": args if isinstance(args, dict) else {},
                    "id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                    "type": "tool_call",
                }
            )
        ai_msg = AIMessage(content=content, tool_calls=tool_calls)
        return ChatResult(generations=[ChatGeneration(message=ai_msg)])

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return asyncio.run(self._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs))

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        url = f"{self.base_url.rstrip('/')}/api/chat"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.post(url, json=self._build_payload(messages))
            resp.raise_for_status()
            return self._parse_response(resp.json())


class GeminiClient:
    """Unified LLM client supporting Google Gemini (`google-genai`) and local Ollama (`/api/chat`)."""

    def __init__(
        self,
        settings: Settings | None = None,
        quota_monitor: QuotaMonitor | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.quota_monitor = quota_monitor
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            rpm_limit=self.settings.gemini_rpm_limit,
            tpm_limit=self.settings.gemini_tpm_limit,
        )
        self._client: genai.Client | None = None

    @staticmethod
    def estimate_tokens(text: str) -> int:
        return max(200, len(text or "") // 4)

    @property
    def provider(self) -> str:
        raw = (self.settings.llm_provider or "gemini").strip().lower()
        return "ollama" if raw == "ollama" else "gemini"

    @property
    def is_ollama(self) -> bool:
        return self.provider == "ollama"

    def active_model(self, reasoning: bool = False) -> str:
        if self.is_ollama:
            return self.settings.ollama_reasoning_model if reasoning else self.settings.ollama_model
        return self.settings.gemini_reasoning_model if reasoning else self.settings.gemini_model

    @property
    def has_web_grounding(self) -> bool:
        """Google Search Grounding is only available on the Gemini cloud provider."""
        if self.is_ollama:
            return False
        key = (self.settings.gemini_api_key or "").strip()
        return bool(key and not key.startswith("your_"))

    @property
    def is_configured(self) -> bool:
        if self.is_ollama:
            return bool(self.settings.ollama_base_url.strip() and self.settings.ollama_model.strip())
        key = (self.settings.gemini_api_key or "").strip()
        return bool(key and not key.startswith("your_"))

    @property
    def client(self) -> genai.Client:
        if self.is_ollama:
            raise RuntimeError("Google GenAI SDK client requested while LLM_PROVIDER=ollama")
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured in .env")
        if self._client is None:
            self._client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._client

    def get_langchain_llm(self, reasoning: bool = False) -> BaseChatModel:
        if not self.is_configured:
            raise RuntimeError("LLM provider is not configured in .env")
        model_name = self.active_model(reasoning=reasoning)
        if self.is_ollama:
            return OllamaChatModel(
                model=model_name,
                base_url=self.settings.ollama_base_url,
                temperature=0.2,
                timeout_seconds=max(60.0, self.settings.llm_timeout_seconds),
            )
        return ChatGoogleGenerativeAI(
            model=model_name,
            google_api_key=self.settings.gemini_api_key,
            temperature=0.2,
        )

    async def _is_budget_exhausted(self, provider: str = "gemini") -> bool:
        if not self.quota_monitor or self.is_ollama:
            return False
        return await self.quota_monitor.is_daily_budget_exhausted(provider)

    async def _ollama_chat(
        self,
        prompt: str,
        system_instruction: str | None = None,
        reasoning: bool = False,
        temperature: float = 0.2,
        json_schema: dict[str, Any] | None = None,
    ) -> str:
        model = self.active_model(reasoning=reasoning)
        messages: list[dict[str, str]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if json_schema is not None:
            payload["format"] = json_schema

        url = f"{self.settings.ollama_base_url.rstrip('/')}/api/chat"
        timeout = max(60.0, self.settings.llm_timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        return ((data.get("message") or {}).get("content") or "").strip()

    async def generate_text(
        self,
        prompt: str,
        system_instruction: str | None = None,
        reasoning: bool = False,
    ) -> str:
        if self.is_ollama:
            return await self._ollama_chat(
                prompt=prompt,
                system_instruction=system_instruction,
                reasoning=reasoning,
                temperature=0.3,
            )

        model = self.active_model(reasoning=reasoning)
        cfg = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.3,
        )
        est = self.estimate_tokens(f"{system_instruction or ''} {prompt}")
        try:
            resp = await run_with_retry_and_timeout(
                lambda: self.client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=cfg,
                ),
                timeout_seconds=self.settings.llm_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name=f"gemini.generate_text({model})",
                rate_limiter=self.rate_limiter,
                estimated_tokens=est,
                budget_check=lambda: self._is_budget_exhausted("gemini"),
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("gemini")
            return (resp.text or "").strip()
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("gemini", error=exc)
            raise

    async def generate_structured(
        self,
        prompt: str,
        schema: type[T],
        system_instruction: str | None = None,
        reasoning: bool = False,
    ) -> T:
        if self.is_ollama:
            schema_json = schema.model_json_schema()
            sys_msg = (
                f"{system_instruction}\n\n" if system_instruction else ""
            ) + "Respond strictly with valid JSON matching the requested schema."
            raw = await self._ollama_chat(
                prompt=prompt,
                system_instruction=sys_msg,
                reasoning=reasoning,
                temperature=0.1,
                json_schema=schema_json,
            )
            return schema.model_validate(json.loads(_strip_json_fences(raw)))

        model = self.active_model(reasoning=reasoning)
        cfg = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.1,
            response_mime_type="application/json",
            response_schema=schema,
        )
        est = self.estimate_tokens(f"{system_instruction or ''} {prompt}")
        try:
            resp = await run_with_retry_and_timeout(
                lambda: self.client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=cfg,
                ),
                timeout_seconds=self.settings.llm_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name=f"gemini.generate_structured({schema.__name__})",
                rate_limiter=self.rate_limiter,
                estimated_tokens=est,
                budget_check=lambda: self._is_budget_exhausted("gemini"),
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("gemini")
            raw = _strip_json_fences(resp.text or "{}")
            return schema.model_validate(json.loads(raw))
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("gemini", error=exc)
            raise

    async def search_web_grounded(self, query: str) -> tuple[str, list[dict[str, str]]]:
        """Run Gemini with Google Search Grounding and return summary + grounding URLs."""
        if self.is_ollama:
            logger.debug("Skipping Google Search Grounding because LLM_PROVIDER=ollama (DuckDuckGo handles web search).")
            return "", []

        cfg = types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            temperature=0.1,
        )
        est = self.estimate_tokens(query)
        try:
            resp = await run_with_retry_and_timeout(
                lambda: self.client.aio.models.generate_content(
                    model=self.settings.gemini_model,
                    contents=query,
                    config=cfg,
                ),
                timeout_seconds=self.settings.llm_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name="gemini.search_web_grounded",
                rate_limiter=self.rate_limiter,
                estimated_tokens=est,
                budget_check=lambda: self._is_budget_exhausted("gemini_search"),
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("gemini")
                await self.quota_monitor.record_call("gemini_search")
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("gemini", error=exc)
            raise
        urls: list[dict[str, str]] = []
        try:
            candidates = getattr(resp, "candidates", None) or []
            for cand in candidates:
                meta = getattr(cand, "grounding_metadata", None)
                if not meta:
                    continue
                for chunk in getattr(meta, "grounding_chunks", None) or []:
                    web = getattr(chunk, "web", None)
                    if web and getattr(web, "uri", None):
                        urls.append(
                            {
                                "title": getattr(web, "title", "") or "",
                                "uri": web.uri,
                            }
                        )
        except Exception as exc:
            logger.debug("Grounding metadata parse warning: %s", exc)
        return (resp.text or "").strip(), urls
