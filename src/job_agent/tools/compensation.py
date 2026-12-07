"""Compensation normalization (INR/USD), location matching, and fresher role filtering."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from job_agent.config import load_yaml_config
from job_agent.models import CompensationSummary, JobType, RawJobPosting


def infer_job_type(title: str, description: str = "", explicit: JobType = JobType.UNKNOWN) -> JobType:
    if explicit != JobType.UNKNOWN:
        return explicit
    text = f"{title} {description[:500]}".lower()
    if any(tok in text for tok in ("intern", "internship", "stipend", "trainee", "apprentice")):
        return JobType.INTERNSHIP
    return JobType.FULL_TIME_FRESHER


def parse_compensation(
    raw_text: str,
    job_type: JobType,
    usd_to_inr: float = 85.0,
    internship_min_inr: float = 15000.0,
    internship_pref_inr: float = 25000.0,
    full_time_min_inr: float = 25000.0,
    allow_unspecified: bool = True,
) -> CompensationSummary:
    """Parse salary/stipend text (INR or USD, monthly/yearly/hourly) into monthly INR."""
    text = (raw_text or "").strip()
    lower = text.lower()
    if not text or any(
        k in lower for k in ("not specified", "not disclosed", "unlisted", "competitive", "negotiable")
    ):
        return CompensationSummary(
            raw_text=text or "Not Specified",
            currency="UNKNOWN",
            meets_threshold=allow_unspecified,
            note="Compensation not disclosed; allowed for review" if allow_unspecified else "Unspecified",
        )

    is_usd = "$" in text or "usd" in lower
    is_inr = "₹" in text or "rs" in lower or "inr" in lower or "lpa" in lower or "lac" in lower or "lakh" in lower
    currency = "USD" if is_usd and not is_inr else ("INR" if is_inr else "INR")

    # Detect period
    is_yearly = any(k in lower for k in ("lpa", "lakh", "lac", "/yr", "/year", "per annum", "p.a", "annum", "annual"))
    is_hourly = any(k in lower for k in ("/hr", "/hour", "per hour", "hourly"))

    # Extract numeric values (handling 'k' suffix and commas)
    matches = re.findall(r"(\d+(?:,\d+)*(?:\.\d+)?)\s*(k|lpa|lakhs?|lacs?)?", lower)
    values: list[float] = []
    for num_str, unit in matches:
        try:
            val = float(num_str.replace(",", ""))
        except ValueError:
            continue
        if unit == "k":
            val *= 1000.0
        elif unit in ("lpa", "lakh", "lakhs", "lac", "lacs"):
            val *= 100000.0
            is_yearly = True
        values.append(val)

    if not values:
        return CompensationSummary(
            raw_text=text,
            currency=currency,
            meets_threshold=allow_unspecified,
            note="Could not parse numeric compensation",
        )

    low, high = min(values), max(values)
    # Handle cases like "15-25k" where first number lacks 'k'
    if "k" in lower and high >= 1000 and low < 500:
        low *= 1000.0

    def to_monthly_inr(v: float) -> float:
        if currency == "USD":
            v_inr = v * usd_to_inr
        else:
            v_inr = v
        if is_hourly:
            return v_inr * 160.0
        if is_yearly or (currency == "INR" and v_inr >= 180000.0 and "month" not in lower):
            return v_inr / 12.0
        return v_inr

    monthly_min = round(to_monthly_inr(low), 2)
    monthly_max = round(to_monthly_inr(high), 2)

    threshold = internship_min_inr if job_type == JobType.INTERNSHIP else full_time_min_inr
    meets = monthly_max >= threshold

    note = ""
    if job_type == JobType.INTERNSHIP:
        if monthly_max >= internship_pref_inr:
            note = f"Meets preferred internship stipend (>= ₹{int(internship_pref_inr):,}/mo)"
        elif meets:
            note = f"Meets minimum internship stipend (>= ₹{int(internship_min_inr):,}/mo)"
        else:
            note = f"Below minimum internship stipend (< ₹{int(internship_min_inr):,}/mo)"
    else:
        note = (
            f"Meets fresher minimum (>= ₹{int(full_time_min_inr):,}/mo)"
            if meets
            else f"Below fresher minimum (< ₹{int(full_time_min_inr):,}/mo)"
        )

    if currency == "USD":
        note += f" [Converted at {usd_to_inr:.0f} INR/USD]"

    return CompensationSummary(
        raw_text=text,
        currency=currency,
        monthly_min_inr=monthly_min,
        monthly_max_inr=monthly_max,
        meets_threshold=meets,
        note=note,
    )


def matches_location(location: str, description: str = "", prefs: dict | None = None) -> bool:
    """Check if job location matches configured cities or remote preferences."""
    prefs = prefs or load_yaml_config("search_preferences.yaml")
    loc_cfg = prefs.get("locations", {})
    allowed_cities = [c.lower() for c in loc_cfg.get("allowed_cities", [])]
    remote_keywords = [r.lower() for r in loc_cfg.get("remote_keywords", [])]

    loc_lower = (location or "").lower()
    combined = f"{loc_lower} {(description or '')[:400].lower()}"

    if any(city in loc_lower for city in allowed_cities):
        return True

    allow_remote = loc_cfg.get("allow_remote_india", True) or loc_cfg.get("allow_remote_international", True)
    if allow_remote and any(rk in loc_lower for rk in remote_keywords):
        # Reject US/EU-only remote restrictions if explicitly stated
        restricted = (
            "us only",
            "usa only",
            "united states only",
            "us:",
            "(us",
            "pst or est",
            "est only",
            "pst only",
            "uk only",
            "eu only",
            "europe only",
            "canada only",
            "must be authorized to work in the us",
        )
        if any(r in combined for r in restricted):
            return False
        return True

    # Fallback: check description snippet if location was generic like "India"
    if "india" in loc_lower and any(rk in combined for rk in remote_keywords):
        return True
    if any(city in combined for city in allowed_cities):
        return True
    return False


def matches_role_and_experience(title: str, description: str = "", prefs: dict | None = None) -> bool:
    """Verify role and configurable experience alignment from user_data/search_preferences.yaml."""
    prefs = prefs or load_yaml_config("search_preferences.yaml")
    role_kws = [k.lower() for k in prefs.get("role_keywords", [])]
    exclude_kws = [k.lower() for k in prefs.get("exclude_senior_keywords", [])]

    title_lower = (title or "").lower()
    desc_lower = (description or "")[:1800].lower()
    combined = f"{title_lower} {desc_lower}"

    if any(ex in title_lower for ex in exclude_kws):
        return False

    # Reject level-2/3 suffixes like "Software Development Engineer 2" when max_experience_years <= 2
    max_exp = int(prefs.get("max_experience_years", 2))
    if max_exp <= 2 and re.search(r"\b(?:sde|engineer|developer)\s*(?:-| )?(?:2|3|ii|iii|iv)\b", title_lower):
        return False

    # Check experience ranges like "1 - 4 yrs", "1-3 years", "2-5 yrs"
    min_exp_yrs = int(prefs.get("min_experience_years", 0))
    max_low_exp = int(prefs.get("max_low_experience_years", 1))
    min_single_reject = int(prefs.get("min_single_exp_reject", max_exp))
    exp_ranges = re.findall(r"(\d+)\s*(?:to|-|–)\s*(\d+)\s*(?:years?|yrs?)", combined)
    for low_s, high_s in exp_ranges:
        low_v, high_v = int(low_s), int(high_s)
        if low_v > max_low_exp or high_v > max_exp or high_v < min_exp_yrs:
            return False

    # Reject single mentions above configured threshold (e.g., "2+ years", "3+ yrs" for freshers)
    single_exp = re.findall(r"(\d+)\s*\+\s*(?:years?|yrs?)", combined)
    if any(int(y) >= min_single_reject for y in single_exp):
        return False
    min_exp_mentions = re.findall(r"(?:min(?:imum)?|at\s+least)\s+(\d+)\s*(?:years?|yrs?)", combined)
    if any(int(y) >= min_single_reject for y in min_exp_mentions):
        return False

    if any(rk in title_lower for rk in role_kws):
        return True

    # Allow broader titles like "Software Engineer Intern" if AI/Python/LLM is prominent in description
    if any(tok in title_lower for tok in ("software", "python", "ai", "ml", "backend", "founder", "intern", "engineer")):
        ai_hits = sum(1 for kw in ("python", "llm", "ai", "machine learning", "fastapi", "rag", "agent") if kw in desc_lower)
        return ai_hits >= 2
    return False


def is_posted_within_hours(posted_time: str, max_hours: int = 24) -> bool:
    """Return True if posted_time is within max_hours (24h) or an unquantified recent/today label."""
    raw = (posted_time or "").strip().lower()
    if not raw or raw in ("recently", "recent", "today", "just now", "discovered today", "last 24h", "new"):
        return True

    if any(tok in raw for tok in ("week", "weeks", "month", "months", "year", "years", "30+ days")):
        return False

    # Match "X minutes/mins/hours/hrs ago"
    m_min = re.search(r"(\d+)\s*(?:m|min|mins|minute|minutes)\s+ago", raw)
    if m_min:
        return True
    m_hr = re.search(r"(\d+)\s*(?:h|hr|hrs|hour|hours)\s+ago", raw)
    if m_hr:
        return int(m_hr.group(1)) <= max_hours

    # Match "X day(s) ago" -> only allow 0 or 1 day ago if max_hours >= 24
    m_day = re.search(r"(\d+)\s*(?:d|day|days)\s+ago", raw)
    if m_day:
        return int(m_day.group(1)) * 24 <= max_hours

    # Match ISO date YYYY-MM-DD
    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
    if m_iso:
        try:
            dt = datetime.strptime(m_iso.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
            return age_hours <= (max_hours + 24)  # allow date-only strings from today/yesterday UTC
        except ValueError:
            pass

    return True


def filter_raw_job(
    raw: RawJobPosting,
    usd_to_inr: float = 85.0,
    prefs: dict | None = None,
) -> tuple[bool, JobType, CompensationSummary, str]:
    """Run URL, recency (<=24h), role, experience, location, and compensation filters."""
    prefs = prefs or load_yaml_config("search_preferences.yaml")
    job_type = infer_job_type(raw.title, raw.description, raw.job_type)
    comp_cfg = prefs.get("compensation", {})

    comp = parse_compensation(
        raw.compensation_raw,
        job_type=job_type,
        usd_to_inr=usd_to_inr,
        internship_min_inr=float(comp_cfg.get("internship_min_inr_monthly", 15000)),
        internship_pref_inr=float(comp_cfg.get("internship_preferred_inr_monthly", 25000)),
        full_time_min_inr=float(comp_cfg.get("full_time_min_inr_monthly", 25000)),
        allow_unspecified=bool(comp_cfg.get("allow_unspecified_compensation", True)),
    )

    if not (raw.url or "").startswith(("http://", "https://")) or "/go/v1/" in raw.url:
        return False, job_type, comp, f"Invalid or cloaked URL: {raw.url}"
    max_age_hours = int(prefs.get("max_job_age_hours", 24))
    if not is_posted_within_hours(raw.posted_time, max_hours=max_age_hours):
        return False, job_type, comp, f"Older than {max_age_hours}h: {raw.posted_time}"
    if not matches_role_and_experience(raw.title, raw.description, prefs):
        return False, job_type, comp, "Role or experience mismatch"
    if not matches_location(raw.location, raw.description, prefs):
        return False, job_type, comp, f"Location mismatch: {raw.location}"
    if not comp.meets_threshold:
        return False, job_type, comp, f"Compensation below threshold: {comp.note}"

    return True, job_type, comp, "Passed"
