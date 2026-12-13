# Copyright (C) 2026 Sarang Ahlawat
# SPDX-License-Identifier: AGPL-3.0-or-later
"""FastAPI + APScheduler + Telegram polling + Frontend Dashboard runtime daemon."""

from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Path as FastAPIPath, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

from job_agent.agent.graph import JobAgentOrchestrator
from job_agent.agent.tool_registry import build_langchain_tools
from job_agent.config import get_settings, load_yaml_config
from job_agent.logging_config import setup_logging
from job_agent.models import ApplicationStatus
from job_agent.tools.quota_monitor import pacific_today

settings = get_settings()
setup_logging(settings.log_level, settings.log_file_path)
logger = logging.getLogger(__name__)

orchestrator = JobAgentOrchestrator(settings=settings)
scheduler = AsyncIOScheduler()
DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "dashboard" / "index.html"

routine_state: dict[str, object] = {
    "search_in_progress": False,
    "last_search_run_at": None,
    "last_search_summary": None,
    "sheet_poll_in_progress": False,
    "last_sheet_poll_at": None,
    "last_sheet_poll_count": 0,
}


async def _scheduled_discovery_job() -> dict:
    if routine_state["search_in_progress"]:
        return {"skipped": True, "reason": "Discovery already running"}
    routine_state["search_in_progress"] = True
    try:
        res = await orchestrator.run_discovery_cycle()
        summary = {
            "raw_scraped": len(res["raw_jobs"]),
            "new_matching_jobs": len(res["enriched_jobs"]),
            "sheet_rows_added": res["sheet_rows_added"],
            "telegram_sent": res["telegram_sent"],
        }
        routine_state["last_search_run_at"] = datetime.now(timezone.utc).isoformat()
        routine_state["last_search_summary"] = summary
        return summary
    finally:
        routine_state["search_in_progress"] = False


async def _scheduled_sheet_poll_job() -> dict:
    if routine_state["sheet_poll_in_progress"]:
        return {"skipped": True, "reason": "Sheet poll already running"}
    routine_state["sheet_poll_in_progress"] = True
    try:
        outcomes = await orchestrator.poll_and_apply_confirmed()
        routine_state["last_sheet_poll_at"] = datetime.now(timezone.utc).isoformat()
        routine_state["last_sheet_poll_count"] = len(outcomes)
        return {"processed_confirmed": len(outcomes)}
    finally:
        routine_state["sheet_poll_in_progress"] = False


JobIdPath = Annotated[str, FastAPIPath(pattern=r"^[A-Za-z0-9_-]{3,64}$")]
_SECRET_LOG_RE = re.compile(r"(AIza[0-9A-Za-z_-]{20,}|bot\d{6,}:[0-9A-Za-z_-]{20,})")


class AskRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=4000)

    @field_validator("prompt")
    @classmethod
    def _strip_prompt(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("Prompt must not be blank.")
        return clean


class ConfirmRequest(BaseModel):
    email_subject: str | None = Field(default=None, max_length=300)
    cover_note_or_email_body: str | None = Field(default=None, max_length=15000)


class ManualStatusRequest(BaseModel):
    manual_status: str = Field(default="", max_length=80)


class SheetEditRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=2000)

    @field_validator("instruction")
    @classmethod
    def _strip_instruction(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("Instruction must not be blank.")
        return clean


async def _telegram_timer_text() -> str:
    st = await get_scheduler_status()
    now = datetime.now(timezone.utc)

    def _fmt_rem(iso_str: str | None) -> str:
        if not iso_str:
            return "not scheduled"
        diff = max(0, int((datetime.fromisoformat(iso_str) - now).total_seconds()))
        m, s = divmod(diff, 60)
        return f"{m}m {s:02d}s" if m else f"{s}s"

    return (
        "⏱️ <b>Routine Timers</b>\n"
        f"• <b>Discovery Search ({st['search_interval_minutes']}m):</b> "
        f"{'Running now...' if st['search_in_progress'] else 'Next in ' + _fmt_rem(st['next_search_run_at'])}\n"
        f"• <b>Sheet Poll ({st['sheet_poll_interval_seconds']}s):</b> "
        f"{'Polling now...' if st['sheet_poll_in_progress'] else 'Next in ' + _fmt_rem(st['next_sheet_poll_at'])}"
    )


async def _telegram_poll_now_text() -> str:
    res = await poll_sheet_now()
    if res.get("skipped"):
        return f"⏳ {res.get('reason', 'Poll already running')}"
    return f"📋 Sheet polled ({res.get('processed_confirmed', 0)} confirmed processed)."


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await orchestrator.db.init()
    if orchestrator.sheets.is_configured:
        try:
            url = await orchestrator.sheets.ensure_initialized()
            logger.info("Google Sheet ready: %s", url)
            sync_res = await orchestrator.sync_all_db_to_sheet(overwrite_all=False)
            logger.info("Initial DB->Sheet sync: %s", sync_res)
        except Exception as exc:
            logger.warning("Google Sheet init warning: %s", exc)

    orchestrator.telegram.on_timer_callback = _telegram_timer_text
    orchestrator.telegram.on_poll_now_callback = _telegram_poll_now_text
    await orchestrator.telegram.start_polling_background()

    scheduler.add_job(
        _scheduled_discovery_job,
        trigger="interval",
        minutes=settings.search_interval_minutes,
        id="job_discovery_30m",
        replace_existing=True,
    )
    scheduler.add_job(
        _scheduled_sheet_poll_job,
        trigger="interval",
        seconds=settings.sheet_poll_interval_seconds,
        id="sheet_confirmation_poll",
        replace_existing=True,
    )
    scheduler.start()
    logger.info(
        "Scheduler running: search every %d min, sheet poll every %d sec.",
        settings.search_interval_minutes,
        settings.sheet_poll_interval_seconds,
    )
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)
        await orchestrator.telegram.stop()
        await orchestrator.db.dispose()


app = FastAPI(title="Rolvez - AI Job Search & Outreach Agent", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    if not DASHBOARD_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="Dashboard HTML not found")
    return HTMLResponse(content=DASHBOARD_HTML_PATH.read_text(encoding="utf-8"))


@app.get("/health")
async def health():
    profile = load_yaml_config("candidate_profile.yaml")
    sheet_url = (
        f"https://docs.google.com/spreadsheets/d/{settings.google_sheet_id}"
        if settings.google_sheet_id
        else ""
    )
    return {
        "status": "ok",
        "candidate_name": profile.get("name", "Job Seeker"),
        "candidate_subtitle": profile.get("experience_level", "Fresher & Internships"),
        "user_data_dir": str(settings.user_data_path),
        "database_dialect": orchestrator.db.engine.dialect.name,
        "llm_provider": orchestrator.llm.provider,
        "llm_model": orchestrator.llm.active_model(),
        "llm_configured": orchestrator.llm.is_configured,
        "gemini_configured": orchestrator.llm.is_configured,
        "gemini_model": orchestrator.llm.active_model(),
        "sheets_configured": orchestrator.sheets.is_configured,
        "sheet_url": sheet_url,
        "gmail_authorized": orchestrator.gmail.is_authorized,
        "telegram_configured": orchestrator.telegram.is_configured,
        "search_interval_minutes": settings.search_interval_minutes,
        "require_explicit_confirmation": settings.require_explicit_confirmation,
        "auto_apply_enabled": settings.auto_apply_enabled,
    }


@app.get("/jobs")
async def list_jobs(status: str | None = None, limit: int = Query(default=200, ge=1, le=1000)):
    try:
        st = ApplicationStatus(status) if status else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid status filter: {status}") from exc
    jobs = await orchestrator.db.list_jobs(status=st, limit=limit)
    return [j.model_dump(mode="json") for j in jobs]


@app.get("/scheduler")
async def get_scheduler_status():
    search_job = scheduler.get_job("job_discovery_30m") if scheduler.running else None
    poll_job = scheduler.get_job("sheet_confirmation_poll") if scheduler.running else None
    return {
        "scheduler_running": scheduler.running,
        "search_interval_minutes": settings.search_interval_minutes,
        "next_search_run_at": search_job.next_run_time.isoformat() if (search_job and search_job.next_run_time) else None,
        "last_search_run_at": routine_state["last_search_run_at"],
        "search_in_progress": routine_state["search_in_progress"],
        "last_search_summary": routine_state["last_search_summary"],
        "sheet_poll_interval_seconds": settings.sheet_poll_interval_seconds,
        "next_sheet_poll_at": poll_job.next_run_time.isoformat() if (poll_job and poll_job.next_run_time) else None,
        "last_sheet_poll_at": routine_state["last_sheet_poll_at"],
        "sheet_poll_in_progress": routine_state["sheet_poll_in_progress"],
        "last_sheet_poll_count": routine_state["last_sheet_poll_count"],
    }


