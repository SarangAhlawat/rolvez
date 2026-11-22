"""Tests for compensation normalization (INR/USD), location matching, and fresher filtering."""

from job_agent.models import JobType, RawJobPosting
from job_agent.tools.compensation import (
    filter_raw_job,
    is_posted_within_hours,
    matches_location,
    matches_role_and_experience,
    parse_compensation,
)
from job_agent.tools.search_scrape import extract_company_from_url_or_title

SAMPLE_PREFS = {
    "target_roles": ["AI Engineer", "Applied AI Engineer", "Python Backend Engineer", "Founders Office Tech"],
    "role_keywords": ["ai engineer", "applied ai", "python backend", "founder's office", "founders office"],
    "exclude_senior_keywords": ["senior", "sr.", "staff", "principal", "lead ", "architect", "director", "sde 2", "sde-2"],
    "min_experience_years": 0,
    "max_low_experience_years": 1,
    "max_experience_years": 2,
    "min_single_exp_reject": 2,
    "max_job_age_hours": 24,
    "locations": {
        "allowed_cities": ["chandigarh", "mohali", "panchkula", "gurugram", "gurgaon", "noida", "greater noida", "delhi"],
        "allow_remote_india": True,
        "allow_remote_international": True,
        "remote_keywords": ["remote", "work from home", "wfh", "anywhere"],
    },
    "compensation": {
        "internship_min_inr_monthly": 15000,
        "internship_preferred_inr_monthly": 25000,
        "full_time_min_inr_monthly": 25000,
        "allow_unspecified_compensation": True,
    },
}


def test_internship_inr_thresholds():
    ok_pref = parse_compensation("₹25,000 - ₹30,000 /month", JobType.INTERNSHIP)
    assert ok_pref.meets_threshold is True
    assert ok_pref.monthly_min_inr == 25000.0

    ok_min = parse_compensation("15k-20k/month", JobType.INTERNSHIP)
    assert ok_min.meets_threshold is True
    assert ok_min.monthly_min_inr == 15000.0

    too_low = parse_compensation("₹8,000/month", JobType.INTERNSHIP)
    assert too_low.meets_threshold is False


def test_full_time_inr_and_usd_conversion():
    lpa_ok = parse_compensation("4.5 LPA - 6 LPA", JobType.FULL_TIME_FRESHER)
    assert lpa_ok.meets_threshold is True
    assert lpa_ok.monthly_min_inr == 37500.0

    usd_ok = parse_compensation("$500/month", JobType.FULL_TIME_FRESHER, usd_to_inr=85.0)
    assert usd_ok.currency == "USD"
    assert usd_ok.monthly_min_inr == 42500.0
    assert usd_ok.meets_threshold is True

    usd_low = parse_compensation("$200/month", JobType.FULL_TIME_FRESHER, usd_to_inr=85.0)
    assert usd_low.meets_threshold is False


def test_location_filters():
    assert matches_location("Chandigarh, India", prefs=SAMPLE_PREFS) is True
    assert matches_location("Mohali / Panchkula", prefs=SAMPLE_PREFS) is True
    assert matches_location("Gurugram, Haryana", prefs=SAMPLE_PREFS) is True
    assert matches_location("Greater Noida", prefs=SAMPLE_PREFS) is True
    assert matches_location("Remote (India)", prefs=SAMPLE_PREFS) is True
    assert matches_location("Remote - Global", "Work from anywhere", prefs=SAMPLE_PREFS) is True
    assert matches_location("Remote", "Must be authorized to work in the US (US only)", prefs=SAMPLE_PREFS) is False
    assert matches_location("Bengaluru, Karnataka", "On-site only in Bangalore", prefs=SAMPLE_PREFS) is False


def test_role_and_experience_filters():
    assert matches_role_and_experience("AI Engineer Intern", "LangGraph Python FastAPI", prefs=SAMPLE_PREFS) is True
    assert matches_role_and_experience("Founder's Office - AI & Tech", "Python automation", prefs=SAMPLE_PREFS) is True
    assert matches_role_and_experience("Senior AI Engineer", "5+ years experience", prefs=SAMPLE_PREFS) is False
    assert matches_role_and_experience("Software Development Engineer 2", "Python FastAPI", prefs=SAMPLE_PREFS) is False
    assert matches_role_and_experience("GenAI Full Stack Engineer 1 - 4 yrs", "FastAPI RAG", prefs=SAMPLE_PREFS) is False
    assert matches_role_and_experience("AI Engineer - LLM/RAG 1 - 3 yrs", "Python RAG", prefs=SAMPLE_PREFS) is False
    assert matches_role_and_experience("Python Backend Engineer", "0-1 years FastAPI", prefs=SAMPLE_PREFS) is True
    assert matches_role_and_experience("Applied AI Engineer", "0-2 years Python LLM", prefs=SAMPLE_PREFS) is True


def test_real_company_extraction():
    comp, title = extract_company_from_url_or_title(
        "https://www.hirist.tech/j/123",
        "Apexon - GenAI Full Stack Engineer - Agentic AI & RAG",
    )
    assert comp == "Apexon"
    assert "GenAI Full Stack Engineer" in title

    comp2, _ = extract_company_from_url_or_title(
        "https://jobs.ashbyhq.com/sarvam/abc",
        "Applied AI Engineer",
    )
    assert comp2 == "Sarvam"


def test_filter_raw_job_end_to_end():
    raw = RawJobPosting(
        company="Acme AI",
        title="Applied AI Engineer Intern",
        url="https://example.com/jobs/1",
        platform="linkedin",
        location="Mohali",
        compensation_raw="₹25,000/month",
        description="Build RAG and LangGraph agents with FastAPI.",
    )
    ok, jtype, comp, reason = filter_raw_job(raw, prefs=SAMPLE_PREFS)
    assert ok is True
    assert jtype == JobType.INTERNSHIP
    assert comp.meets_threshold is True
    assert reason == "Passed"

    bad_url = RawJobPosting(
        company="Acme AI",
        title="Applied AI Engineer Intern",
        url="/go/v1/AfSFG5X8cloaked",
        platform="web_discovery",
        location="Mohali",
    )
    ok_bad, _, _, _ = filter_raw_job(bad_url, prefs=SAMPLE_PREFS)
    assert ok_bad is False


def test_24_hour_recency_filter():
    assert is_posted_within_hours("Just now") is True
    assert is_posted_within_hours("5 hours ago") is True
    assert is_posted_within_hours("24 hours ago") is True
    assert is_posted_within_hours("1 day ago") is True
    assert is_posted_within_hours("2 days ago") is False
    assert is_posted_within_hours("Posted 3 weeks ago") is False
    assert is_posted_within_hours("1 month ago") is False
