"""Tests for Workday, SmartRecruiters, and Instahyre ATS/job-board connectors."""

from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.tools.compensation import is_posted_within_hours
from job_agent.tools.search_scrape import MultiSourceJobScraper


def _make_scraper(tmp_path: Path) -> MultiSourceJobScraper:
    db = JobDatabase(tmp_path / "ats_test.db")
    llm = GeminiClient()
    return MultiSourceJobScraper(db=db, llm=llm)


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={})


WORKDAY_SEARCH_PAYLOAD = {
    "total": 2,
    "jobPostings": [
        {
            "title": "Machine Learning Engineer Intern",
            "externalPath": "/job/Bengaluru/Machine-Learning-Engineer-Intern_JR1001",
            "postedOn": "Posted Today",
            "location": "Bengaluru",
            "secondaryLocations": [{"location": "Remote"}],
            "bulletFields": ["JR1001"],
        },
        {
            "title": "Senior Staff Principal Architect",
            "externalPath": "/job/Bengaluru/Senior-Staff_JR1002",
            "postedOn": "Posted 2 Days Ago",
            "location": "Bengaluru",
        },
    ],
}

WORKDAY_DETAIL_PAYLOAD = {
    "jobPostingInfo": {
        "jobDescription": "<p>Build LLM and Python AI systems. Contact hiring@example.test</p>",
        "postedOn": "Posted Today",
    }
}


def _workday_handler(request: httpx.Request) -> httpx.Response:
    if request.method == "POST" and "/wday/cxs/acme/AcmeCareers/jobs" in str(request.url):
        return httpx.Response(200, json=WORKDAY_SEARCH_PAYLOAD)
    if request.method == "GET" and "Machine-Learning-Engineer-Intern" in str(request.url):
        return httpx.Response(200, json=WORKDAY_DETAIL_PAYLOAD)
    if request.method == "GET" and "/wday/cxs/acme/AcmeCareers/job/" in str(request.url):
        return httpx.Response(404, json={"error": "missing"})
    return httpx.Response(404, json={"error": "not found"})


async def test_workday_connector_parses_and_enriches(tmp_path: Path):
    scraper = _make_scraper(tmp_path)
    async with _mock_client(_workday_handler) as client:
        jobs = await scraper._scrape_workday(client, "Acme Corp", "https://acme.wd3.myworkdayjobs.com/AcmeCareers")
    assert len(jobs) == 2
    intern = jobs[0]
    assert intern.company == "Acme Corp"
    assert intern.title == "Machine Learning Engineer Intern"
    assert intern.platform == "company_workday"
    assert intern.url == "https://acme.wd3.myworkdayjobs.com/job/Bengaluru/Machine-Learning-Engineer-Intern_JR1001"
    assert intern.location == "Bengaluru; Remote"
    assert intern.recruiter_email == "hiring@example.test"
    assert "LLM" in intern.description
    assert is_posted_within_hours(intern.posted_time, max_hours=24) is True
    assert is_posted_within_hours(jobs[1].posted_time, max_hours=24) is False


def _workday_recruiting_handler(request: httpx.Request) -> httpx.Response:
    if request.method == "POST" and "/wday/cxs/acme/Careers/jobs" in str(request.url):
        return httpx.Response(200, json={"jobPostings": []})
    return httpx.Response(404)


async def test_workday_tenant_site_resolution_for_myworkdaysite(tmp_path: Path):
    scraper = _make_scraper(tmp_path)
    async with _mock_client(_workday_recruiting_handler) as client:
        jobs = await scraper._scrape_workday(client, "Acme", "https://acme.wd1.myworkdaysite.com/recruiting/acme/Careers")
    assert jobs == []


SMARTRECRUITERS_LIST_PAYLOAD = {
    "content": [
        {
            "id": "123456",
            "name": "Python Backend Engineer",
            "releasedDate": "2026-12-20T06:30:00.000Z",
            "location": {"city": "Bengaluru", "region": "KA", "country": "in", "remote": True},
        }
    ],
    "totalFound": 1,
}

SMARTRECRUITERS_DETAIL_PAYLOAD = {
    "applyUrl": "https://apply.smartrecruiters.com/x",
    "jobAd": {
        "sections": {
            "jobDescription": "<p>FastAPI, Python, LLM work.</p>",
            "qualifications": "<p>Fresher friendly. Write to recruiter@example.test</p>",
        }
    },
}


