"""Tests for dual requirement analyzer (skill/tool gaps and agent capability gaps)."""

from pathlib import Path

from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.models import RawJobPosting
from job_agent.config import Settings
from job_agent.tools.requirement_analyzer import ToolRequirementAnalyzer


async def test_skill_gap_and_capability_gap_analysis(tmp_path: Path):
    db = JobDatabase(tmp_path / "gaps.db")
    await db.init()
    llm = GeminiClient(Settings(GEMINI_API_KEY=""))
    analyzer = ToolRequirementAnalyzer(db=db, llm=llm)

    raw = RawJobPosting(
        company="TestAI",
        title="Python AI Automation Engineer",
        url="https://example.com/1",
        platform="wellfound",
        location="Gurugram",
        description="Looking for Python, FastAPI, LangGraph, RAG, Kubernetes, and Kafka experience.",
    )
    gap = await analyzer.analyze_skill_gap(raw)
    assert gap.match_score >= 60
    assert "python" in gap.matched_skills
    assert "kubernetes" in gap.missing_skills or "kafka" in gap.missing_skills

    # Record scraping failure and verify capability gap spec generation
    await db.record_scrape_failure("wellfound", "https://wellfound.com/jobs", "Login wall encountered")
    await db.record_scrape_failure("wellfound", "https://wellfound.com/jobs", "Login wall encountered")
    specs = await analyzer.analyze_agent_capability_gaps()
    assert len(specs) >= 1
    assert specs[0].source_platform == "wellfound"
    assert "wellfound" in specs[0].proposed_tool_name
