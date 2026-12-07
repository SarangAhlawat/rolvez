"""Confirmation-gated job application tool (Google Cloud Gmail API + manual apply fallback)."""

from __future__ import annotations

import logging
from pathlib import Path

from job_agent.config import PROJECT_ROOT, Settings, get_settings, resolve_user_data_path
from job_agent.db import JobDatabase
from job_agent.models import ApplicationChannel, ApplicationOutcome, ApplicationStatus, JobRecord
from job_agent.tools.gmail_tool import GmailCloudTool
from job_agent.tools.resume_tool import load_candidate_context

logger = logging.getLogger(__name__)


class JobApplicationTool:
    """Applies to a job ONLY after explicit user confirmation via Google Sheet or Telegram."""

    def __init__(
        self,
        db: JobDatabase,
        settings: Settings | None = None,
        gmail: GmailCloudTool | None = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.gmail = gmail or GmailCloudTool(self.settings)

    async def apply(self, job: JobRecord) -> ApplicationOutcome:
        if self.settings.require_explicit_confirmation and not job.confirmed:
            return ApplicationOutcome(
                job_id=job.job_id,
                success=False,
                status=ApplicationStatus.PENDING_REVIEW,
                channel_used=job.draft.channel,
                message="Blocked: job is not confirmed in Google Sheet or Telegram.",
            )

        if not self.settings.auto_apply_enabled:
            msg = "Coming soon — automated apply is currently on hold. You can apply manually using the Job URL and prepared draft."
            await self.db.update_status(
                job.job_id,
                ApplicationStatus.NEEDS_MANUAL_ACTION,
                msg,
                ApplicationChannel.MANUAL_LINK,
            )
            return ApplicationOutcome(
                job_id=job.job_id,
                success=False,
                status=ApplicationStatus.NEEDS_MANUAL_ACTION,
                channel_used=ApplicationChannel.MANUAL_LINK,
                message=msg,
                needs_human_action=True,
            )

        await self.db.update_status(job.job_id, ApplicationStatus.APPLYING, "Starting application...")

        # 1. Google Cloud Gmail API connector if recruiter email exists and Gmail OAuth is authorized
        if job.draft.channel == ApplicationChannel.EMAIL or job.recruiter_email:
            if self.gmail.is_authorized:
                outcome = await self._apply_via_gmail(job)
                await self.db.update_status(job.job_id, outcome.status, outcome.message, ApplicationChannel.EMAIL)
                return outcome
            logger.info("Gmail OAuth token not authorized yet for %s; returning manual action.", job.job_id)

        # 2. Manual Portal Apply fallback (automated portal form filling is excluded from open-source build)
        outcome = ApplicationOutcome(
            job_id=job.job_id,
            success=False,
            status=ApplicationStatus.NEEDS_MANUAL_ACTION,
            channel_used=ApplicationChannel.MANUAL_LINK,
            message=f"Apply manually via portal link ({job.url}) using your prepared draft.",
            needs_human_action=True,
        )
        await self.db.update_status(job.job_id, outcome.status, outcome.message, outcome.channel_used)
        return outcome

    async def _apply_via_gmail(self, job: JobRecord) -> ApplicationOutcome:
        to_email = job.recruiter_email
        if not to_email:
            return ApplicationOutcome(
                job_id=job.job_id,
                success=False,
                status=ApplicationStatus.FAILED,
                channel_used=ApplicationChannel.EMAIL,
                message="No recruiter email address available.",
            )

        resume_path = Path(job.draft.resume_file)
        if not resume_path.is_absolute():
            candidate = self.settings.user_data_path / resume_path
            if candidate.exists():
                resume_path = candidate
            else:
                resolved = resolve_user_data_path(str(resume_path))
                resume_path = resolved if resolved.exists() else (PROJECT_ROOT / resume_path)

        ctx = load_candidate_context()
        cand_name = ctx["profile"].get("name", "Candidate")
        try:
            msg_id = await self.gmail.send_email(
                to_email=to_email,
                subject=job.draft.email_subject or f"Application for {job.title} — {cand_name}",
                body=job.draft.cover_note_or_email_body,
                attachment_path=resume_path if resume_path.exists() else None,
            )
            return ApplicationOutcome(
                job_id=job.job_id,
                success=True,
                status=ApplicationStatus.APPLIED,
                channel_used=ApplicationChannel.EMAIL,
                message=f"Sent via Google Cloud Gmail API (id={msg_id}) to {to_email} with {resume_path.name}.",
            )
        except Exception as exc:
            logger.exception("Gmail API apply failed for %s: %s", job.job_id, exc)
            return ApplicationOutcome(
                job_id=job.job_id,
                success=False,
                status=ApplicationStatus.FAILED,
                channel_used=ApplicationChannel.EMAIL,
                message=f"Gmail API send failed: {exc}",
            )
