"""Researches company recruiters, leads, and executives to personalize job outreach drafts."""

from __future__ import annotations

import asyncio
import logging
import re

from ddgs import DDGS
from pydantic import BaseModel, Field

from job_agent.config import load_yaml_config
from job_agent.llm import GeminiClient
from job_agent.models import RawJobPosting

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
LINKEDIN_RE = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_-]+/?")


class ResearchedContact(BaseModel):
    name: str = ""
    role: str = ""
    email: str = ""
    linkedin_url: str = ""
    notes: str = ""


class ContactResearchResult(BaseModel):
    company_name: str
    company_focus_summary: str = ""
    outreach_angle: str = ""
    contacts: list[ResearchedContact] = Field(default_factory=list)
    best_email: str = ""
    best_contact_summary: str = ""


class ContactResearchTool:
    """Finds public contacts of recruiters, engineering leads, and executives for a target company & role."""

    def __init__(self, llm: GeminiClient | None = None) -> None:
        self.llm = llm or GeminiClient()

    async def research_for_job(self, raw: RawJobPosting) -> ContactResearchResult:
        company = (raw.company or "").strip()
        if not company or company.lower() in ("unknown", "unknown company"):
            return ContactResearchResult(company_name=company or "Unknown")

        snippets: list[str] = []
        found_emails: list[str] = []
        found_linkedins: list[str] = []

        for val in (raw.recruiter_email,):
            if val:
                found_emails.append(val)
        for val in (raw.recruiter_linkedin,):
            if val:
                found_linkedins.append(val)

        # 1. Public web search for recruiters, engineering leads, and founders/executives
        queries = [
            f'"{company}" ("recruiter" OR "talent acquisition" OR "HR" OR "hiring") ("email" OR "@" OR linkedin.com/in)',
            f'"{company}" ("founder" OR "CTO" OR "VP Engineering" OR "Head of AI" OR "Engineering Lead") linkedin.com/in',
        ]
        for q in queries:
            try:
                rows = await asyncio.wait_for(
                    asyncio.to_thread(lambda query=q: list(DDGS().text(query, max_results=5))),
                    timeout=15.0,
                )
                for r in rows:
                    text = f"{r.get('title', '')} | {r.get('body', '')} | {r.get('href', '')}"
                    snippets.append(text)
                    for e in EMAIL_RE.findall(text):
                        if not e.lower().endswith(("example.com", "sentry.io", "wixpress.com")) and e not in found_emails:
                            found_emails.append(e)
                    for li in LINKEDIN_RE.findall(text):
                        if li not in found_linkedins:
                            found_linkedins.append(li)
            except Exception as exc:
                logger.debug("Contact web search skipped for %s: %s", company, exc)

        # 2. Gemini grounded synthesis & leadership/recruiter research
        if self.llm.is_configured:
            try:
                prompts_cfg = load_yaml_config("prompts.yaml")
                tmpl = prompts_cfg.get("contact_research_prompt")
                if tmpl:
                    prompt = tmpl.format(
                        company=company,
                        job_title=raw.title,
                        description=raw.description[:1200],
                        snippets="\n".join(snippets[:10]),
                        emails=found_emails,
                        linkedins=found_linkedins,
                    )
                else:
                    prompt = (
                        f"Research public contacts for '{company}' ({raw.title}).\n"
                        f"Description:\n{raw.description[:1200]}\nSnippets:\n" + "\n".join(snippets[:10])
                    )
                result = await self.llm.generate_structured(prompt, ContactResearchResult)
                if not result.best_email and found_emails:
                    result.best_email = found_emails[0]
                if not result.best_contact_summary:
                    result.best_contact_summary = self._format_summary(result, found_emails, found_linkedins)
                return result
            except Exception as exc:
                logger.debug("Gemini contact research fallback used for %s: %s", company, exc)

        contacts: list[ResearchedContact] = []
        for idx, li in enumerate(found_linkedins[:3]):
            contacts.append(
                ResearchedContact(
                    name=f"Contact {idx + 1}",
                    role="Recruiter / Lead / Executive",
                    email=found_emails[idx] if idx < len(found_emails) else "",
                    linkedin_url=li,
                )
            )
        if found_emails and not contacts:
            contacts.append(ResearchedContact(name=f"{company} Hiring Team", role="Recruiting", email=found_emails[0]))

        res = ContactResearchResult(
            company_name=company,
            company_focus_summary=f"Hiring for {raw.title} at {company}.",
            outreach_angle=f"Highlight relevant AI/Python systems experience aligned with {company}'s {raw.title} role.",
            contacts=contacts,
            best_email=found_emails[0] if found_emails else "",
        )
        res.best_contact_summary = self._format_summary(res, found_emails, found_linkedins)
        return res

    @staticmethod
    def _format_summary(
        res: ContactResearchResult,
        emails: list[str],
        linkedins: list[str],
    ) -> str:
        parts: list[str] = []
        if res.contacts:
            top = [
                f"{c.name} ({c.role})" + (f" [{c.email}]" if c.email else (f" [{c.linkedin_url}]" if c.linkedin_url else ""))
                for c in res.contacts[:3]
            ]
            parts.append(" | ".join(top))
        elif emails or linkedins:
            parts.append(" | ".join((emails[:2] + linkedins[:2])))
        return " ; ".join(parts) if parts else "No public direct email/lead found"
