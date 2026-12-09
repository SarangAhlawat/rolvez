"""Tests for API quota monitor reminders and FastAPI dashboard routes."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from job_agent import main as main_module
from job_agent.config import Settings
from job_agent.db import JobDatabase
from job_agent.models import ApplicationStatus, DraftApplication, JobRecord, JobType
from job_agent.tools.quota_monitor import QuotaMonitor, is_quota_or_rate_limit_error, next_pacific_midnight_iso, pacific_today
from job_agent.tools.telegram_tool import TelegramTool


def test_quota_error_detection():
    assert is_quota_or_rate_limit_error("429 RESOURCE_EXHAUSTED: quota exceeded") is True
    assert is_quota_or_rate_limit_error("Too Many Requests") is True
    assert is_quota_or_rate_limit_error("Connection timeout") is False
    assert pacific_today().isoformat() in next_pacific_midnight_iso() or len(next_pacific_midnight_iso()) > 10


async def test_quota_monitor_reminders_and_cooldown(tmp_path: Path):
    db = JobDatabase(tmp_path / "quota.db")
    await db.init()

    sent_messages: list[str] = []

    async def fake_notify(msg: str) -> None:
        sent_messages.append(msg)

    settings = Settings(
        GEMINI_DAILY_SOFT_LIMIT=10,
        QUOTA_WARN_PERCENT=80,
        QUOTA_REMINDER_COOLDOWN_MINUTES=30,
    )
    qm = QuotaMonitor(db=db, settings=settings, notify_fn=fake_notify)

    # First 7 calls: below 80% warning threshold -> no reminder
    for _ in range(7):
        await qm.record_call("gemini")
    assert len(sent_messages) == 0

    # 8th call hits 80% -> sends reminder once
    await qm.record_call("gemini")
    assert len(sent_messages) == 1
    assert "80.0%" in sent_messages[0]

    # 9th call within 30-min cooldown -> debounced (no duplicate spam)
    await qm.record_call("gemini", error=RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert len(sent_messages) == 1

    summary = await qm.get_status_summary()
    gemini_row = next(p for p in summary["providers"] if p["provider"] == "gemini")
    assert gemini_row["calls_count"] == 9
    assert gemini_row["rate_limit_hits"] == 1
    assert gemini_row["status"] == "rate_limited"
    assert len(summary["active_alerts"]) == 1
    await db.dispose()


async def test_dashboard_and_quota_endpoints(tmp_path: Path):
    db = JobDatabase(tmp_path / "dash.db")
    await db.init()
    job = JobRecord(
        job_id="dashjob000001",
        company="Sarvam AI",
        title="Applied AI Intern",
        url="https://jobs.ashbyhq.com/sarvam/1",
        platform="company_ashby",
        location="Remote",
        job_type=JobType.INTERNSHIP,
        draft=DraftApplication(cover_note_or_email_body="Draft body"),
    )
    await db.upsert_job(job)

    orig_db = main_module.orchestrator.db
    orig_qm = main_module.orchestrator.quota_monitor
    orig_sync = main_module.orchestrator.sheets.sync_job_row
    try:
        main_module.orchestrator.db = db
        main_module.orchestrator.quota_monitor = QuotaMonitor(db=db, settings=main_module.settings)
        main_module.orchestrator.sheets.sync_job_row = AsyncMock()

        client = TestClient(main_module.app, raise_server_exceptions=True)
        resp_html = client.get("/")
        assert resp_html.status_code == 200
        assert "AI Job & Internship Agent Dashboard" in resp_html.text

        resp_jobs = client.get("/jobs")
        assert resp_jobs.status_code == 200
        assert len(resp_jobs.json()) == 1

        resp_skip = client.post(f"/jobs/{job.job_id}/skip")
        assert resp_skip.status_code == 200
        assert resp_skip.json()["status"] == ApplicationStatus.SKIPPED.value

        resp_quota = client.get("/quota")
        assert resp_quota.status_code == 200
        q_json = resp_quota.json()
        assert len(q_json["providers"]) == 5
        assert "America/Los_Angeles" in q_json["reset_timezone"]
        assert q_json["gemini_window"]["rpm_free_tier_max"] == 15
        assert q_json["gemini_window"]["rpd_free_tier_max"] == 500

        resp_ack = client.post("/quota/ack")
        assert resp_ack.status_code == 200

        resp_sched = client.get("/scheduler")
        assert resp_sched.status_code == 200
        assert "search_interval_minutes" in resp_sched.json()
        assert "sheet_poll_interval_seconds" in resp_sched.json()

        main_module.orchestrator.poll_and_apply_confirmed = AsyncMock(return_value=[])
        resp_poll = client.post("/jobs/poll-sheet-now")
        assert resp_poll.status_code == 200
        assert resp_poll.json()["processed_confirmed"] == 0

        resp_tools = client.get("/tools")
        assert resp_tools.status_code == 200
        tools_data = resp_tools.json()
        assert tools_data["total"] >= 10
        assert any(t["name"] == "search_jobs_tool" for t in tools_data["tools"])

        resp_logs = client.get("/logs?lines=50&level=ALL")
        assert resp_logs.status_code == 200
        assert "lines" in resp_logs.json()
        assert resp_logs.headers.get("x-content-type-options") == "nosniff"
        assert resp_logs.headers.get("x-frame-options") == "DENY"

        # Input validation checks
        assert client.post("/agent/ask", json={"prompt": "   "}).status_code == 422
        assert client.post("/sheet/edit", json={"instruction": ""}).status_code == 422
        assert client.post("/jobs/bad!id/skip").status_code == 422
        assert client.get("/jobs?limit=50000").status_code == 422
    finally:
        main_module.orchestrator.db = orig_db
        main_module.orchestrator.quota_monitor = orig_qm
        main_module.orchestrator.sheets.sync_job_row = orig_sync
        await db.dispose()


async def test_telegram_rejects_unauthorized_chat(tmp_path: Path):
    db = JobDatabase(tmp_path / "tg_auth.db")
    await db.init()
    tg = TelegramTool(
        db=db,
        settings=Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456:fake_token", TELEGRAM_CHAT_ID="999000111"),
    )

    stranger_msg = SimpleNamespace(reply_text=AsyncMock())
    stranger_update = SimpleNamespace(effective_chat=SimpleNamespace(id=12345), message=stranger_msg)
    await tg._cmd_status(stranger_update, None)
    stranger_msg.reply_text.assert_awaited_once_with("Unauthorized chat ID.")

    cb_reply = SimpleNamespace(reply_text=AsyncMock())
    cb_query = SimpleNamespace(data="confirm:job1234", answer=AsyncMock(), message=cb_reply)
    stranger_cb_update = SimpleNamespace(effective_chat=SimpleNamespace(id=12345), callback_query=cb_query)
    tg.on_confirm_callback = AsyncMock(return_value="ok")
    await tg._handle_callback(stranger_cb_update, None)
    cb_query.answer.assert_awaited_once_with("Unauthorized.", show_alert=True)
    tg.on_confirm_callback.assert_not_awaited()

    owner_msg = SimpleNamespace(reply_text=AsyncMock())
    owner_update = SimpleNamespace(effective_chat=SimpleNamespace(id=999000111), message=owner_msg)
    await tg._cmd_status(owner_update, None)
    assert "Total tracked jobs" in owner_msg.reply_text.call_args.args[0]
    await db.dispose()
