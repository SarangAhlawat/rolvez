"""Multi-source job search & scraping tool across portals, company watchlists, and web discovery."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from ddgs import DDGS
from pydantic import BaseModel, Field

from job_agent.config import Settings, get_settings, load_yaml_config
from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.models import JobType, RawJobPosting
from job_agent.resilience import run_with_retry_and_timeout

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
LINKEDIN_PERSON_REGEX = re.compile(r"https?://(?:www\.)?linkedin\.com/in/[A-Za-z0-9_-]+/?")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class ExtractedJobItem(BaseModel):
    company: str
    title: str
    url: str
    location: str = "Unspecified"
    job_type: str = "unknown"
    compensation_raw: str = "Not Specified"
    posted_time: str = "Recently"
    description: str = ""
    recruiter_email: str = ""


class ExtractedJobList(BaseModel):
    jobs: list[ExtractedJobItem] = Field(default_factory=list)


PLATFORM_DOMAIN_NAMES = {
    "linkedin.com", "in.linkedin.com", "indeed.com", "in.indeed.com",
    "naukri.com", "hirist.tech", "wellfound.com", "boards.greenhouse.io",
    "jobs.lever.co", "jobs.ashbyhq.com", "internshala.com", "glassdoor.co.in",
}


def extract_company_from_url_or_title(url: str, title: str, fallback_company: str = "") -> tuple[str, str]:
    """
    Resolve the actual hiring company name (never returning the job platform name)
    and clean up concatenated role titles where applicable.
    """
    clean_title = " ".join((title or "").split())
    comp = (fallback_company or "").strip()

    # Check ATS board URLs: boards.greenhouse.io/<company>, jobs.lever.co/<company>, jobs.ashbyhq.com/<company>
    parsed = urlparse(url or "")
    netloc = parsed.netloc.lower().replace("www.", "")
    path_parts = [p for p in parsed.path.split("/") if p]
    if netloc in ("boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com", "jobs.smartrecruiters.com") and path_parts:
        slug = path_parts[0].replace("-", " ").replace("_", " ").strip()
        if slug and slug.lower() not in ("jobs", "job", "apply"):
            comp = slug.title()

    # Check if title starts with "Company - Role" or has "Role at Company"
    if not comp or comp.lower() in PLATFORM_DOMAIN_NAMES or "listing" in comp.lower() or "startup" in comp.lower():
        if " - " in clean_title:
            left, right = clean_title.split(" - ", 1)
            # e.g., "Apexon - GenAI Full Stack Engineer ..."
            if 2 <= len(left) <= 40 and any(k in right.lower() for k in ("engineer", "intern", "developer", "ai", "office", "python")):
                comp = left.strip()
                clean_title = right.strip()
        elif " at " in clean_title:
            left, right = clean_title.rsplit(" at ", 1)
            cand_comp = right.split("|")[0].split("•")[0].split("-")[0].strip()
            if 2 <= len(cand_comp) <= 45:
                comp = cand_comp
                clean_title = left.strip()
        elif " hiring " in clean_title.lower():
            idx = clean_title.lower().index(" hiring ")
            comp = clean_title[:idx].strip()
            clean_title = clean_title[idx + 8 :].strip()

    if not comp or comp.lower() in PLATFORM_DOMAIN_NAMES:
        comp = netloc.split(".")[0].replace("-", " ").title() if netloc and netloc not in PLATFORM_DOMAIN_NAMES else "Unknown Company"
    return comp, clean_title


def extract_contacts(text: str) -> tuple[str, str]:
    """Extract recruiter email and LinkedIn profile from job text if available."""
    emails = [
        e for e in EMAIL_REGEX.findall(text or "")
        if not e.lower().endswith(("example.com", "sentry.io", "wixpress.com"))
    ]
    linkedin = LINKEDIN_PERSON_REGEX.findall(text or "")
    return (emails[0] if emails else ""), (linkedin[0] if linkedin else "")


class MultiSourceJobScraper:
    """Scrapes LinkedIn, Indeed, Naukri, Hirist, Wellfound, Instahyre, company watchlists, and web search."""

    def __init__(
        self,
        db: JobDatabase,
        settings: Settings | None = None,
        llm: GeminiClient | None = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.llm = llm or GeminiClient(self.settings)
        self._html_links_hash: dict[str, str] = {}

    async def search_all(self, platforms: list[str] | None = None) -> list[RawJobPosting]:
        """Run all enabled job sources concurrently and return combined raw postings."""
        prefs = load_yaml_config("search_preferences.yaml")
        enabled = platforms or prefs.get("platforms", {}).get("enabled", [])
        queries: list[str] = prefs.get("search_queries", [])

        named_tasks: list[tuple[str, Any]] = []
        if "company_watchlist" in enabled:
            named_tasks.append(("company_watchlist", self.scrape_company_watchlist()))
        if "linkedin" in enabled:
            named_tasks.append(("linkedin", self.scrape_linkedin(queries)))
        if "indeed" in enabled:
            named_tasks.append(("indeed", self.scrape_indeed(queries)))
        if "naukri" in enabled:
            named_tasks.append(("naukri", self.scrape_naukri(queries)))
        if "hirist" in enabled:
            named_tasks.append(("hirist", self.scrape_hirist(queries)))
        if "wellfound" in enabled:
            named_tasks.append(("wellfound", self.scrape_wellfound(queries)))
        if "instahyre" in enabled:
            named_tasks.append(("instahyre", self.scrape_instahyre(queries)))
        if "web_discovery" in enabled:
            named_tasks.append(("web_discovery", self.discover_via_web_search(queries)))

        async def _guarded(name: str, coro: Any) -> list[RawJobPosting]:
            try:
                res = await asyncio.wait_for(coro, timeout=self.settings.scraper_source_timeout_seconds)
                logger.info("Scraper source %-18s returned %d raw postings.", name, len(res))
                return res
            except TimeoutError:
                logger.warning("Scraper source %s timed out after %.0fs.", name, self.settings.scraper_source_timeout_seconds)
                await self.db.record_scrape_failure(name, name, f"Source timed out after {self.settings.scraper_source_timeout_seconds}s")
                return []
            except Exception as exc:
                logger.warning("Scraper task error (%s): %s", name, exc)
                await self.db.record_scrape_failure(name, name, str(exc))
                return []

        results = await asyncio.gather(*[_guarded(n, c) for n, c in named_tasks])
        combined: list[RawJobPosting] = []
        for res in results:
            combined.extend(res)
        return combined

    def _http_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(connect=10.0, read=self.settings.http_timeout_seconds, write=10.0, pool=10.0)

    async def _http_get_with_retry(self, client: httpx.AsyncClient, url: str, name: str) -> httpx.Response:
        async def _do() -> httpx.Response:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp

        return await run_with_retry_and_timeout(
            _do,
            timeout_seconds=self.settings.http_timeout_seconds,
            max_attempts=self.settings.retry_max_attempts,
            operation_name=f"http_get({name})",
        )

    # ------------------------------------------------------------------
    # 1. Company Watchlist (Greenhouse, Lever, Ashby, Generic Career HTML)
    # ------------------------------------------------------------------
    async def scrape_company_watchlist(self) -> list[RawJobPosting]:
        cfg = load_yaml_config("config/companies.yaml")
        companies = [c for c in cfg.get("companies", []) if c.get("enabled", True)]
        out: list[RawJobPosting] = []

        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=self._http_timeout(), follow_redirects=True) as client:
            for comp in companies:
                name = comp["name"]
                ctype = comp.get("type", "generic_html").lower()
                url = comp["url"]
                try:
                    if ctype == "greenhouse":
                        out.extend(await self._scrape_greenhouse(client, name, url))
                    elif ctype == "lever":
                        out.extend(await self._scrape_lever(client, name, url))
                    elif ctype == "ashby":
                        out.extend(await self._scrape_ashby(client, name, url))
                    elif ctype == "workday":
                        out.extend(await self._scrape_workday(client, name, url))
                    elif ctype == "smartrecruiters":
                        out.extend(await self._scrape_smartrecruiters(client, name, url))
                    else:
                        out.extend(await self._scrape_generic_career_page(client, name, url))
                except Exception as exc:
                    logger.warning("Watchlist scrape failed for %s (%s): %s", name, url, exc)
                    await self.db.record_scrape_failure(f"company:{ctype}", url, str(exc), {"company": name})
        return out

    async def _scrape_greenhouse(self, client: httpx.AsyncClient, company: str, board_url: str) -> list[RawJobPosting]:
        slug = urlparse(board_url).path.strip("/").split("/")[-1]
        api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
        resp = await self._http_get_with_retry(client, api_url, f"greenhouse:{slug}")
        data = resp.json()
        postings: list[RawJobPosting] = []
        for j in data.get("jobs", []):
            content = BeautifulSoup(j.get("content") or "", "lxml").get_text(" ", strip=True)
            email, linkedin = extract_contacts(content)
            postings.append(
                RawJobPosting(
                    company=company,
                    title=j.get("title", ""),
                    url=j.get("absolute_url", board_url),
                    platform="company_greenhouse",
                    location=(j.get("location") or {}).get("name", "Unspecified"),
                    posted_time=str(j.get("updated_at") or "Recently")[:10],
                    description=content[:3500],
                    recruiter_email=email,
                    recruiter_linkedin=linkedin,
                )
            )
        return postings

    async def _scrape_lever(self, client: httpx.AsyncClient, company: str, board_url: str) -> list[RawJobPosting]:
        slug = urlparse(board_url).path.strip("/").split("/")[-1]
        api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        resp = await self._http_get_with_retry(client, api_url, f"lever:{slug}")
        jobs = resp.json()
        postings: list[RawJobPosting] = []
        for j in jobs:
            cats = j.get("categories") or {}
            desc = j.get("descriptionPlain") or ""
            email, linkedin = extract_contacts(desc)
            postings.append(
                RawJobPosting(
                    company=company,
                    title=j.get("text", ""),
                    url=j.get("hostedUrl", board_url),
                    platform="company_lever",
                    location=cats.get("location") or j.get("workplaceType") or "Unspecified",
                    posted_time="Recently",
                    description=desc[:3500],
                    recruiter_email=email,
                    recruiter_linkedin=linkedin,
                )
            )
        return postings

    async def _scrape_ashby(self, client: httpx.AsyncClient, company: str, board_url: str) -> list[RawJobPosting]:
        slug = urlparse(board_url).path.strip("/").split("/")[-1]
        api_url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        resp = await self._http_get_with_retry(client, api_url, f"ashby:{slug}")
        data = resp.json()
        postings: list[RawJobPosting] = []
        for j in data.get("jobs", []):
            desc = j.get("descriptionPlain") or ""
            email, linkedin = extract_contacts(desc)
            postings.append(
                RawJobPosting(
                    company=company,
                    title=j.get("title", ""),
                    url=j.get("jobUrl", board_url),
                    platform="company_ashby",
                    location=j.get("location") or ("Remote" if j.get("isRemote") else "Unspecified"),
                    posted_time=str(j.get("publishedAt") or "Recently")[:10],
                    description=desc[:3500],
                    recruiter_email=email,
                    recruiter_linkedin=linkedin,
                )
            )
        return postings

    async def _scrape_workday(self, client: httpx.AsyncClient, company: str, board_url: str) -> list[RawJobPosting]:
        """Workday public CXS jobs API: POST {origin}/wday/cxs/{tenant}/{site}/jobs."""
        parsed = urlparse(board_url)
        host = parsed.netloc.lower().replace("www.", "")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        parts = [p for p in parsed.path.split("/") if p]
        if "recruiting" in parts:
            idx = parts.index("recruiting")
            tenant = parts[idx + 1] if len(parts) > idx + 1 else host.split(".")[0]
            site = parts[idx + 2] if len(parts) > idx + 2 else "careers"
        else:
            tenant = host.split(".")[0]
            site = parts[0] if parts else "careers"
        api_url = f"{origin}/wday/cxs/{tenant}/{site}/jobs"

        async def _search() -> httpx.Response:
            resp = await client.post(api_url, json={"limit": 20, "offset": 0, "searchText": ""})
            resp.raise_for_status()
            return resp

        resp = await run_with_retry_and_timeout(
            _search,
            timeout_seconds=self.settings.http_timeout_seconds,
            max_attempts=self.settings.retry_max_attempts,
            operation_name=f"http_post(workday:{tenant})",
        )
        data = resp.json()
        postings: list[RawJobPosting] = []
        for j in (data.get("jobPostings") or [])[:20]:
            external_path = j.get("externalPath") or ""
            job_url = urljoin(origin, external_path) if external_path else board_url
            location = j.get("location") or "Unspecified"
            if j.get("secondaryLocations"):
                extras = ", ".join((sl.get("location") or "") for sl in j.get("secondaryLocations") if sl.get("location"))
                if extras:
                    location = f"{location}; {extras}"
            bullets = j.get("bulletFields") or []
            desc = " | ".join(str(b) for b in bullets) if isinstance(bullets, list) else str(bullets)
            posted = str(j.get("postedOn") or "Recently")
            postings.append(
                RawJobPosting(
                    company=company,
                    title=j.get("title", ""),
                    url=job_url,
                    platform="company_workday",
                    location=location,
                    posted_time=posted,
                    description=desc,
                )
            )

        # Enrich the most recent postings with full descriptions from the job detail API
        async def _enrich(posting: RawJobPosting) -> None:
            detail_path = urlparse(posting.url).path
            detail_url = f"{origin}/wday/cxs/{tenant}/{site}{detail_path}"
            try:
                detail = await self._http_get_with_retry(client, detail_url, f"workday-detail:{tenant}")
                ddata = detail.json().get("jobPostingInfo") or {}
                text = BeautifulSoup(ddata.get("jobDescription") or "", "lxml").get_text(" ", strip=True)
                posting.description = text[:3500]
                email, linkedin = extract_contacts(text)
                posting.recruiter_email = email
                posting.recruiter_linkedin = linkedin
                if ddata.get("postedOn"):
                    posting.posted_time = str(ddata["postedOn"])
            except Exception as exc:
                logger.debug("Workday detail fetch failed for %s: %s", posting.url, exc)

        await asyncio.gather(*[_enrich(p) for p in postings[:8]])
        return postings

    async def _scrape_smartrecruiters(self, client: httpx.AsyncClient, company: str, board_url: str) -> list[RawJobPosting]:
        """SmartRecruiters public postings API: /v1/companies/{slug}/postings."""
        slug = urlparse(board_url).path.strip("/").split("/")[0]
        api_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=50"
        resp = await self._http_get_with_retry(client, api_url, f"smartrecruiters:{slug}")
        data = resp.json()
        postings: list[RawJobPosting] = []
        for j in data.get("content", []):
            loc = j.get("location") or {}
            location = ", ".join(p for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p) or "Unspecified"
            if loc.get("remote"):
                location = f"Remote ({location})" if location != "Unspecified" else "Remote"
            released = str(j.get("releasedDate") or "Recently")[:10]
            job_url = f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}"
            postings.append(
                RawJobPosting(
                    company=company,
                    title=j.get("name", ""),
                    url=job_url,
                    platform="company_smartrecruiters",
                    location=location,
                    posted_time=released,
                )
            )

        async def _enrich(posting: RawJobPosting) -> None:
            detail_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting.url.rsplit('/', 1)[-1]}"
            try:
                detail = await self._http_get_with_retry(client, detail_url, f"smartrecruiters-detail:{slug}")
                ddata = detail.json()
                sections = ddata.get("jobAd", {}).get("sections") or {}
                text = " ".join(
                    BeautifulSoup(str(sections.get(k) or ""), "lxml").get_text(" ", strip=True)
                    for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation")
                ).strip()
                posting.description = text[:3500]
                email, linkedin = extract_contacts(text)
                posting.recruiter_email = email
                posting.recruiter_linkedin = linkedin
                apply_url = ddata.get("applyUrl")
                if apply_url:
                    posting.raw_metadata["apply_url"] = apply_url
            except Exception as exc:
                logger.debug("SmartRecruiters detail fetch failed for %s: %s", posting.url, exc)

        await asyncio.gather(*[_enrich(p) for p in postings[:8]])
        return postings

    async def _scrape_generic_career_page(
        self, client: httpx.AsyncClient, company: str, url: str
    ) -> list[RawJobPosting]:
        html = ""
        try:
            resp = await client.get(url)
            if resp.status_code < 400 and len(resp.text) > 500:
                html = resp.text
        except Exception:
            pass

        if not html:
            return []

        soup = BeautifulSoup(html, "lxml")
        links_summary = []
        for a in soup.find_all("a", href=True):
            txt = a.get_text(" ", strip=True)
            href = a["href"]
            if len(txt) >= 5 and any(
                k in (txt + " " + href).lower()
                for k in ("ai", "ml", "python", "engineer", "intern", "founder", "job", "career", "role")
            ):
                href = urljoin(url, href)
                links_summary.append(f"{txt} -> {href}")

        if not links_summary:
            return []

        digest = hashlib.sha256("\n".join(links_summary[:60]).encode("utf-8")).hexdigest()
        if self._html_links_hash.get(url) == digest:
            logger.debug("Career page unchanged (%s); skipping Gemini HTML extraction.", url)
            return []

        if self.llm.is_configured:
            prompt = (
                f"Extract relevant fresher/intern AI, ML, Python, Backend, or Founder's Office jobs for {company} "
                f"from these career links & page snippet.\nPage URL: {url}\n"
                f"Candidate links:\n" + "\n".join(links_summary[:60])
            )
            extracted = await self.llm.generate_structured(prompt, ExtractedJobList)
            self._html_links_hash[url] = digest
            return [
                RawJobPosting(
                    company=item.company or company,
                    title=item.title,
                    url=item.url or url,
                    platform="company_website",
                    location=item.location,
                    job_type=JobType(item.job_type) if item.job_type in ("internship", "full_time_fresher") else JobType.UNKNOWN,
                    compensation_raw=item.compensation_raw,
                    posted_time=item.posted_time,
                    description=item.description,
                    recruiter_email=item.recruiter_email,
                )
                for item in extracted.jobs
            ]
        return []

    # ------------------------------------------------------------------
    # 2. LinkedIn Public Guest Job Search
    # ------------------------------------------------------------------
    async def scrape_linkedin(self, queries: list[str]) -> list[RawJobPosting]:
        postings: list[RawJobPosting] = []
        prefs = load_yaml_config("search_preferences.yaml")
        cities = prefs.get("locations", {}).get("allowed_cities", ["India"])
        roles = prefs.get("target_roles", ["AI Engineer", "Python Backend Engineer"])[:4]
        search_terms = [(f"{r} intern OR fresher", cities[0].title() if cities else "Remote") for r in roles]
        if queries:
            search_terms[0] = (queries[0], "India" if any("india" in c.lower() for c in cities) else "Remote")
        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=self._http_timeout(), follow_redirects=True) as client:
            for idx, (keywords, location) in enumerate(search_terms):
                if idx > 0:
                    await asyncio.sleep(1.5)
                api_url = (
                    "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
                    f"?keywords={quote_plus(keywords)}&location={quote_plus(location)}&f_TPR=r86400&start=0"
                )
                try:
                    resp = await self._http_get_with_retry(client, api_url, "linkedin")
                    soup = BeautifulSoup(resp.text, "lxml")
                    for card in soup.select("li"):
                        title_el = card.select_one("h3.base-search-card__title")
                        comp_el = card.select_one("h4.base-search-card__subtitle")
                        loc_el = card.select_one("span.job-search-card__location")
                        link_el = card.select_one("a.base-card__full-link")
                        time_el = card.select_one("time")
                        if not (title_el and link_el):
                            continue
                        postings.append(
                            RawJobPosting(
                                company=comp_el.get_text(strip=True) if comp_el else "Unknown",
                                title=title_el.get_text(strip=True),
                                url=link_el.get("href", "").split("?")[0],
                                platform="linkedin",
                                location=loc_el.get_text(strip=True) if loc_el else location,
                                posted_time=time_el.get_text(strip=True) if time_el else "Last 24h",
                            )
                        )
                except Exception as exc:
                    await self.db.record_scrape_failure("linkedin", api_url, str(exc))
        return postings

    async def _fetch_portal_html(self, url: str, platform: str) -> str | None:
        """Fetch portal HTML via httpx with bot/CAPTCHA detection."""
        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=self._http_timeout(), follow_redirects=True) as client:
            resp = await self._http_get_with_retry(client, url, platform)
            lower = resp.text.lower()
            if any(sig in lower for sig in ("captcha", "verify you are human", "challenges.cloudflare")):
                await self.db.record_scrape_failure(platform, url, f"Bot/CAPTCHA challenge on {platform}")
                return None
            return resp.text

    # ------------------------------------------------------------------
    # 3. Indeed India
    # ------------------------------------------------------------------
    async def scrape_indeed(self, queries: list[str]) -> list[RawJobPosting]:
        postings: list[RawJobPosting] = []
        prefs = load_yaml_config("search_preferences.yaml")
        cities = prefs.get("locations", {}).get("allowed_cities", ["Remote"])
        roles = prefs.get("target_roles", ["AI Engineer", "Python Backend Engineer"])[:3]
        indeed_queries = [(f"{r} fresher OR intern", cities[i % len(cities)].title()) for i, r in enumerate(roles)]
        for q, loc in indeed_queries:
            url = f"https://in.indeed.com/jobs?q={quote_plus(q)}&l={quote_plus(loc)}&fromage=1"
            try:
                html = await self._fetch_portal_html(url, "indeed")
                if not html:
                    continue
                soup = BeautifulSoup(html, "lxml")
                for card in soup.select("div.job_seen_beacon, td.resultContent"):
                    title_el = card.select_one("h2.jobTitle a, a.jcs-JobTitle")
                    comp_el = card.select_one("[data-testid='company-name'], span.companyName")
                    loc_el = card.select_one("[data-testid='text-location'], div.companyLocation")
                    sal_el = card.select_one("[data-testid='attribute_snippet_testid'], div.salary-snippet-container")
                    if not title_el:
                        continue
                    href = title_el.get("href", "")
                    if href:
                        href = urljoin("https://in.indeed.com", href)
                    postings.append(
                        RawJobPosting(
                            company=comp_el.get_text(strip=True) if comp_el else "Unknown",
                            title=title_el.get_text(" ", strip=True),
                            url=href,
                            platform="indeed",
                            location=loc_el.get_text(" ", strip=True) if loc_el else loc,
                            compensation_raw=sal_el.get_text(" ", strip=True) if sal_el else "Not Specified",
                            posted_time="Last 24h",
                        )
                    )
            except Exception as exc:
                await self.db.record_scrape_failure("indeed", url, str(exc))
        return postings

    # ------------------------------------------------------------------
    # 4. Naukri
    # ------------------------------------------------------------------
    async def scrape_naukri(self, queries: list[str]) -> list[RawJobPosting]:
        postings: list[RawJobPosting] = []
        prefs = load_yaml_config("search_preferences.yaml")
        portal_urls = prefs.get("portal_urls", {}).get("naukri", [])
        if portal_urls:
            naukri_urls = [str(u) for u in portal_urls]
        else:
            min_exp = int(prefs.get("min_experience_years", 0))
            max_days = max(1, int(prefs.get("max_job_age_hours", 24)) // 24)
            roles = prefs.get("target_roles", ["AI Engineer", "Python Backend Engineer"])[:3]
            cities = prefs.get("locations", {}).get("allowed_cities", ["india"])[:2]
            naukri_urls = [
                f"https://www.naukri.com/{r.lower().replace(' ', '-')}-jobs-in-{cities[i % len(cities)].lower().replace(' ', '-')}?experience={min_exp}&jobAge={max_days}"
                for i, r in enumerate(roles)
            ]
        for url in naukri_urls:
            try:
                html = await self._fetch_portal_html(url, "naukri")
                if not html:
                    continue
                soup = BeautifulSoup(html, "lxml")
                for card in soup.select("div.srp-jobtuple-wrapper, article.jobTuple"):
                    title_el = card.select_one("a.title")
                    comp_el = card.select_one("a.comp-name, a.subTitle")
                    loc_el = card.select_one("span.locWdth, li.location span")
                    sal_el = card.select_one("span.sal-wrap span, li.salary span")
                    time_el = card.select_one("span.job-post-day")
                    if not title_el:
                        continue
                    postings.append(
                        RawJobPosting(
                            company=comp_el.get_text(strip=True) if comp_el else "Unknown",
                            title=title_el.get_text(strip=True),
                            url=title_el.get("href", url),
                            platform="naukri",
                            location=loc_el.get_text(" ", strip=True) if loc_el else "India",
                            compensation_raw=sal_el.get_text(" ", strip=True) if sal_el else "Not Specified",
                            posted_time=time_el.get_text(strip=True) if time_el else "Recently",
                        )
                    )
            except Exception as exc:
                await self.db.record_scrape_failure("naukri", url, str(exc))
        return postings

    # ------------------------------------------------------------------
    # 5. Hirist
    # ------------------------------------------------------------------
    async def scrape_hirist(self, queries: list[str]) -> list[RawJobPosting]:
        postings: list[RawJobPosting] = []
        prefs = load_yaml_config("search_preferences.yaml")
        portal_urls = prefs.get("portal_urls", {}).get("hirist", [])
        if portal_urls:
            urls = [str(u) for u in portal_urls]
        else:
            min_exp = int(prefs.get("min_experience_years", 0))
            max_exp = int(prefs.get("max_experience_years", 1))
            roles = prefs.get("target_roles", ["AI Engineer", "Python Backend"])[:2]
            urls = [
                f"https://www.hirist.tech/search/{r.lower().replace(' ', '-')}-jobs?minexp={min_exp}&maxexp={max_exp}"
                for r in roles
            ]
        for url in urls:
            try:
                html = await self._fetch_portal_html(url, "hirist")
                if not html:
                    continue
                soup = BeautifulSoup(html, "lxml")
                for a in soup.select("a[href*='/j/']"):
                    raw_text = a.get_text(" ", strip=True)
                    href = a.get("href", "")
                    if len(raw_text) < 4:
                        continue
                    href = urljoin("https://www.hirist.tech", href)
                    card = a.parent.parent if a.parent and a.parent.parent else a.parent
                    parent_txt = card.get_text(" | ", strip=True) if card else ""
                    # Extract "Posted X hours/days/weeks ago" if present in Hirist anchor text
                    posted_match = re.search(r"(Posted\s+\d+\s+\w+\s+ago)", raw_text, re.IGNORECASE)
                    posted_str = posted_match.group(1) if posted_match else "Recently"
                    # Trim trailing "Posted X ago" / experience / skill clutter from Hirist anchor text
                    title_part = re.split(r"\b\d+\s*-\s*\d+\s*yrs\b|Posted\s+\d+", raw_text, maxsplit=1)[0].strip()
                    comp_el = card.select_one("[class*='company'], [class*='org']") if card else None
                    raw_comp = comp_el.get_text(" ", strip=True) if comp_el else ""
                    company_name, clean_title = extract_company_from_url_or_title(href, title_part or raw_text, raw_comp)
                    postings.append(
                        RawJobPosting(
                            company=company_name,
                            title=clean_title[:160],
                            url=href,
                            platform="hirist",
                            location=self._infer_location_hint(parent_txt or raw_text),
                            description=parent_txt[:700],
                            posted_time=posted_str,
                        )
                    )
            except Exception as exc:
                await self.db.record_scrape_failure("hirist", url, str(exc))
        return postings

    # ------------------------------------------------------------------
    # 6. Wellfound (AngelList Talent)
    # ------------------------------------------------------------------
    async def scrape_wellfound(self, queries: list[str]) -> list[RawJobPosting]:
        postings: list[RawJobPosting] = []
        prefs = load_yaml_config("search_preferences.yaml")
        portal_urls = prefs.get("portal_urls", {}).get("wellfound", [])
        if portal_urls:
            urls = [str(u) for u in portal_urls]
        else:
            roles = prefs.get("target_roles", ["Software Engineer"])[:2]
            urls = [
                f"https://wellfound.com/role/l/{r.lower().replace(' ', '-').replace('/', '-')}/india"
                for r in roles
            ]
        for url in urls:
            try:
                html = await self._fetch_portal_html(url, "wellfound")
                if not html:
                    continue
                soup = BeautifulSoup(html, "lxml")
                for a in soup.select("a[href*='/jobs/']"):
                    title = a.get_text(" ", strip=True)
                    href = a.get("href", "")
                    if len(title) < 4:
                        continue
                    href = urljoin("https://wellfound.com", href)
                    card = a.find_parent("div")
                    comp_link = card.select_one("a[href*='/company/']") if card else None
                    raw_comp = comp_link.get_text(" ", strip=True) if comp_link else ""
                    company_name, clean_title = extract_company_from_url_or_title(href, title, raw_comp)
                    card_text = card.get_text(" | ", strip=True) if card else ""
                    postings.append(
                        RawJobPosting(
                            company=company_name,
                            title=clean_title,
                            url=href,
                            platform="wellfound",
                            location=self._infer_location_hint(card_text),
                            description=card_text[:600],
                            posted_time="Recently",
                        )
                    )
            except Exception as exc:
                await self.db.record_scrape_failure("wellfound", url, str(exc))
        return postings

    # ------------------------------------------------------------------
    # 6b. Instahyre
    # ------------------------------------------------------------------
    async def scrape_instahyre(self, queries: list[str]) -> list[RawJobPosting]:
        postings: list[RawJobPosting] = []
        prefs = load_yaml_config("search_preferences.yaml")
        portal_urls = prefs.get("portal_urls", {}).get("instahyre", [])
        if portal_urls:
            urls = [str(u) for u in portal_urls]
        else:
            roles = prefs.get("target_roles", ["AI Engineer", "Python Backend"])[:2]
            urls = [
                f"https://www.instahyre.com/{r.lower().replace(' ', '-').replace('/', '-')}-jobs"
                for r in roles
            ]
        seen: set[str] = set()
        for url in urls:
            try:
                html = await self._fetch_portal_html(url, "instahyre")
                if not html:
                    continue
                soup = BeautifulSoup(html, "lxml")
                for a in soup.select("a[href*='job']"):
                    href = a.get("href", "")
                    raw_text = a.get_text(" ", strip=True)
                    if len(raw_text) < 4 or not re.search(r"/job[s]?/", href):
                        continue
                    href = urljoin("https://www.instahyre.com", href).split("?")[0]
                    if href in seen:
                        continue
                    seen.add(href)
                    card = a.parent.parent if a.parent and a.parent.parent else a.parent
                    parent_txt = card.get_text(" | ", strip=True) if card else raw_text
                    posted_match = re.search(r"(\d+\s+(?:hour|hr|day|week|month)s?\s+ago|today|just now)", parent_txt, re.IGNORECASE)
                    posted_str = posted_match.group(1) if posted_match else "Recently"
                    title_part = re.split(r"\b\d+\s*-\s*\d+\s*yrs\b|\d+\s+(?:hour|hr|day|week|month)s?\s+ago", raw_text, maxsplit=1, flags=re.IGNORECASE)[0].strip()
                    comp_el = card.select_one("[class*='company'], [class*='employer'], [class*='org']") if card else None
                    raw_comp = comp_el.get_text(" ", strip=True) if comp_el else ""
                    company_name, clean_title = extract_company_from_url_or_title(href, title_part or raw_text, raw_comp)
                    postings.append(
                        RawJobPosting(
                            company=company_name,
                            title=clean_title[:160],
                            url=href,
                            platform="instahyre",
                            location=self._infer_location_hint(parent_txt or raw_text),
                            description=parent_txt[:700],
                            posted_time=posted_str,
                        )
                    )
            except Exception as exc:
                await self.db.record_scrape_failure("instahyre", url, str(exc))
        return postings

    # ------------------------------------------------------------------
    # 7. Internet-wide Web Discovery (DDGS + Gemini Google Search Grounding)
    # ------------------------------------------------------------------
    async def discover_via_web_search(self, queries: list[str]) -> list[RawJobPosting]:
        postings: list[RawJobPosting] = []
        prefs = load_yaml_config("search_preferences.yaml")
        roles = prefs.get("target_roles", ["AI Engineer", "Python Backend Engineer"])[:4]
        cities = prefs.get("locations", {}).get("allowed_cities", ["Remote"])[:6]
        roles_expr = " OR ".join(f'"{r}"' for r in roles)
        locs_expr = " OR ".join(f'"{c.title()}"' for c in cities + ["Remote"])

        targeted_dorks = [
            f"site:jobs.lever.co OR site:boards.greenhouse.io OR site:jobs.ashbyhq.com ({roles_expr}) ({locs_expr}) intern OR fresher",
            f"site:wellfound.com/jobs ({roles_expr}) ({locs_expr})",
            f"({roles_expr}) (intern OR fresher) ({locs_expr}) apply email OR careers",
        ]
        for q in targeted_dorks:
            try:
                results = await asyncio.wait_for(
                    asyncio.to_thread(lambda query=q: list(DDGS().text(query, max_results=10, timelimit="d"))),
                    timeout=15.0,
                )
                for r in results:
                    href = (r.get("href") or r.get("url") or "").strip()
                    title = r.get("title") or ""
                    body = r.get("body") or ""
                    if not href or not title or not href.startswith(("http://", "https://")) or "/go/v1/" in href:
                        continue
                    email, linkedin = extract_contacts(body)
                    company_name, clean_title = extract_company_from_url_or_title(href, title)
                    postings.append(
                        RawJobPosting(
                            company=company_name,
                            title=clean_title[:140],
                            url=href,
                            platform="web_discovery",
                            location=self._infer_location_hint(f"{title} {body}"),
                            description=body,
                            recruiter_email=email,
                            recruiter_linkedin=linkedin,
                            posted_time="Discovered Today",
                        )
                    )
            except Exception as exc:
                await self.db.record_scrape_failure("web_discovery_ddgs", q, str(exc))

        # Also use Gemini Google Search Grounding when Gemini API key is configured
        if self.llm.is_configured and getattr(self.llm, "has_web_grounding", True):
            try:
                g_prompt = (
                    "Find job postings published in the LAST 24 HOURS ONLY for fresher or internship openings matching: "
                    f"{', '.join(roles)} in locations: {', '.join(c.title() for c in cities)} or Remote. "
                    "Return company name, role title, location, compensation if stated, and direct apply URL."
                )
                summary, urls = await self.llm.search_web_grounded(g_prompt)
                for u in urls[:10]:
                    uri = u.get("uri", "")
                    if not uri:
                        continue
                    comp_name, clean_title = extract_company_from_url_or_title(
                        uri, u.get("title") or "AI / Python / Founder's Office Opportunity"
                    )
                    postings.append(
                        RawJobPosting(
                            company=comp_name,
                            title=clean_title,
                            url=uri,
                            platform="gemini_web_search",
                            location=self._infer_location_hint(summary),
                            description=summary[:1200],
                            posted_time="Recent",
                        )
                    )
            except Exception as exc:
                await self.db.record_scrape_failure("gemini_web_search", "google_search_grounding", str(exc))

        return postings

    @staticmethod
    def _infer_location_hint(text: str) -> str:
        prefs = load_yaml_config("search_preferences.yaml")
        cities = prefs.get("locations", {}).get("allowed_cities", []) + ["Remote"]
        lower = text.lower()
        for city in cities:
            if city.lower() in lower:
                return city.title()
        return "Remote / Unspecified"
