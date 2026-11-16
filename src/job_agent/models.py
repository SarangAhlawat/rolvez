"""Domain models for job postings, drafts, gap analyses, and application execution."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def compute_job_id(company: str, title: str, url: str) -> str:
    """Deterministic short identifier for deduplication across cycles & platforms."""
    normalized_url = (url or "").split("?")[0].strip().lower().rstrip("/")
    key = f"{company.strip().lower()}|{title.strip().lower()}|{normalized_url}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:14]


class JobType(str, Enum):
    INTERNSHIP = "internship"
    FULL_TIME_FRESHER = "full_time_fresher"
    UNKNOWN = "unknown"


class ApplicationChannel(str, Enum):
    BROWSER_FORM = "browser_form"
    EMAIL = "email"
    MANUAL_LINK = "manual_link"


class ApplicationStatus(str, Enum):
    PENDING_REVIEW = "Pending Review"
    CONFIRMED = "Confirmed"
    APPLYING = "Applying"
    APPLIED = "Applied"
    SKIPPED = "Skipped"
    NEEDS_MANUAL_ACTION = "Needs Manual Action"
    FAILED = "Failed"


class RawJobPosting(BaseModel):
    """Unfiltered job discovered by a scraper or search tool."""

    company: str
    title: str
    url: str
    platform: str
    location: str = "Unspecified"
    job_type: JobType = JobType.UNKNOWN
    compensation_raw: str = "Not Specified"
    posted_time: str = "Recently"
    description: str = ""
    recruiter_name: str = ""
    recruiter_email: str = ""
    recruiter_linkedin: str = ""
    easy_apply: bool = False
    raw_metadata: dict[str, Any] = Field(default_factory=dict)


class CompensationSummary(BaseModel):
    """Normalized monthly INR compensation metrics."""

    raw_text: str = "Not Specified"
    currency: str = "UNKNOWN"
    monthly_min_inr: float | None = None
    monthly_max_inr: float | None = None
    meets_threshold: bool = True
    note: str = ""


class SkillGapAnalysis(BaseModel):
    """JD vs Resume skill/tool gap analysis."""

    match_score: int = Field(default=60, ge=0, le=100)
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    missing_tools: list[str] = Field(default_factory=list)
    recommended_projects_to_highlight: list[str] = Field(default_factory=list)
    summary: str = ""


class DraftApplication(BaseModel):
    """Exact payload the agent will submit once confirmed by the user."""

    channel: ApplicationChannel = ApplicationChannel.BROWSER_FORM
    email_subject: str = ""
    cover_note_or_email_body: str = ""
    screening_answers: dict[str, str] = Field(default_factory=dict)
    contact_research_summary: str = ""
    resume_file: str = "resume.pdf"

    def preview_text(self) -> str:
        """Human-readable exact preview shown in Google Sheet & Telegram before confirmation."""
        lines = [f"Channel: {self.channel.value}"]
        if self.contact_research_summary:
            lines.append(f"Researched Contacts & Angle: {self.contact_research_summary}")
        if self.email_subject:
            lines.append(f"Subject: {self.email_subject}")
        if self.cover_note_or_email_body:
            lines.append(f"Message / Cover Note:\n{self.cover_note_or_email_body}")
        if self.screening_answers:
            qa = "\n".join(f"- {k}: {v}" for k, v in self.screening_answers.items())
            lines.append(f"Form Answers:\n{qa}")
        lines.append(f"Attachment: {self.resume_file}")
        return "\n\n".join(lines)


class JobRecord(BaseModel):
    """Enriched, deduplicated job stored in SQLite, Google Sheet, and Telegram."""

    job_id: str
    company: str
    title: str
    url: str
    platform: str
    location: str
    job_type: JobType = JobType.UNKNOWN
    compensation: CompensationSummary = Field(default_factory=CompensationSummary)
    posted_time: str = "Recently"
    discovered_at: datetime = Field(default_factory=utc_now)
    description: str = ""
    recruiter_contact: str = ""
    recruiter_email: str = ""
    skill_gap: SkillGapAnalysis = Field(default_factory=SkillGapAnalysis)
    draft: DraftApplication = Field(default_factory=DraftApplication)
    status: ApplicationStatus = ApplicationStatus.PENDING_REVIEW
    manual_status: str = ""
    confirmed: bool = False
    confirmed_via: str = ""
    telegram_message_id: int | None = None
    sheet_row_index: int | None = None
    result_notes: str = ""


class CapabilityGapSpec(BaseModel):
    """New tool / connector requirement identified by the Agent Capability Gap Analyzer."""

    gap_id: str
    source_platform: str
    failure_reason: str
    proposed_tool_name: str
    proposed_capability: str
    implementation_outline: str
    priority: str = "medium"
    occurrences: int = 1
    created_at: datetime = Field(default_factory=utc_now)


class ApplicationOutcome(BaseModel):
    """Result of executing a confirmed job application."""

    job_id: str
    success: bool
    status: ApplicationStatus
    channel_used: ApplicationChannel
    message: str
    needs_human_action: bool = False
    screenshot_path: str = ""
