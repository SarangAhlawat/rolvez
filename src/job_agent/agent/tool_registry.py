"""LangChain/LangGraph @tool bindings exposing every required agent capability."""

from __future__ import annotations

import json
from dataclasses import dataclass

from langchain_core.tools import tool

from job_agent.config import Settings
from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.models import ApplicationStatus, JobRecord, RawJobPosting
from job_agent.tools.application_tool import JobApplicationTool
from job_agent.tools.contact_research_tool import ContactResearchTool
from job_agent.tools.requirement_analyzer import ToolRequirementAnalyzer
from job_agent.tools.search_scrape import MultiSourceJobScraper
from job_agent.tools.sheets_tool import GoogleSheetsTool
from job_agent.tools.telegram_tool import TelegramTool


@dataclass
class AgentToolbox:
    """Container holding instantiated tool services for dependency injection & testing."""

    settings: Settings
    db: JobDatabase
    llm: GeminiClient
    scraper: MultiSourceJobScraper
    sheets: GoogleSheetsTool
    telegram: TelegramTool
    applier: JobApplicationTool
    analyzer: ToolRequirementAnalyzer
    contact_research: ContactResearchTool | None = None


def build_langchain_tools(tb: AgentToolbox) -> list:
    """Return structured LangChain tools wired to the underlying async services."""

    @tool
    async def search_jobs_tool(platforms: list[str] | None = None) -> str:
        """Search and scrape fresher/internship AI & Python jobs across LinkedIn, Indeed, Naukri, Hirist, Wellfound, Instahyre, company watchlists (Greenhouse, Lever, Ashby, Workday, SmartRecruiters), and web discovery."""
        raw_jobs = await tb.scraper.search_all(platforms=platforms)
        return json.dumps(
            [{"company": j.company, "title": j.title, "location": j.location, "platform": j.platform, "url": j.url} for j in raw_jobs[:30]],
            indent=2,
        )

    @tool
    async def list_jobs_in_sheet_tool(limit: int = 20) -> str:
        """Sync recent pending/tracked jobs to Google Sheet with Draft Application Payload and Confirmed columns."""
        jobs = await tb.db.list_jobs(limit=limit)
        row_map = await tb.sheets.append_jobs(jobs)
        return json.dumps({"synced_count": len(row_map), "row_map": row_map})

    @tool
    async def poll_sheet_confirmations_tool() -> str:
        """Check Google Sheet for jobs marked Confirmed, Skipped, or Manual Status by the user."""
        decisions = await tb.sheets.poll_sheet_decisions()
        return json.dumps(decisions, indent=2)

    @tool
    async def sync_db_to_sheet_tool(overwrite_all: bool = False) -> str:
        """Sync all jobs stored in PostgreSQL into the Google Sheet."""
        jobs = await tb.db.list_jobs(limit=500)
        res = await tb.sheets.sync_all_from_db(jobs, overwrite_all=overwrite_all)
        return json.dumps(res)

    @tool
    async def edit_google_sheet_tool(instruction: str) -> str:
        """Edit Google Sheet columns, layout, cell values, or row highlights from natural-language instructions and persist layout for future syncs."""
        jobs = await tb.db.list_jobs(limit=500)
        res = await tb.sheets.edit_sheet_by_instruction(instruction, jobs, tb.llm)
        return json.dumps(res, indent=2)

    @tool
    async def send_telegram_notification_tool(job_id: str) -> str:
        """Send a Telegram job card with exact draft payload preview and View/Confirm/Skip inline buttons."""
        job = await tb.db.get_job(job_id)
        if not job:
            return f"Job {job_id} not found."
        msg_id = await tb.telegram.send_job_for_approval(job)
        return f"Sent Telegram card for {job_id} (message_id={msg_id})."

    @tool
    async def apply_to_confirmed_job_tool(job_id: str) -> str:
        """Apply to a job via Email/Gmail connector (or manual link fallback) ONLY after explicit user confirmation."""
        job = await tb.db.get_job(job_id)
        if not job:
            return f"Job {job_id} not found."
        outcome = await tb.applier.apply(job)
        updated = await tb.db.get_job(job_id)
        if updated:
            await tb.sheets.sync_job_row(updated)
        return outcome.model_dump_json()

    @tool
    async def analyze_new_tool_requirements_tool() -> str:
        """Analyze recent scraping/application failures to propose new agent tools/connectors needed."""
        specs = await tb.analyzer.analyze_agent_capability_gaps()
        return json.dumps([s.model_dump(mode="json") for s in specs], indent=2)

    @tool
    async def analyze_skill_gap_tool(job_id: str) -> str:
        """Analyze JD vs Candidate Resume skill & tool gaps for a specific tracked job_id."""
        job: JobRecord | None = await tb.db.get_job(job_id)
        if not job:
            return f"Job {job_id} not found."
        raw = RawJobPosting(
            company=job.company,
            title=job.title,
            url=job.url,
            platform=job.platform,
            location=job.location,
            description=job.description,
        )
        analysis = await tb.analyzer.analyze_skill_gap(raw)
        return analysis.model_dump_json()

    @tool
    async def research_company_contacts_tool(company: str, role: str, url: str = "") -> str:
        """Search and research recruiters, engineering leads, and executives for a company & job posting."""
        researcher = tb.contact_research or ContactResearchTool(tb.llm)
        res = await researcher.research_for_job(
            RawJobPosting(company=company, title=role, url=url or "https://example.com", platform="research")
        )
        return res.model_dump_json()

    return [
        search_jobs_tool,
        research_company_contacts_tool,
        list_jobs_in_sheet_tool,
        sync_db_to_sheet_tool,
        edit_google_sheet_tool,
        poll_sheet_confirmations_tool,
        send_telegram_notification_tool,
        apply_to_confirmed_job_tool,
        analyze_new_tool_requirements_tool,
        analyze_skill_gap_tool,
    ]
