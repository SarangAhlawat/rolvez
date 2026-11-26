"""Tests for Google Cloud Gmail API connector and SQLAlchemy ORM repository."""

import base64
from pathlib import Path
from unittest.mock import MagicMock, patch

from job_agent.config import Settings
from job_agent.db import JobDatabase
from job_agent.models import (
    ApplicationChannel,
    ApplicationStatus,
    CapabilityGapSpec,
    DraftApplication,
    JobRecord,
    JobType,
)
from job_agent.tools.application_tool import JobApplicationTool
from job_agent.tools.gmail_tool import GmailCloudTool


def test_gmail_raw_message_builder(tmp_path: Path):
    settings = Settings(GMAIL_SENDER_EMAIL="candidate@example.com", EMAIL_FROM_NAME="Candidate Name")
    gmail = GmailCloudTool(settings)
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")

    raw_payload = gmail._build_raw_message(
        to_email="hr@startup.ai",
        subject="Application: AI Engineer",
        body="Hello team, attached is my resume.",
        attachment_path=pdf,
    )
    decoded = base64.urlsafe_b64decode(raw_payload["raw"]).decode("utf-8", errors="ignore")
    assert "hr@startup.ai" in decoded
    assert "Application: AI Engineer" in decoded
    assert "resume.pdf" in decoded


async def test_gmail_cloud_apply_and_sqlalchemy_upsert(tmp_path: Path):
    db = JobDatabase(tmp_path / "orm_test.db")
    await db.init()

    token_file = tmp_path / "gmail_token.json"
    token_file.write_text('{"token": "fake"}', encoding="utf-8")
    settings = Settings(
        GMAIL_TOKEN_FILE=str(token_file),
        GMAIL_SENDER_EMAIL="candidate@example.com",
        AUTO_APPLY_ENABLED=True,
    )
    gmail = GmailCloudTool(settings)
    assert gmail.is_authorized is True

    job = JobRecord(
        job_id="gmailjob000001",
        company="Nurix AI",
        title="Applied AI Engineer",
        url="https://nurix.ai/careers",
        platform="company_website",
        location="Gurugram",
        job_type=JobType.FULL_TIME_FRESHER,
        recruiter_email="talent@nurix.example",
        draft=DraftApplication(
            channel=ApplicationChannel.EMAIL,
            email_subject="Application: Applied AI Engineer — Candidate Name",
            cover_note_or_email_body="Pitch body",
            resume_file="./user_data/resume.pdf",
        ),
        confirmed=True,
        status=ApplicationStatus.CONFIRMED,
    )
    await db.upsert_job(job)

    mock_service = MagicMock()
    mock_service.users.return_value.messages.return_value.send.return_value.execute.return_value = {"id": "msg_999"}

    with (
        patch.object(gmail, "_load_credentials_sync", return_value=MagicMock()),
        patch("job_agent.tools.gmail_tool.build", return_value=mock_service),
    ):
        applier = JobApplicationTool(db=db, settings=settings, gmail=gmail)
        outcome = await applier.apply(job)

    assert outcome.success is True
    assert outcome.status == ApplicationStatus.APPLIED
    assert outcome.channel_used == ApplicationChannel.EMAIL
    assert "msg_999" in outcome.message

    # Verify default AUTO_APPLY_ENABLED=False keeps auto-apply on hold with manual-apply message
    hold_applier = JobApplicationTool(db=db, settings=Settings(AUTO_APPLY_ENABLED=False), gmail=gmail)
    hold_outcome = await hold_applier.apply(job)
    assert hold_outcome.success is False
    assert hold_outcome.status == ApplicationStatus.NEEDS_MANUAL_ACTION
    assert "coming soon" in hold_outcome.message.lower()

    # Verify CapabilityGapORM upsert increments occurrences cleanly
    spec = CapabilityGapSpec(
        gap_id="gap123",
        source_platform="naukri",
        failure_reason="OTP required",
        proposed_tool_name="naukri_session_handler",
        proposed_capability="Pause for OTP",
        implementation_outline="Alert user on Telegram",
    )
    await db.upsert_capability_gap(spec)
    await db.upsert_capability_gap(spec)
    gaps = await db.list_capability_gaps()
    assert len(gaps) == 1
    assert gaps[0].occurrences == 2

    await db.dispose()
