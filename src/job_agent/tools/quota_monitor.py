"""API rate-limit & daily quota monitor with debounced Telegram reminders."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from job_agent.config import Settings, get_settings
from job_agent.db import JobDatabase
from job_agent.resilience import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def pacific_today() -> date:
    """Gemini API RPD quotas reset at midnight Pacific time (`America/Los_Angeles`)."""
    return datetime.now(PACIFIC_TZ).date()


def next_pacific_midnight_iso() -> str:
    now_pt = datetime.now(PACIFIC_TZ)
    next_mid = datetime.combine(now_pt.date() + timedelta(days=1), datetime.min.time(), tzinfo=PACIFIC_TZ)
    return next_mid.astimezone(ZoneInfo("Asia/Kolkata")).isoformat()

QUOTA_ERROR_SIGNALS = (
    "429",
    "resource_exhausted",
    "quota",
    "rate limit",
    "ratelimitexceeded",
    "too many requests",
    "daily limit",
    "retryafter",
)


def is_quota_or_rate_limit_error(exc: Exception | str) -> bool:
    text = str(exc).lower()
    return any(sig in text for sig in QUOTA_ERROR_SIGNALS)


class QuotaMonitor:
    """Tracks daily API usage, detects 429/quota errors, and dispatches debounced reminders."""

    def __init__(
        self,
        db: JobDatabase,
        settings: Settings | None = None,
        notify_fn: Callable[[str], Awaitable[None]] | None = None,
        gemini_limiter: SlidingWindowRateLimiter | None = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.notify_fn = notify_fn
        self.gemini_limiter = gemini_limiter

    def _soft_limit_for(self, provider: str) -> int:
        limits = {
            "gemini": self.settings.gemini_daily_soft_limit,
            "gemini_search": self.settings.gemini_search_grounding_rpd,
            "sheets": self.settings.sheets_daily_soft_limit,
            "gmail": self.settings.gmail_daily_soft_limit,
            "telegram": 5000,
        }
        return limits.get(provider, 1000)

    async def is_daily_budget_exhausted(self, provider: str = "gemini") -> bool:
        today = pacific_today()
        rows = await self.db.get_daily_api_usage(today)
        for r in rows:
            if r["provider"] == provider:
                return r["calls_count"] >= self._soft_limit_for(provider)
        return False

    async def record_call(self, provider: str, error: Exception | str | None = None) -> None:
        today = pacific_today()
        is_rl = error is not None and is_quota_or_rate_limit_error(error)
        err_text = str(error)[:400] if is_rl else ""

        try:
            row = await self.db.record_api_usage(
                provider=provider,
                usage_date=today,
                calls_delta=1,
                rate_limit_delta=1 if is_rl else 0,
                last_error=err_text,
            )
        except Exception as exc:
            logger.debug("Quota DB record skipped: %s", exc)
            return

        soft_limit = self._soft_limit_for(provider)
        warn_at = int(soft_limit * (self.settings.quota_warn_percent / 100.0))
        near_limit = row["calls_count"] >= warn_at

        if not (is_rl or near_limit):
            return

        last_rem = row.get("last_reminded_at")
        cooldown = timedelta(minutes=self.settings.quota_reminder_cooldown_minutes)
        now = datetime.now(timezone.utc)
        if isinstance(last_rem, datetime):
            if last_rem.tzinfo is None:
                last_rem = last_rem.replace(tzinfo=timezone.utc)
            if now - last_rem < cooldown:
                return

        await self.db.mark_quota_reminded(provider, today)
        pct = min(100, round((row["calls_count"] / max(1, soft_limit)) * 100, 1))
        if is_rl:
            msg = (
                f"🚨 <b>API Rate-Limit / Quota Alert ({provider.upper()})</b>\n"
                f"• Today's calls: {row['calls_count']} / {soft_limit} ({pct}%)\n"
                f"• Rate-limit hits today: {row['rate_limit_hits']}\n"
                f"• Error: <code>{err_text[:220]}</code>\n"
                "Tip: Check quota or increase interval in Dashboard / .env."
            )
        else:
            msg = (
                f"⚠️ <b>API Quota Reminder ({provider.upper()})</b>\n"
                f"Usage reached <b>{pct}%</b> ({row['calls_count']} / {soft_limit} daily soft limit)."
            )

        logger.warning("Quota alert triggered for %s: %s", provider, msg)
        if self.notify_fn:
            try:
                await self.notify_fn(msg)
            except Exception as exc:
                logger.debug("Quota notify failed: %s", exc)

    async def send_test_reminder(self) -> str:
        msg = (
            "🔔 <b>Test API Quota Reminder</b>\n"
            "Your quota & rate-limit reminder channel is working. "
            f"Thresholds: Gemini {self.settings.gemini_daily_soft_limit}/day, "
            f"Sheets {self.settings.sheets_daily_soft_limit}/day, "
            f"Gmail {self.settings.gmail_daily_soft_limit}/day (warn at {self.settings.quota_warn_percent}%)."
        )
        if self.notify_fn:
            await self.notify_fn(msg)
            return "Test reminder sent to Telegram."
        return "Telegram not configured; logged test reminder locally."

    async def get_status_summary(self) -> dict[str, Any]:
        today = pacific_today()
        rows = await self.db.get_daily_api_usage(today)
        by_provider = {r["provider"]: r for r in rows}

        providers = []
        active_alerts = []
        for p in ("gemini", "gemini_search", "sheets", "gmail", "telegram"):
            soft_limit = self._soft_limit_for(p)
            r = by_provider.get(
                p,
                {
                    "provider": p,
                    "usage_date": today.isoformat(),
                    "calls_count": 0,
                    "rate_limit_hits": 0,
                    "last_error": "",
                    "last_reminded_at": None,
                    "alert_acknowledged": False,
                },
            )
            pct = min(100.0, round((r["calls_count"] / max(1, soft_limit)) * 100.0, 1))
            status = "ok"
            if r["rate_limit_hits"] > 0:
                status = "rate_limited"
            elif pct >= self.settings.quota_warn_percent:
                status = "warning"

            item = {
                **r,
                "soft_limit": soft_limit,
                "usage_percent": pct,
                "status": status,
            }
            providers.append(item)
            if status != "ok" and not r["alert_acknowledged"]:
                active_alerts.append(item)

        window_usage = (
            self.gemini_limiter.current_usage()
            if self.gemini_limiter
            else {
                "rpm_used": 0,
                "rpm_limit": self.settings.gemini_rpm_limit,
                "tpm_used": 0,
                "tpm_limit": self.settings.gemini_tpm_limit,
            }
        )
        return {
            "date": today.isoformat(),
            "reset_timezone": "America/Los_Angeles (Midnight PT)",
            "next_rpd_reset_at": next_pacific_midnight_iso(),
            "warn_percent": self.settings.quota_warn_percent,
            "cooldown_minutes": self.settings.quota_reminder_cooldown_minutes,
            "gemini_window": {
                **window_usage,
                "rpm_free_tier_max": 15,
                "tpm_free_tier_max": 250000,
                "rpd_free_tier_max": 500,
            },
            "providers": providers,
            "active_alerts": active_alerts,
        }
