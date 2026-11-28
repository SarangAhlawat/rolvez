"""End-to-end LangGraph workflow test with mocked scraper, Sheets, Telegram, and applier."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from job_agent.agent.graph import JobAgentOrchestrator
from job_agent.config import Settings
from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.models import ApplicationChannel, ApplicationOutcome, ApplicationStatus, RawJobPosting
from job_agent.tools.contact_research_tool import ContactResearchResult, ResearchedContact


async def test_langgraph_discovery_and_confirmation_flow(tmp_path: Path):
    settings = Settings(
        GEMINI_API_KEY="",
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'workflow.db'}",
        MIN_MATCH_SCORE=50,
    )
    db = JobDatabase(tmp_path / "workflow.db")
    llm = GeminiClient(settings)

    mock_scraper = MagicMock()
    mock_scraper.search_all = AsyncMock(
        return_value=[
            RawJobPosting(
                company="Resoniq Labs",
                title="AI/ML Engineer Intern",
                url="https://example.com/jobs/ai-intern",
                platform="linkedin",
                location="Chandigarh",
                compensation_raw="₹25,000/month",
                description="Python, FastAPI, LangGraph, RAG, PyTorch.",
                recruiter_email="hr@resoniqlabs.example",
            ),
            RawJobPosting(
                company="Irrelevant Corp",
                title="Senior Java Architect",
                url="https://example.com/jobs/java",
                platform="indeed",
                location="Mumbai",
                compensation_raw="40 LPA",
                description="10+ years Java Spring",
            ),
        ]
    )

    mock_sheets = MagicMock()
    mock_sheets.append_jobs = AsyncMock(side_effect=lambda jobs: {j.job_id: 2 for j in jobs})
    mock_sheets.sync_job_row = AsyncMock()
    mock_sheets.poll_sheet_decisions = AsyncMock(return_value={"confirmed": [], "skipped": [], "edited_drafts": {}})

    mock_telegram = MagicMock()
    mock_telegram.send_job_for_approval = AsyncMock(return_value=101)
    mock_telegram.send_text = AsyncMock()
    mock_telegram.send_photo_alert = AsyncMock()

    mock_applier = MagicMock()
    mock_applier.apply = AsyncMock(
        side_effect=lambda job: ApplicationOutcome(
            job_id=job.job_id,
            success=True,
            status=ApplicationStatus.APPLIED,
            channel_used=ApplicationChannel.EMAIL,
            message="Email sent",
        )
    )

    mock_research = MagicMock()
    mock_research.research_for_job = AsyncMock(
        return_value=ContactResearchResult(
            company_name="Resoniq Labs",
            company_focus_summary="Agentic RAG platform",
            outreach_angle="Mention RESONIQ & LangGraph experience",
            contacts=[ResearchedContact(name="A. Sharma", role="AI Lead", email="hr@resoniqlabs.example")],
            best_email="hr@resoniqlabs.example",
            best_contact_summary="A. Sharma (AI Lead) [hr@resoniqlabs.example]",
        )
    )

    orch = JobAgentOrchestrator(
        settings=settings,
        db=db,
        llm=llm,
        scraper=mock_scraper,
        sheets=mock_sheets,
        telegram=mock_telegram,
        applier=mock_applier,
        contact_research=mock_research,
    )

    res = await orch.run_discovery_cycle()
    assert len(res["raw_jobs"]) == 2
    assert len(res["enriched_jobs"]) == 1
    queued = res["enriched_jobs"][0]
    assert queued.company == "Resoniq Labs"
    assert queued.confirmed is False
    assert len(queued.draft.cover_note_or_email_body) > 30
    mock_sheets.append_jobs.assert_awaited_once()
    mock_telegram.send_job_for_approval.assert_awaited_once()

    # Before confirmation, poll_and_apply_confirmed must NOT apply
    outcomes_before = await orch.poll_and_apply_confirmed()
    assert outcomes_before == []
    mock_applier.apply.assert_not_called()

    # Simulate user checking Confirmed in Google Sheet
    mock_sheets.poll_sheet_decisions = AsyncMock(
        return_value={"confirmed": [queued.job_id], "skipped": [], "edited_drafts": {}}
    )
    outcomes_after = await orch.poll_and_apply_confirmed()
    assert len(outcomes_after) == 1
    assert outcomes_after[0].success is True
    mock_applier.apply.assert_awaited_once()
