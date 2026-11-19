"""Shared async quota-aware retries (429 retryDelay & RPD stop), timeouts, and RPM/TPM rate limiter."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt

logger = logging.getLogger(__name__)
T = TypeVar("T")

RETRY_DELAY_RE = re.compile(
    r"(?:retry(?:\s+in|\s+after|Delay['\"]?\s*:\s*['\"]?)\s*)(\d+(?:\.\d+)?)\s*s?",
    re.IGNORECASE,
)


class QuotaExhaustedError(RuntimeError):
    """Raised when daily quota (RPD) or non-retryable quota limit is exhausted."""


def is_daily_quota_error(exc: BaseException | str) -> bool:
    """Return True if the error indicates daily quota exhaustion (RPD) or limit=0, which must NOT be retried."""
    lower = str(exc).lower()
    return any(
        sig in lower
        for sig in (
            "perday",
            "requestsperday",
            "daily limit",
            "quota_value: '0'",
            "'quotavalue': '0'",
            '"quotavalue": "0"',
            "limit: 0",
            "billing",
        )
    ) and ("perminute" not in lower and "requestsperminute" not in lower)


def is_transient_exception(exc: BaseException) -> bool:
    """
    Return True only for transient network, timeout, 5xx, or short-term RPM/TPM 429 errors.
    Daily quota exhaustion (RPD) and 400/401/403/404 errors are NEVER retried.
    """
    if isinstance(exc, QuotaExhaustedError):
        return False
    if is_daily_quota_error(exc):
        return False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, httpx.TimeoutException, httpx.ConnectError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (408, 429, 500, 502, 503, 504)
    text = str(exc).lower()
    if any(code in text for code in ("400 ", "401 ", "403 ", "404 ", "not_found", "invalid_argument")):
        return False
    return any(
        sig in text
        for sig in ("429", "resource_exhausted", "503", "502", "504", "500", "timeout", "temporarily", "connection reset")
    )


def parse_retry_after_seconds(exc: BaseException | None, default_rpm_wait: float = 15.0) -> float | None:
    """Extract server-suggested retry delay from a short-term 429 / RPM error (+0.5s margin)."""
    if exc is None or is_daily_quota_error(exc):
        return None
    text = str(exc)
    lower = text.lower()
    if "429" not in lower and "resource_exhausted" not in lower and "rate limit" not in lower:
        return None
    m = RETRY_DELAY_RE.search(text)
    if m:
        return min(65.0, max(1.0, float(m.group(1)) + 0.5))
    return default_rpm_wait


class SlidingWindowRateLimiter:
    """Async sliding 60-second window limiter enforcing both RPM and TPM limits."""

    def __init__(self, rpm_limit: int = 12, tpm_limit: int = 220000, window_seconds: float = 60.0) -> None:
        self.rpm_limit = max(1, rpm_limit)
        self.tpm_limit = max(1000, tpm_limit)
        self.window_seconds = window_seconds
        self._events: deque[tuple[float, int]] = deque()
        self._lock = asyncio.Lock()
        self.last_wait_seconds: float = 0.0
        self.total_paced_events: int = 0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._events and self._events[0][0] <= cutoff:
            self._events.popleft()

    def current_usage(self) -> dict[str, int | float]:
        now = time.monotonic()
        self._prune(now)
        return {
            "rpm_used": len(self._events),
            "rpm_limit": self.rpm_limit,
            "tpm_used": sum(tok for _, tok in self._events),
            "tpm_limit": self.tpm_limit,
            "last_wait_seconds": round(self.last_wait_seconds, 2),
            "total_paced_events": self.total_paced_events,
        }

    async def acquire(self, estimated_tokens: int = 500) -> None:
        est = max(1, estimated_tokens)
        while True:
            async with self._lock:
                now = time.monotonic()
                self._prune(now)
                rpm_used = len(self._events)
                tpm_used = sum(tok for _, tok in self._events)

                rpm_ok = rpm_used < self.rpm_limit
                tpm_ok = (tpm_used + est <= self.tpm_limit) or rpm_used == 0

                if rpm_ok and tpm_ok:
                    self._events.append((now, est))
                    return

                oldest_ts = self._events[0][0]
                wait_sec = max(0.25, (oldest_ts + self.window_seconds) - now + 0.25)
                self.last_wait_seconds = wait_sec
                self.total_paced_events += 1

            logger.info(
                "Gemini rate limiter pacing for %.1fs (RPM %d/%d, TPM %d/%d)",
                wait_sec,
                rpm_used,
                self.rpm_limit,
                tpm_used,
                self.tpm_limit,
            )
            await asyncio.sleep(wait_sec)


async def run_with_retry_and_timeout(
    fn: Callable[[], Awaitable[T]],
    *,
    timeout_seconds: float = 25.0,
    max_attempts: int = 3,
    operation_name: str = "operation",
    rate_limiter: SlidingWindowRateLimiter | None = None,
    estimated_tokens: int = 500,
    budget_check: Callable[[], Awaitable[bool]] | None = None,
) -> T:
    """
    Execute an async factory with:
      1. Pre-attempt daily quota budget check (aborts immediately with QuotaExhaustedError if exhausted).
      2. Pre-attempt RPM/TPM pacing via SlidingWindowRateLimiter (including on retries!).
      3. Per-attempt timeout (`asyncio.wait_for`).
      4. Quota-aware retry delay (uses server `retryDelay` for RPM 429s, stops immediately on RPD exhaustion).
    """
    attempts = max(1, max_attempts)
    default_rpm_wait = max(5.0, min(20.0, 60.0 / rate_limiter.rpm_limit)) if rate_limiter else 15.0

    def _wait_strategy(retry_state: RetryCallState) -> float:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        delay = parse_retry_after_seconds(exc, default_rpm_wait=default_rpm_wait)
        if delay is not None:
            return delay
        attempt = max(1, retry_state.attempt_number)
        return min(8.0, float(2 ** (attempt - 1)))

    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=_wait_strategy,
        retry=retry_if_exception(is_transient_exception),
        reraise=True,
    ):
        with attempt:
            attempt_no = attempt.retry_state.attempt_number
            if budget_check is not None and await budget_check():
                raise QuotaExhaustedError(f"{operation_name}: daily quota budget exhausted; skipping retries.")
            if rate_limiter is not None:
                await rate_limiter.acquire(estimated_tokens)
            try:
                return await asyncio.wait_for(fn(), timeout=timeout_seconds)
            except Exception as exc:
                if is_daily_quota_error(exc):
                    logger.warning("%s hit daily quota limit; stopping retries immediately: %s", operation_name, exc)
                    raise QuotaExhaustedError(str(exc)) from exc
                if attempt_no < attempts and is_transient_exception(exc):
                    suggested = parse_retry_after_seconds(exc, default_rpm_wait=default_rpm_wait)
                    logger.warning(
                        "%s failed on attempt %d/%d (%s); retrying%s...",
                        operation_name,
                        attempt_no,
                        attempts,
                        exc,
                        f" after {suggested:.1f}s (quota-paced)" if suggested else "",
                    )
                else:
                    logger.debug("%s failed (attempt %d/%d): %s", operation_name, attempt_no, attempts, exc)
                raise
    raise RuntimeError(f"{operation_name} exhausted retries")