@app.post("/jobs/search-now")
async def search_now():
    summary = await _scheduled_discovery_job()
    if scheduler.running and scheduler.get_job("job_discovery_30m"):
        scheduler.reschedule_job(
            "job_discovery_30m",
            trigger="interval",
            minutes=settings.search_interval_minutes,
        )
    return summary


@app.post("/jobs/poll-sheet-now")
async def poll_sheet_now():
    summary = await _scheduled_sheet_poll_job()
    if scheduler.running and scheduler.get_job("sheet_confirmation_poll"):
        scheduler.reschedule_job(
            "sheet_confirmation_poll",
            trigger="interval",
            seconds=settings.sheet_poll_interval_seconds,
        )
    return summary


@app.post("/jobs/sync-sheet")
async def sync_db_to_sheet(overwrite_all: bool = False):
    try:
        res = await orchestrator.sync_two_way(overwrite_all=overwrite_all)
        return res
    except Exception as exc:
        logger.exception("Two-way Sheet sync failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/jobs/{job_id}/manual-status")
async def set_manual_status(job_id: JobIdPath, body: ManualStatusRequest):
    job = await orchestrator.db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job.manual_status = body.manual_status.strip()
    if "applied" in job.manual_status.lower():
        job.status = ApplicationStatus.APPLIED
        job.result_notes = f"Manual Status: {job.manual_status}"
    elif job.manual_status.lower() in ("rejected", "not interested"):
        job.status = ApplicationStatus.SKIPPED
        job.result_notes = f"Manual Status: {job.manual_status}"
    elif job.manual_status:
        job.result_notes = f"Manual Status: {job.manual_status}"
    await orchestrator.db.upsert_job(job)
    try:
        await orchestrator.sheets.sync_job_row(job)
    except Exception as exc:
        logger.warning("Sheet sync warning on manual status: %s", exc)
    return job.model_dump(mode="json")


@app.post("/sheet/edit")
async def edit_google_sheet(req: SheetEditRequest):
    try:
        jobs = await orchestrator.db.list_jobs(limit=500)
        res = await orchestrator.sheets.edit_sheet_by_instruction(req.instruction, jobs, orchestrator.llm)
        return res
    except Exception as exc:
        logger.exception("Sheet edit failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/jobs/{job_id}/confirm")
async def confirm_and_apply(job_id: JobIdPath, body: ConfirmRequest | None = None):
    job = await orchestrator.db.mark_confirmed(job_id, via="dashboard")
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if body:
        if body.email_subject is not None:
            job.draft.email_subject = body.email_subject
        if body.cover_note_or_email_body is not None:
            job.draft.cover_note_or_email_body = body.cover_note_or_email_body
        await orchestrator.db.upsert_job(job)

    try:
        await orchestrator.sheets.sync_job_row(job)
    except Exception as exc:
        logger.warning("Sheet sync warning on confirm: %s", exc)
    outcome = await orchestrator.applier.apply(job)
    refreshed = await orchestrator.db.get_job(job_id)
    if refreshed:
        try:
            await orchestrator.sheets.sync_job_row(refreshed)
        except Exception as exc:
            logger.warning("Sheet sync warning post-apply: %s", exc)
    return outcome.model_dump(mode="json")


@app.post("/jobs/{job_id}/skip")
async def skip_job(job_id: JobIdPath):
    job = await orchestrator.db.update_status(job_id, ApplicationStatus.SKIPPED, "Skipped via Dashboard")
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        await orchestrator.sheets.sync_job_row(job)
    except Exception as exc:
        logger.warning("Sheet sync warning on skip: %s", exc)
    return job.model_dump(mode="json")


