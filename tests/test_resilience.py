"""Tests for rotating logging, exponential backoff retries, and timeout enforcement."""

import asyncio
import logging
from pathlib import Path

import pytest

from job_agent.logging_config import setup_logging
from job_agent.resilience import (
    QuotaExhaustedError,
    SlidingWindowRateLimiter,
    is_daily_quota_error,
    is_transient_exception,
    parse_retry_after_seconds,
    run_with_retry_and_timeout,
)


def test_transient_exception_classification():
    assert is_transient_exception(TimeoutError("read timed out")) is True
    assert is_transient_exception(RuntimeError("429 RESOURCE_EXHAUSTED")) is True
    assert is_transient_exception(RuntimeError("503 Service Unavailable")) is True
    assert is_transient_exception(RuntimeError("404 NOT_FOUND")) is False
    assert is_transient_exception(RuntimeError("401 Unauthorized")) is False


async def test_retry_succeeds_after_transient_errors():
    attempts = {"count": 0}

    async def flaky() -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise TimeoutError("transient timeout")
        return "ok"

    result = await run_with_retry_and_timeout(
        flaky,
        timeout_seconds=2.0,
        max_attempts=3,
        operation_name="test_flaky",
    )
    assert result == "ok"
    assert attempts["count"] == 3


async def test_retry_stops_immediately_on_permanent_404():
    attempts = {"count": 0}

    async def perm_fail() -> str:
        attempts["count"] += 1
        raise RuntimeError("404 NOT_FOUND")

    with pytest.raises(RuntimeError, match="404"):
        await run_with_retry_and_timeout(
            perm_fail,
            timeout_seconds=2.0,
            max_attempts=3,
            operation_name="test_perm",
        )
    assert attempts["count"] == 1


async def test_timeout_enforced():
    async def slow() -> str:
        await asyncio.sleep(1.0)
        return "done"

    with pytest.raises(TimeoutError):
        await run_with_retry_and_timeout(
            slow,
            timeout_seconds=0.05,
            max_attempts=1,
            operation_name="test_slow",
        )


def test_setup_logging_creates_rotating_log_file(tmp_path: Path):
    log_path = tmp_path / "logs" / "agent.log"
    setup_logging("INFO", log_path)
    logging.getLogger("job_agent.test").info("hello structured log")
    for h in logging.getLogger().handlers:
        h.flush()
    assert log_path.exists()
    assert "hello structured log" in log_path.read_text(encoding="utf-8")


def test_parse_retry_after_seconds():
    assert parse_retry_after_seconds(RuntimeError("429 RESOURCE_EXHAUSTED retry in 32.5s")) == 33.0
    assert parse_retry_after_seconds(RuntimeError("429 Too Many Requests")) == 15.0
    assert parse_retry_after_seconds(RuntimeError("500 Internal Error")) is None
    assert parse_retry_after_seconds(RuntimeError("429 GenerateRequestsPerDayPerProjectPerModel-FreeTier")) is None


def test_daily_quota_errors_are_not_retried():
    rpd_err = RuntimeError("429 GenerateRequestsPerDayPerProjectPerModel-FreeTier daily limit exceeded")
    rpm_err = RuntimeError("429 GenerateRequestsPerMinutePerProjectPerModel-FreeTier limit: 15")
    assert is_daily_quota_error(rpd_err) is True
    assert is_transient_exception(rpd_err) is False
    assert is_daily_quota_error(rpm_err) is False
    assert is_transient_exception(rpm_err) is True


async def test_retry_aborts_immediately_on_daily_quota_or_exhausted_budget():
    attempts = {"count": 0}

    async def rpd_fail() -> str:
        attempts["count"] += 1
        raise RuntimeError("429 GenerateRequestsPerDayPerProjectPerModel-FreeTier")

    with pytest.raises(QuotaExhaustedError):
        await run_with_retry_and_timeout(
            rpd_fail,
            timeout_seconds=2.0,
            max_attempts=3,
            operation_name="test_rpd_stop",
        )
    assert attempts["count"] == 1

    async def always_true() -> bool:
        return True

    with pytest.raises(QuotaExhaustedError):
        await run_with_retry_and_timeout(
            rpd_fail,
            timeout_seconds=2.0,
            max_attempts=3,
            operation_name="test_budget_stop",
            budget_check=always_true,
        )
    assert attempts["count"] == 1


async def test_retry_reacquires_rate_limiter_on_rpm_429():
    limiter = SlidingWindowRateLimiter(rpm_limit=10, tpm_limit=50000, window_seconds=10.0)
    attempts = {"count": 0}

    async def rpm_then_ok() -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("429 GenerateRequestsPerMinute limit exceeded, retry in 0.5s")
        return "ok"

    res = await run_with_retry_and_timeout(
        rpm_then_ok,
        timeout_seconds=5.0,
        max_attempts=3,
        operation_name="test_rpm_retry",
        rate_limiter=limiter,
        estimated_tokens=200,
    )
    assert res == "ok"
    assert attempts["count"] == 2
    assert limiter.current_usage()["rpm_used"] == 2


async def test_sliding_window_rate_limiter_rpm_and_tpm():
    limiter = SlidingWindowRateLimiter(rpm_limit=2, tpm_limit=1000, window_seconds=0.15)
    await limiter.acquire(300)
    await limiter.acquire(300)
    usage = limiter.current_usage()
    assert usage["rpm_used"] == 2
    assert usage["tpm_used"] == 600

    # 3rd call must wait ~0.15s until the window slides
    t0 = asyncio.get_running_loop().time()
    await limiter.acquire(200)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed >= 0.10
