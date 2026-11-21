"""Google Gemini (`google-genai` + LangChain) client wrapper."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, TypeVar

from google import genai
from google.genai import types
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel

from job_agent.config import Settings, get_settings
from job_agent.resilience import SlidingWindowRateLimiter, run_with_retry_and_timeout

if TYPE_CHECKING:
    from job_agent.tools.quota_monitor import QuotaMonitor

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class GeminiClient:
    """Thin async/sync wrapper around the official `google-genai` SDK with RPM/TPM limiting."""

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
    def is_configured(self) -> bool:
        key = (self.settings.gemini_api_key or "").strip()
        return bool(key and not key.startswith("your_"))

    @property
    def client(self) -> genai.Client:
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured in .env")
        if self._client is None:
            self._client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._client

    def get_langchain_llm(self, reasoning: bool = False) -> ChatGoogleGenerativeAI:
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured in .env")
        model_name = (
            self.settings.gemini_reasoning_model if reasoning else self.settings.gemini_model
        )
        return ChatGoogleGenerativeAI(
            model=model_name,
            google_api_key=self.settings.gemini_api_key,
            temperature=0.2,
        )

    async def _is_budget_exhausted(self, provider: str = "gemini") -> bool:
        if not self.quota_monitor:
            return False
        return await self.quota_monitor.is_daily_budget_exhausted(provider)

    async def generate_text(
        self,
        prompt: str,
        system_instruction: str | None = None,
        reasoning: bool = False,
    ) -> str:
        model = self.settings.gemini_reasoning_model if reasoning else self.settings.gemini_model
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
        model = self.settings.gemini_reasoning_model if reasoning else self.settings.gemini_model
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
            raw = (resp.text or "{}").strip()
            return schema.model_validate(json.loads(raw))
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("gemini", error=exc)
            raise

    async def search_web_grounded(self, query: str) -> tuple[str, list[dict[str, str]]]:
        """Run Gemini with Google Search Grounding and return summary + grounding URLs."""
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
