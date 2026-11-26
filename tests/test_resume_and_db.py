"""Tests for PDF resume loading, SQLite persistence, and confirmation gating."""

from pathlib import Path

from job_agent.config import Settings
from job_agent.db import JobDatabase
from job_agent.models import ApplicationChannel, ApplicationStatus, DraftApplication, JobRecord, JobType
from job_agent.tools.application_tool import JobApplicationTool
from job_agent.tools.resume_tool import load_candidate_context


def test_resume_loading_extracts_candidate_profile():
    ctx = load_candidate_context()
    assert ctx["profile"].get("name")
    assert ctx["profile"]["availability"]["notice_period"]
    assert isinstance(ctx["profile"].get("core_skills"), list)


async def test_db_dedup_and_confirmation_gate(tmp_path: Path):
    db = JobDatabase(tmp_path / "test.db")
    await db.init()

    job = JobRecord(
        job_id="abc12345678901",
        company="Sarvam AI",
        title="Applied AI Engineer",
        url="https://jobs.ashbyhq.com/sarvam/1",
        platform="company_ashby",
        location="Remote",
        job_type=JobType.FULL_TIME_FRESHER,
        draft=DraftApplication(
            channel=ApplicationChannel.BROWSER_FORM,
            cover_note_or_email_body="Test pitch",
        ),
    )
    await db.upsert_job(job)
    assert await db.job_exists(job.job_id) is True

    # Application MUST be blocked when not confirmed
    applier = JobApplicationTool(db=db)
    blocked = await applier.apply(job)
    assert blocked.success is False
    assert blocked.status == ApplicationStatus.PENDING_REVIEW

    # Confirming marks confirmed & moves status to Confirmed
    confirmed_job = await db.mark_confirmed(job.job_id, via="telegram")
    assert confirmed_job is not None
    assert confirmed_job.confirmed is True
    assert confirmed_job.status == ApplicationStatus.CONFIRMED