def _smartrecruiters_handler(request: httpx.Request) -> httpx.Response:
    path = str(request.url)
    if "/v1/companies/exampleco/postings?limit=50" in path:
        return httpx.Response(200, json=SMARTRECRUITERS_LIST_PAYLOAD)
    if "/v1/companies/exampleco/postings/123456" in path:
        return httpx.Response(200, json=SMARTRECRUITERS_DETAIL_PAYLOAD)
    return httpx.Response(404, json={"error": "not found"})


async def test_smartrecruiters_connector_parses_and_enriches(tmp_path: Path):
    scraper = _make_scraper(tmp_path)
    async with _mock_client(_smartrecruiters_handler) as client:
        jobs = await scraper._scrape_smartrecruiters(client, "ExampleCo", "https://jobs.smartrecruiters.com/exampleco")
    assert len(jobs) == 1
    job = jobs[0]
    assert job.company == "ExampleCo"
    assert job.title == "Python Backend Engineer"
    assert job.platform == "company_smartrecruiters"
    assert job.url == "https://jobs.smartrecruiters.com/exampleco/123456"
    assert job.location.startswith("Remote")
    assert "Bengaluru" in job.location
    assert job.recruiter_email == "recruiter@example.test"
    assert job.raw_metadata.get("apply_url") == "https://apply.smartrecruiters.com/x"
    assert is_posted_within_hours(job.posted_time, max_hours=24) is True


INSTAHYRE_HTML = """
<html><body>
  <div class="job-card">
    <div>
      <a href="/job/12345-ml-intern">Machine Learning Intern at Zenith AI</a>
      <div class="company-name">Zenith AI</div>
      <span>Bengaluru | 2 hours ago | 0-1 yrs</span>
    </div>
  </div>
  <div class="job-card">
    <div>
      <a href="/job/12346-senior">Python Backend at Orbitly - 5 days ago</a>
      <div class="company">Orbitly</div>
      <span>Gurugram | 5 days ago</span>
    </div>
  </div>
  <a href="/about-us">About</a>
</body></html>
"""


async def test_instahyre_connector_parses_cards(tmp_path: Path, monkeypatch):
    scraper = _make_scraper(tmp_path)

    async def fake_fetch(url: str, platform: str) -> str:
        return INSTAHYRE_HTML

    monkeypatch.setattr(scraper, "_fetch_portal_html", fake_fetch)
    jobs = await scraper.scrape_instahyre([])
    assert len(jobs) == 2
    first = jobs[0]
    assert first.platform == "instahyre"
    assert first.url.startswith("https://www.instahyre.com/job/")
    assert is_posted_within_hours(first.posted_time, max_hours=24) is True
    second = jobs[1]
    assert is_posted_within_hours(second.posted_time, max_hours=24) is False
    # Company must never be the platform name
    for job in jobs:
        assert "instahyre" not in job.company.lower()


async def test_instahyre_failure_is_recorded_and_swallowed(tmp_path: Path, monkeypatch):
    scraper = _make_scraper(tmp_path)
    scraper.db.record_scrape_failure = AsyncMock()

    async def failing_fetch(url: str, platform: str):
        raise RuntimeError("boom")

    monkeypatch.setattr(scraper, "_fetch_portal_html", failing_fetch)
    jobs = await scraper.scrape_instahyre([])
    assert jobs == []
    assert scraper.db.record_scrape_failure.await_count >= 1


async def test_search_all_includes_instahyre_when_enabled(tmp_path: Path, monkeypatch):
    scraper = _make_scraper(tmp_path)
    monkeypatch.setattr(
        "job_agent.tools.search_scrape.load_yaml_config",
        lambda name: {"platforms": {"enabled": ["instahyre"]}, "search_queries": []} if name == "search_preferences.yaml" else {},
    )
    called = {"instahyre": False}

    async def fake_instahyre(queries):
        called["instahyre"] = True
        return []

    monkeypatch.setattr(scraper, "scrape_instahyre", fake_instahyre)
    await scraper.search_all()
    assert called["instahyre"] is True
