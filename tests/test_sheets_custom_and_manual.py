"""Tests for Manual Status sync, DB->Sheet sync, and natural-language Sheet Editor."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from job_agent import main as main_module
from job_agent.agent.graph import JobAgentOrchestrator
from job_agent.config import Settings
from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.models import ApplicationStatus, DraftApplication, JobRecord, JobType
from job_agent.tools import sheets_tool as sheets_mod
from job_agent.tools.quota_monitor import QuotaMonitor
from job_agent.tools.sheets_tool import GoogleSheetsTool, SheetEditPlan, SheetLayoutOp


async def test_manual_status_sync_from_sheet_to_postgres(tmp_path: Path):
    db = JobDatabase(tmp_path / "manual.db")
    await db.init()
    job = JobRecord(
        job_id="manual00000001",
        company="Sarvam AI",
        title="Applied AI Engineer",
        url="https://jobs.ashbyhq.com/sarvam/1",
        platform="company_ashby",
        location="Remote",
        job_type=JobType.FULL_TIME_FRESHER,
        draft=DraftApplication(cover_note_or_email_body="Pitch"),
    )
    await db.upsert_job(job)

    mock_sheets = MagicMock()
    mock_sheets.poll_sheet_decisions = AsyncMock(
        return_value={
            "confirmed": [],
            "skipped": [],
            "edited_drafts": {},
            "manual_statuses": {job.job_id: "Applied Manually"},
        }
    )
    orch = JobAgentOrchestrator(
        settings=Settings(GEMINI_API_KEY=""),
        db=db,
        sheets=mock_sheets,
    )
    await orch.poll_and_apply_confirmed()
    updated = await db.get_job(job.job_id)
    assert updated is not None
    assert updated.manual_status == "Applied Manually"
    assert updated.status == ApplicationStatus.APPLIED
    await db.dispose()


async def test_nl_sheet_editor_persists_custom_columns(tmp_path: Path, monkeypatch):
    layout_file = tmp_path / "sheet_layout.yaml"
    monkeypatch.setattr(sheets_mod, "get_layout_config_path", lambda: layout_file)

    tool = GoogleSheetsTool(Settings(GOOGLE_SERVICE_ACCOUNT_FILE=str(tmp_path / "missing.json")))
    mock_llm = MagicMock(spec=GeminiClient)
    mock_llm.is_configured = True
    mock_llm.generate_structured = AsyncMock(
        return_value=SheetEditPlan(
            summary="Added Priority column after Role",
            layout_ops=[
                SheetLayoutOp(
                    action="add_column",
                    column_header="Priority",
                    after_header="Role",
                    default_value="High",
                )
            ],
            resync_all_rows=True,
        )
    )

    job = JobRecord(
        job_id="custom00000001",
        company="Composio",
        title="AI Engineer",
        url="https://jobs.ashbyhq.com/composio/1",
        platform="company_ashby",
        location="Remote",
        job_type=JobType.INTERNSHIP,
        manual_status="Interviewing",
        draft=DraftApplication(cover_note_or_email_body="Pitch"),
    )
    res = await tool.edit_sheet_by_instruction("Add Priority column after Role", [job], mock_llm)
    assert "Priority" in res["columns"]
    assert res["columns"].index("Priority") == res["columns"].index("Role") + 1
    assert "Manual Status" in res["columns"]

    row = tool._job_to_row(job)
    assert "High" in row
    assert "Interviewing" in row


async def test_dashboard_manual_status_endpoint(tmp_path: Path):
    db = JobDatabase(tmp_path / "dash_manual.db")
    await db.init()
    job = JobRecord(
        job_id="dashmanual0001",
        company="Observe.AI",
        title="Python Backend Intern",
        url="https://boards.greenhouse.io/observeai/1",
        platform="company_greenhouse",
        location="Remote",
        job_type=JobType.INTERNSHIP,
        draft=DraftApplication(cover_note_or_email_body="Pitch"),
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
        resp = client.post(
            f"/jobs/{job.job_id}/manual-status",
            json={"manual_status": "Applied Manually"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["manual_status"] == "Applied Manually"
        assert data["status"] == ApplicationStatus.APPLIED.value
    finally:
        main_module.orchestrator.db = orig_db
        main_module.orchestrator.quota_monitor = orig_qm
        main_module.orchestrator.sheets.sync_job_row = orig_sync
        await db.dispose()


async def test_full_sheet_to_db_edits_and_manual_rows(tmp_path: Path):
    db = JobDatabase(tmp_path / "two_way.db")
    await db.init()
    existing = JobRecord(
        job_id="existing000001",
        company="Sarvam AI",
        title="Applied AI Intern",
        url="https://jobs.ashbyhq.com/sarvam/1",
        platform="company_ashby",
        location="Remote",
        job_type=JobType.INTERNSHIP,
        draft=DraftApplication(cover_note_or_email_body="Original draft"),
    )
    await db.upsert_job(existing)

    mock_sheets = MagicMock()
    mock_sheets.sync_job_row = AsyncMock()
    mock_sheets.sync_all_from_db = AsyncMock(return_value={"appended": 0, "updated": 0})
    mock_sheets.poll_sheet_decisions = AsyncMock(
        return_value={
            "confirmed": [],
            "skipped": [],
            "edited_drafts": {},
            "manual_statuses": {},
            "row_updates": {
                existing.job_id: {
                    "company": "Sarvam AI",
                    "title": "Applied AI Intern",
                    "url": "https://jobs.ashbyhq.com/sarvam/1",
                    "location": "Delhi NCR",
                    "recruiter_contact": "hr@sarvam.example",
                    "manual_status": "",
                    "result_notes": "Referred by friend",
                    "status": "Pending Review",
                    "confirmed": False,
                    "draft_payload": "Channel: email\n\nMessage / Cover Note:\nEdited pitch in Sheet!\n\nAttachment: ./user_data/resume.pdf",
                }
            },
            "new_rows": [
                {
                    "row_index": 3,
                    "job_id": "manualnew00001",
                    "company": "Krutrim AI",
                    "title": "Python AI Engineer",
                    "url": "https://krutrim.example/jobs/ai",
                    "location": "Gurugram",
                    "job_type": "full_time_fresher",
                    "platform": "google_sheet_manual",
                    "compensation": "35,000/month",
                    "posted_time": "Manual Entry",
                    "recruiter_contact": "founder@krutrim.example",
                    "manual_status": "Followed Up",
                    "result_notes": "Sent LinkedIn DM",
                    "confirmed": False,
                    "status": "",
                    "draft_payload": "",
                }
            ],
        }
    )

    orch = JobAgentOrchestrator(
        settings=Settings(GEMINI_API_KEY=""),
        db=db,
        sheets=mock_sheets,
    )
    summary = await orch.sync_two_way()
    assert summary["updated_from_sheet"] == 1
    assert summary["added_from_sheet"] == 1

    refreshed = await db.get_job(existing.job_id)
    assert refreshed is not None
    assert refreshed.location == "Delhi NCR"
    assert refreshed.recruiter_email == "hr@sarvam.example"
    assert refreshed.result_notes == "Referred by friend"
    assert refreshed.draft.cover_note_or_email_body == "Edited pitch in Sheet!"

    added = await db.get_job("manualnew00001")
    assert added is not None
    assert added.company == "Krutrim AI"
    assert added.manual_status == "Followed Up"
    assert len(added.draft.cover_note_or_email_body) > 30
    mock_sheets.sync_job_row.assert_awaited_once()
    await db.dispose()