@app.post("/jobs/{job_id}/regenerate")
async def regenerate_job_draft(job_id: JobIdPath):
    job = await orchestrator.handle_telegram_regen(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.model_dump(mode="json")


@app.get("/gaps")
async def get_capability_gaps():
    gaps = await orchestrator.db.list_capability_gaps()
    return [g.model_dump(mode="json") for g in gaps]


@app.post("/gaps/analyze")
async def analyze_gaps():
    gaps = await orchestrator.analyzer.analyze_agent_capability_gaps()
    return [g.model_dump(mode="json") for g in gaps]


@app.get("/failures")
async def get_recent_failures(limit: int = Query(default=30, ge=1, le=500)):
    return await orchestrator.db.get_recent_failures(limit=limit)


@app.get("/tools")
async def get_tools_catalog():
    """Return all registered LangGraph tools and core pipeline services with usage guidance."""
    lc_tools = build_langchain_tools(orchestrator.toolbox)
    jobs = await orchestrator.db.list_jobs(limit=500)
    gaps = await orchestrator.db.list_capability_gaps()
    failures = await orchestrator.db.get_recent_failures(limit=500)
    quota = await orchestrator.quota_monitor.get_status_summary()
    usage_by_provider = {p["provider"]: p["calls_count"] for p in quota["providers"]}

    tool_meta = {
        "search_jobs_tool": {
            "category": "Discovery",
            "module": "src/job_agent/tools/search_scrape.py",
            "status": "Active",
            "usage_stat": f"{len(jobs)} jobs discovered | {len(failures)} failures logged",
            "example": "Search company_watchlist and linkedin for AI Engineer internships",
        },
        "research_company_contacts_tool": {
            "category": "Research",
            "module": "src/job_agent/tools/contact_research_tool.py",
            "status": "Active",
            "usage_stat": f"{sum(1 for j in jobs if j.recruiter_contact)} jobs with researched contacts",
            "example": "Research contacts for Sarvam AI Applied AI Engineer role",
        },
        "list_jobs_in_sheet_tool": {
            "category": "Google Sheets",
            "module": "src/job_agent/tools/sheets_tool.py",
            "status": "Configured" if orchestrator.sheets.is_configured else "Not Configured",
            "usage_stat": f"{usage_by_provider.get('sheets', 0)} Sheet API calls today",
            "example": "List recent jobs in Google Sheet",
        },
        "sync_db_to_sheet_tool": {
            "category": "Google Sheets",
            "module": "src/job_agent/tools/sheets_tool.py",
            "status": "Configured" if orchestrator.sheets.is_configured else "Not Configured",
            "usage_stat": f"{len(jobs)} rows tracked in PostgreSQL",
            "example": "Sync all database jobs to Google Sheet",
        },
        "edit_google_sheet_tool": {
            "category": "Google Sheets",
            "module": "src/job_agent/tools/sheets_tool.py",
            "status": "Configured" if (orchestrator.sheets.is_configured and orchestrator.llm.is_configured) else "Needs Gemini/Sheets",
            "usage_stat": "Persists custom layout in user_data/sheet_layout.yaml",
            "example": "Add a Priority column after Role and highlight score >= 85 in green",
        },
        "poll_sheet_confirmations_tool": {
            "category": "Google Sheets",
            "module": "src/job_agent/tools/sheets_tool.py",
            "status": "Polling every " + str(settings.sheet_poll_interval_seconds) + "s",
            "usage_stat": f"{sum(1 for j in jobs if j.confirmed)} confirmed | {sum(1 for j in jobs if j.manual_status)} manual status",
            "example": "Check Google Sheet for Confirmed or Manual Status updates",
        },
        "send_telegram_notification_tool": {
            "category": "Messaging",
            "module": "src/job_agent/tools/telegram_tool.py",
            "status": "Configured" if orchestrator.telegram.is_configured else "Not Configured",
            "usage_stat": f"{sum(1 for j in jobs if j.telegram_message_id)} cards sent",
            "example": "Send Telegram notification for job_id",
        },
        "apply_to_confirmed_job_tool": {
            "category": "Application",
            "module": "src/job_agent/tools/application_tool.py",
            "status": "Manual Mode (On Hold)" if not settings.auto_apply_enabled else "Auto-Apply Active",
            "usage_stat": f"{sum(1 for j in jobs if j.status == ApplicationStatus.APPLIED)} applied",
            "example": "Apply to confirmed job_id",
        },
        "analyze_new_tool_requirements_tool": {
            "category": "Diagnostics",
            "module": "src/job_agent/tools/requirement_analyzer.py",
            "status": "Active",
            "usage_stat": f"{len(gaps)} capability gap specs recorded",
            "example": "Analyze new tool requirements from recent failures",
        },
        "analyze_skill_gap_tool": {
            "category": "Research",
            "module": "src/job_agent/tools/requirement_analyzer.py",
            "status": "Active",
            "usage_stat": f"Min score threshold: {settings.min_match_score}/100",
            "example": "Analyze skill gap for job_id",
        },
    }

    tools_list = []
    for t in lc_tools:
        meta = tool_meta.get(t.name, {})
        tools_list.append(
            {
                "name": t.name,
                "description": t.description,
                "category": meta.get("category", "Agent Tool"),
                "module": meta.get("module", "src/job_agent/agent/tool_registry.py"),
                "status": meta.get("status", "Active"),
                "usage_stat": meta.get("usage_stat", "-"),
                "example": meta.get("example", ""),
            }
        )

    # Core supporting services not directly invoked as @tool
    tools_list.extend(
        [
            {
                "name": "ApplicationDraftTool",
                "description": "Generates role-specific email subjects, cover notes, and screening answers before confirmation.",
                "category": "Drafting",
                "module": "src/job_agent/tools/draft_tool.py",
                "status": "Active (Gemini + Deterministic Fallback)",
                "usage_stat": f"{len(jobs)} drafts generated",
                "example": "Runs automatically for every job passing filters",
            },
            {
                "name": "GmailCloudTool",
                "description": "Google Cloud Gmail API OAuth 2.0 email sender with PDF resume attachments.",
                "category": "Integrations",
                "module": "src/job_agent/tools/gmail_tool.py",
                "status": "Authorized" if orchestrator.gmail.is_authorized else "Needs auth-gmail",
                "usage_stat": f"{usage_by_provider.get('gmail', 0)} emails sent today",
                "example": ".venv/bin/rolvez auth-gmail",
            },
            {
                "name": "QuotaMonitor & SlidingWindowRateLimiter",
                "description": "Enforces 12 RPM / 220K TPM / 500 RPD Gemini free-tier limits with 429 retryDelay & Telegram reminders.",
                "category": "Reliability",
                "module": "src/job_agent/tools/quota_monitor.py",
                "status": "Active",
                "usage_stat": f"Gemini calls today: {usage_by_provider.get('gemini', 0)}/{settings.gemini_daily_soft_limit}",
                "example": "Monitored live in Routines & Quotas",
            },
        ]
    )
    return {"total": len(tools_list), "tools": tools_list}


@app.get("/logs")
async def get_recent_logs(lines: int = Query(default=200, ge=10, le=1000), level: str = "ALL"):
    """Return recent lines from the rotating application log file."""
    log_path = settings.log_file_path
    if not log_path.exists():
        return {"log_file": str(log_path), "lines": []}
    raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    lvl = level.upper().strip()
    if lvl in ("INFO", "WARNING", "ERROR", "DEBUG"):
        filtered = [ln for ln in raw_lines if f"| {lvl}" in ln]
    else:
        filtered = raw_lines
    sanitized = [_SECRET_LOG_RE.sub("[REDACTED]", ln) for ln in filtered[-lines:]]
    return {
        "log_file": str(log_path),
        "total_lines": len(raw_lines),
        "lines": sanitized,
    }


@app.get("/quota")
async def get_quota_status():
    return await orchestrator.quota_monitor.get_status_summary()


@app.post("/quota/test-reminder")
async def send_test_quota_reminder():
    msg = await orchestrator.quota_monitor.send_test_reminder()
    return {"message": msg}


@app.post("/quota/ack")
async def acknowledge_quota_alerts():
    await orchestrator.db.acknowledge_quota_alerts(pacific_today())
    return {"status": "acknowledged"}


@app.post("/agent/ask")
async def ask_agent(req: AskRequest):
    try:
        reply = await orchestrator.ask_interactive_agent(req.prompt)
        return {"reply": reply}
    except Exception as exc:
        logger.exception("Interactive agent /agent/ask failed: %s", exc)
        await orchestrator.quota_monitor.record_call("gemini", error=exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
