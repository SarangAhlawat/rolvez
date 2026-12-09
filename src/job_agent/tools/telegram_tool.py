"""Telegram Bot notification & inline-button confirmation tool."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from job_agent.config import Settings, get_settings
from job_agent.db import JobDatabase
from job_agent.models import ApplicationStatus, JobRecord
from job_agent.resilience import run_with_retry_and_timeout

logger = logging.getLogger(__name__)


class TelegramTool:
    """Sends interactive job approval cards and processes Confirm/Skip/Regenerate callbacks."""

    def __init__(self, db: JobDatabase, settings: Settings | None = None) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self._app: Application | None = None
        self.on_confirm_callback: Callable[[str], Awaitable[str]] | None = None
        self.on_skip_callback: Callable[[str], Awaitable[str]] | None = None
        self.on_regen_callback: Callable[[str], Awaitable[JobRecord | None]] | None = None
        self.on_search_now_callback: Callable[[], Awaitable[str]] | None = None
        self.on_poll_now_callback: Callable[[], Awaitable[str]] | None = None
        self.on_timer_callback: Callable[[], Awaitable[str]] | None = None
        self.on_gaps_callback: Callable[[], Awaitable[str]] | None = None
        self.on_quota_callback: Callable[[], Awaitable[str]] | None = None

    BOT_COMMANDS: list[tuple[str, str]] = [
        ("start", "Activate bot and show Chat ID + commands"),
        ("help", "List all available bot commands"),
        ("status", "Queue and application status counts"),
        ("pending", "Send pending job cards awaiting confirmation"),
        ("search_now", "Run a job discovery search cycle immediately"),
        ("poll_now", "Poll Google Sheet confirmations immediately"),
        ("timer", "Show next scheduled search & sheet poll countdowns"),
        ("gaps", "View new tool/connector capability gap analysis"),
        ("quota", "View daily API usage and rate-limit status"),
    ]

    @property
    def is_configured(self) -> bool:
        tok = (self.settings.telegram_bot_token or "").strip()
        cid = (self.settings.telegram_chat_id or "").strip()
        return bool(tok and not tok.startswith("your_") and cid and not cid.startswith("your_"))

    def _build_app(self) -> Application:
        if self._app is None:
            self._app = (
                Application.builder()
                .token(self.settings.telegram_bot_token)
                .connect_timeout(15.0)
                .read_timeout(20.0)
                .write_timeout(20.0)
                .build()
            )
            self._app.add_handler(CommandHandler("start", self._cmd_start))
            self._app.add_handler(CommandHandler("help", self._cmd_help))
            self._app.add_handler(CommandHandler("status", self._cmd_status))
            self._app.add_handler(CommandHandler("pending", self._cmd_pending))
            self._app.add_handler(CommandHandler("search_now", self._cmd_search_now))
            self._app.add_handler(CommandHandler("poll_now", self._cmd_poll_now))
            self._app.add_handler(CommandHandler("timer", self._cmd_timer))
            self._app.add_handler(CommandHandler("gaps", self._cmd_gaps))
            self._app.add_handler(CommandHandler("quota", self._cmd_quota))
            self._app.add_handler(CallbackQueryHandler(self._handle_callback))
        return self._app

    def format_job_card(self, job: JobRecord) -> tuple[str, InlineKeyboardMarkup]:
        """Render an HTML Telegram message previewing exact application payload + buttons."""
        gaps = ", ".join(job.skill_gap.missing_skills[:4] + job.skill_gap.missing_tools[:3]) or "Strong match"
        comp = job.compensation.raw_text
        if job.compensation.monthly_min_inr:
            comp += f" (~₹{int(job.compensation.monthly_min_inr):,}/mo)"

        preview = job.draft.preview_text()
        if len(preview) > 1600:
            preview = preview[:1600] + "\n... [truncated]"

        msg = (
            f"<b>🎯 {html.escape(job.title)}</b>\n"
            f"🏢 <b>Company:</b> {html.escape(job.company)}\n"
            f"📍 <b>Location:</b> {html.escape(job.location)} | <b>Type:</b> {html.escape(job.job_type.value)}\n"
            f"💰 <b>Compensation:</b> {html.escape(comp)}\n"
            f"🌐 <b>Source:</b> {html.escape(job.platform)} | <b>Posted:</b> {html.escape(job.posted_time)}\n"
            f"📊 <b>Match Score:</b> {job.skill_gap.match_score}/100\n"
            f"🧩 <b>Skill/Tool Gaps:</b> {html.escape(gaps)}\n"
            f"🆔 <code>{job.job_id}</code>\n\n"
            f"<b>📝 Exact Draft Payload to Submit ({html.escape(job.draft.channel.value)}):</b>\n"
            f"<pre>{html.escape(preview)}</pre>"
        )

        url_row = (
            [InlineKeyboardButton("🔗 View Posting", url=job.url)]
            if (job.url or "").startswith(("http://", "https://"))
            else []
        )
        keyboard = InlineKeyboardMarkup(
            [
                url_row + [InlineKeyboardButton("✅ Confirm & Apply", callback_data=f"confirm:{job.job_id}")],
                [
                    InlineKeyboardButton("🔄 Regenerate Draft", callback_data=f"regen:{job.job_id}"),
                    InlineKeyboardButton("⏭️ Skip", callback_data=f"skip:{job.job_id}"),
                ],
            ]
        )
        return msg, keyboard

    async def send_job_for_approval(self, job: JobRecord) -> int | None:
        """Send a job card with View / Confirm / Regenerate / Skip buttons to the user."""
        if not self.is_configured:
            logger.info("Telegram not configured; skipping notification for %s", job.job_id)
            return None
        app = self._build_app()
        text, markup = self.format_job_card(job)
        sent = await run_with_retry_and_timeout(
            lambda: app.bot.send_message(
                chat_id=self.settings.telegram_chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            ),
            timeout_seconds=self.settings.http_timeout_seconds,
            max_attempts=self.settings.retry_max_attempts,
            operation_name=f"telegram.send_job({job.job_id})",
        )
        return sent.message_id

    async def send_text(self, text: str) -> None:
        if not self.is_configured:
            return
        app = self._build_app()
        await run_with_retry_and_timeout(
            lambda: app.bot.send_message(
                chat_id=self.settings.telegram_chat_id,
                text=text[:4000],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            ),
            timeout_seconds=self.settings.http_timeout_seconds,
            max_attempts=self.settings.retry_max_attempts,
            operation_name="telegram.send_text",
        )

    async def send_photo_alert(self, photo_path: str, caption: str) -> None:
        if not self.is_configured:
            return
        target = Path(photo_path)
        if not target.is_file():
            logger.warning("Photo alert path missing or not a file: %s", photo_path)
            return
        app = self._build_app()

        async def _send() -> None:
            with target.open("rb") as f:
                await app.bot.send_photo(
                    chat_id=self.settings.telegram_chat_id,
                    photo=f,
                    caption=caption[:1000],
                )

        await run_with_retry_and_timeout(
            _send,
            timeout_seconds=self.settings.http_timeout_seconds,
            max_attempts=self.settings.retry_max_attempts,
            operation_name="telegram.send_photo_alert",
        )

    async def start_polling_background(self) -> None:
        """Start Telegram bot polling inside an existing asyncio event loop."""
        if not self.is_configured:
            logger.warning("Telegram bot disabled (TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing).")
            return
        app = self._build_app()
        await app.initialize()
        try:
            await app.bot.set_my_commands([BotCommand(cmd, desc) for cmd, desc in self.BOT_COMMANDS])
        except Exception as exc:
            logger.debug("Could not register Telegram command menu: %s", exc)
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram bot polling started.")

    async def stop(self) -> None:
        if self._app is not None:
            try:
                if self._app.updater and self._app.updater.running:
                    await self._app.updater.stop()
                await self._app.stop()
                await self._app.shutdown()
            except Exception as exc:
                logger.debug("Telegram shutdown warning: %s", exc)

    def _is_authorized_chat(self, update: Update) -> bool:
        """Verify incoming Telegram update originates strictly from the configured owner chat ID."""
        expected = str(self.settings.telegram_chat_id or "").strip()
        if not expected or expected.startswith("your_") or not update.effective_chat:
            return False
        return str(update.effective_chat.id) == expected

    async def _guard_command(self, update: Update) -> bool:
        """Return True if authorized; otherwise notify caller and block command execution."""
        if self._is_authorized_chat(update):
            return True
        if update.message:
            await update.message.reply_text("Unauthorized chat ID.")
        return False

    async def _handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data:
            return
        if not self._is_authorized_chat(update):
            await query.answer("Unauthorized.", show_alert=True)
            return
        await query.answer()

        action, _, job_id = query.data.partition(":")
        if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", job_id):
            await query.message.reply_text("Invalid job reference.")
            return
        if action == "confirm":
            if self.on_confirm_callback:
                result = await self.on_confirm_callback(job_id)
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(result)
        elif action == "skip":
            if self.on_skip_callback:
                result = await self.on_skip_callback(job_id)
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(result)
        elif action == "regen":
            if self.on_regen_callback:
                updated = await self.on_regen_callback(job_id)
                if updated:
                    text, markup = self.format_job_card(updated)
                    await query.edit_message_text(
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                        disable_web_page_preview=True,
                    )

    def format_help_text(self, chat_id: int | str = "") -> str:
        lines = ["🤖 <b>AI Job Search Agent — Commands</b>"]
        if chat_id:
            lines.append(f"Your Chat ID: <code>{chat_id}</code>")
        lines.append("")
        for cmd, desc in self.BOT_COMMANDS:
            lines.append(f"/{cmd} — {html.escape(desc)}")
        return "\n".join(lines)

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id if update.effective_chat else ""
        await update.message.reply_text(self.format_help_text(chat_id), parse_mode=ParseMode.HTML)

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        await update.message.reply_text(self.format_help_text(), parse_mode=ParseMode.HTML)

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        jobs = await self.db.list_jobs(limit=500)
        counts: dict[str, int] = {}
        for j in jobs:
            counts[j.status.value] = counts.get(j.status.value, 0) + 1
        lines = [f"📊 Total tracked jobs: {len(jobs)}"]
        for status in ApplicationStatus:
            if counts.get(status.value, 0):
                lines.append(f"• {status.value}: {counts[status.value]}")
        await update.message.reply_text("\n".join(lines))

    async def _cmd_pending(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        pending = await self.db.list_jobs(status=ApplicationStatus.PENDING_REVIEW, limit=10)
        if not pending:
            await update.message.reply_text("No pending jobs awaiting review.")
            return
        for j in pending[:5]:
            await self.send_job_for_approval(j)

    async def _cmd_search_now(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        await update.message.reply_text("🔍 Running immediate job search cycle...")
        if self.on_search_now_callback:
            summary = await self.on_search_now_callback()
            await update.message.reply_text(summary)

    async def _cmd_poll_now(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        if self.on_poll_now_callback:
            summary = await self.on_poll_now_callback()
            await update.message.reply_text(summary)

    async def _cmd_timer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        if self.on_timer_callback:
            summary = await self.on_timer_callback()
            await update.message.reply_text(summary, parse_mode=ParseMode.HTML)

    async def _cmd_gaps(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        if self.on_gaps_callback:
            summary = await self.on_gaps_callback()
            await update.message.reply_text(summary[:4000])

    async def _cmd_quota(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_command(update):
            return
        if self.on_quota_callback:
            summary = await self.on_quota_callback()
            await update.message.reply_text(summary[:4000], parse_mode=ParseMode.HTML)
