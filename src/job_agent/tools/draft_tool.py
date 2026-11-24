"""Drafts the exact application payload (email, cover note, screening answers) for review before confirmation."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from job_agent.config import load_yaml_config
from job_agent.llm import GeminiClient
from job_agent.models import ApplicationChannel, DraftApplication, JobType, RawJobPosting
from job_agent.tools.contact_research_tool import ContactResearchResult
from job_agent.tools.resume_tool import load_candidate_context

logger = logging.getLogger(__name__)


class ScreeningAnswerItem(BaseModel):
    question: str
    answer: str


class DraftLLMOutput(BaseModel):
    email_subject: str = ""
    cover_note_or_email_body: str
    screening_answers: list[ScreeningAnswerItem] = Field(default_factory=list)


class ApplicationDraftTool:
    """Generates exact tailored application payloads before the user confirms."""

    def __init__(self, llm: GeminiClient | None = None) -> None:
        self.llm = llm or GeminiClient()

    async def draft_for_job(
        self,
        raw: RawJobPosting,
        job_type: JobType,
        candidate_ctx: dict[str, Any] | None = None,
        research: ContactResearchResult | None = None,
    ) -> DraftApplication:
        ctx = candidate_ctx or load_candidate_context()
        profile = ctx["profile"]
        cand_name = profile.get("name", "Candidate")
        cand_phone = profile.get("phone", "")
        cand_degree = profile.get("availability", {}).get("degree", "")
        cand_inst = profile.get("availability", {}).get("institution", "")
        cand_loc = profile.get("current_location", "Specified Location")
        relocate_list = ", ".join(profile.get("open_to_relocate", ["Remote"]))
        highlights = profile.get("highlights", [])
        highlights_line = "; ".join(highlights[:3]) if highlights else "relevant AI & backend projects"
        resume_file = ctx.get("resume_path") or profile.get("resume_path", "resume.pdf")

        links = profile.get("links", {})
        avail = profile.get("availability", {})
        comp = profile.get("compensation", {})

        has_email = bool(raw.recruiter_email or (research and research.best_email))
        channel = ApplicationChannel.EMAIL if has_email else ApplicationChannel.BROWSER_FORM
        research_note = ""
        if research:
            research_note = f"{research.best_contact_summary} — {research.outreach_angle}".strip(" —")

        # Adapt format style to specific job category
        title_l = raw.title.lower()
        if "founder" in title_l:
            role_format_hint = "Founder's Office format: crisp executive note highlighting 0-to-1 ownership, leadership, and shipping AI products fast."
        elif any(k in title_l for k in ("backend", "fastapi", "python backend")):
            role_format_hint = "Python Backend format: emphasize REST APIs, backend frameworks, relational/cache databases, Docker, and production reliability."
        else:
            role_format_hint = "Applied AI / Agentic AI format: emphasize LLM workflows, RAG/agents, tool calling, evaluations, and relevant highlights."

        default_answers = {
            "Availability / Notice Period": avail.get("notice_period", "Immediate joiner"),
            "Location / Relocation": f"{cand_loc} — open to {relocate_list}",
            "Expected Compensation": (
                comp.get("expected_stipend_text", "As per company standards")
                if job_type == JobType.INTERNSHIP
                else comp.get("expected_ctc_text", "Negotiable")
            ),
            "Links": f"GitHub: {links.get('github', '')} | LinkedIn: {links.get('linkedin', '')} | Portfolio: {links.get('portfolio', '')}",
        }

        if not self.llm.is_configured:
            edu = f" ({cand_degree}, {cand_inst})" if cand_degree else ""
            body = (
                f"Hi {raw.company} Hiring Team,\n\n"
                f"I am {cand_name}{edu}, applying for the {raw.title} role. "
                f"My background includes: {highlights_line}.\n\n"
                f"I am {avail.get('notice_period', 'available immediately')} based in {cand_loc} and open to {raw.location}. "
                f"Portfolio: {links.get('portfolio', '')} | GitHub: {links.get('github', '')}.\n\n"
                f"Best regards,\n{cand_name}\n{cand_phone}"
            ).strip()
            return DraftApplication(
                channel=channel,
                email_subject=f"Application: {raw.title} @ {raw.company} — {cand_name}",
                cover_note_or_email_body=body,
                screening_answers=default_answers,
                contact_research_summary=research_note,
                resume_file=resume_file,
            )

        contact_context = ""
        if research:
            contact_context = (
                f"\nResearched Company Focus: {research.company_focus_summary}\n"
                f"Researched Contacts (Recruiters/Leads/Executives): {research.best_contact_summary}\n"
                f"Outreach Angle: {research.outreach_angle}\n"
            )

        prompts_cfg = load_yaml_config("prompts.yaml")
        tmpl = prompts_cfg.get("draft_prompt")
        prefs_summary = profile.get(
            "preferences_summary",
            f"{avail.get('notice_period', 'Immediate joiner')}; {cand_loc}; open to {relocate_list}",
        )
        if tmpl:
            prompt = tmpl.format(
                candidate_name=cand_name,
                role_format_hint=role_format_hint,
                resume_text=ctx["resume_text"][:3000],
                preferences_summary=prefs_summary,
                company=raw.company,
                job_title=raw.title,
                job_type=job_type.value,
                location=raw.location,
                platform=raw.platform,
                contact_context=contact_context,
                description=raw.description[:2500],
            )
        else:
            prompt = (
                f"Write a concise, factual job application payload for {cand_name}.\n"
                f"Format Guidance: {role_format_hint}\nResume:\n{ctx['resume_text'][:3000]}\n"
                f"Job: {raw.title} @ {raw.company} ({raw.location})\n{contact_context}\n{raw.description[:2500]}"
            )
        try:
            res = await self.llm.generate_structured(prompt, DraftLLMOutput)
            llm_answers = {item.question: item.answer for item in res.screening_answers if item.question}
            merged_answers = {**default_answers, **llm_answers}
            return DraftApplication(
                channel=channel,
                email_subject=res.email_subject or f"Application: {raw.title} @ {raw.company} — {cand_name}",
                cover_note_or_email_body=res.cover_note_or_email_body,
                screening_answers=merged_answers,
                contact_research_summary=research_note,
                resume_file=resume_file,
            )
        except Exception as exc:
            logger.warning("Gemini draft generation fallback used: %s", exc)
            return DraftApplication(
                channel=channel,
                email_subject=f"Application: {raw.title} @ {raw.company} — {cand_name}",
                cover_note_or_email_body=(
                    f"Hi {raw.company} Team,\n\nI'm {cand_name}, applying for {raw.title}. "
                    f"Highlights: {highlights_line}. Available: {avail.get('notice_period', 'Immediate')}.\n\nBest,\n{cand_name}"
                ),
                screening_answers=default_answers,
                contact_research_summary=research_note,
                resume_file=resume_file,
            )
