"""Dual Requirement Analyzer: (1) JD vs Resume skill/tool gap analyzer, (2) Agent new-tool capability gap analyzer."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from job_agent.config import Settings, get_settings, load_yaml_config
from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.models import ApplicationStatus, CapabilityGapSpec, RawJobPosting, SkillGapAnalysis
from job_agent.tools.resume_tool import load_candidate_context

logger = logging.getLogger(__name__)


class CapabilityGapItem(BaseModel):
    source_platform: str
    failure_reason: str
    proposed_tool_name: str
    proposed_capability: str
    implementation_outline: str
    priority: str = "medium"


class CapabilityGapLLMList(BaseModel):
    specs: list[CapabilityGapItem] = Field(default_factory=list)


COMMON_TECH_TOKENS = [
    "python", "fastapi", "django", "flask", "langgraph", "langchain", "mcp", "rag",
    "pytorch", "tensorflow", "scikit-learn", "pandas", "numpy", "docker", "kubernetes",
    "aws", "gcp", "azure", "postgresql", "redis", "mysql", "nextjs", "next.js", "react",
    "typescript", "playwright", "selenium", "celery", "kafka", "airflow", "mlflow",
    "vector", "faiss", "qdrant", "pinecone", "chromadb", "vllm", "hugging face", "openai", "gemini",
]


class ToolRequirementAnalyzer:
    """
    Analyzes both:
      1. JD vs Resume skill/tool gaps for candidate fit scoring & upskilling advice.
      2. Agent scraping/application failures to propose new tool/connector specs.
    """

    def __init__(self, db: JobDatabase, llm: GeminiClient | None = None, settings: Settings | None = None) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.llm = llm or GeminiClient(self.settings)

    async def analyze_skill_gap(
        self,
        raw: RawJobPosting,
        candidate_ctx: dict[str, Any] | None = None,
    ) -> SkillGapAnalysis:
        """Compare job requirements against candidate's resume skills and projects."""
        ctx = candidate_ctx or load_candidate_context()
        profile = ctx["profile"]
        candidate_skills = [s.lower() for s in profile.get("core_skills", [])]

        if self.llm.is_configured and len(raw.description.strip()) > 40:
            prompts_cfg = load_yaml_config("prompts.yaml")
            tmpl = prompts_cfg.get("skill_gap_prompt")
            if tmpl:
                prompt = tmpl.format(
                    core_skills=profile.get("core_skills", []),
                    resume_text=ctx["resume_text"][:2800],
                    job_title=raw.title,
                    company=raw.company,
                    location=raw.location,
                    description=raw.description[:2800],
                )
            else:
                prompt = (
                    "Analyze candidate fit and skill/tool gaps between the resume and job description.\n\n"
                    f"Candidate Skills: {profile.get('core_skills', [])}\n"
                    f"Resume Text:\n{ctx['resume_text'][:2800]}\n\n"
                    f"Job Title: {raw.title}\nCompany: {raw.company}\nLocation: {raw.location}\n"
                    f"Description:\n{raw.description[:2800]}\n\n"
                    "Return JSON matching SkillGapAnalysis."
                )
            try:
                return await self.llm.generate_structured(prompt, SkillGapAnalysis)
            except Exception as exc:
                logger.debug("Gemini skill-gap fallback used: %s", exc)

        # Deterministic keyword overlap fallback
        text_lower = f"{raw.title} {raw.description}".lower()
        jd_tokens = [tok for tok in COMMON_TECH_TOKENS if tok in text_lower]
        matched = [tok for tok in jd_tokens if any(tok in cs or cs in tok for cs in candidate_skills)]
        missing = [tok for tok in jd_tokens if tok not in matched]

        # Base score from title alignment + skill overlap
        score = 65
        if any(k in raw.title.lower() for k in ("ai", "ml", "python", "applied", "founder", "llm", "agent")):
            score += 15
        if jd_tokens:
            overlap_ratio = len(matched) / len(jd_tokens)
            score = int(min(98, max(45, 50 + overlap_ratio * 45)))

        return SkillGapAnalysis(
            match_score=score,
            matched_skills=matched[:8],
            missing_skills=missing[:6],
            missing_tools=[],
            recommended_projects_to_highlight=[h.split(":")[0] for h in profile.get("highlights", [])[:3]],
            summary=f"Matched {len(matched)}/{max(len(jd_tokens), 1)} detected stack keywords.",
        )

    async def analyze_agent_capability_gaps(self) -> list[CapabilityGapSpec]:
        """
        Inspect recent scraping/application failures and manual-action bottlenecks,
        and produce structured specs for new tools/connectors the agent needs.
        """
        failures = await self.db.get_recent_failures(limit=40)
        manual_jobs = await self.db.list_jobs(status=ApplicationStatus.NEEDS_MANUAL_ACTION, limit=20)
        failed_jobs = await self.db.list_jobs(status=ApplicationStatus.FAILED, limit=20)

        if not failures and not manual_jobs and not failed_jobs:
            return await self.db.list_capability_gaps()

        specs: list[CapabilityGapSpec] = []
        if self.llm.is_configured:
            evidence = {
                "scrape_failures": failures[:20],
                "manual_action_jobs": [
                    {"platform": j.platform, "url": j.url, "reason": j.result_notes} for j in manual_jobs
                ],
                "failed_jobs": [
                    {"platform": j.platform, "url": j.url, "reason": j.result_notes} for j in failed_jobs
                ],
            }
            prompt = (
                "You are an AI systems architect auditing failures of a job-search & auto-apply agent.\n"
                "Analyze the failure evidence below and propose concrete new tools, adapters, or connectors "
                "(e.g., Workday multi-page form adapter, Wellfound GraphQL connector, Naukri OTP pause handler, "
                "Gmail OAuth connector) that would resolve recurring gaps without bypassing CAPTCHAs or access controls.\n\n"
                f"Evidence:\n{json.dumps(evidence, default=str)[:4500]}\n\n"
                "Return JSON `{ \"specs\": [ { \"source_platform\": ..., \"failure_reason\": ..., "
                "\"proposed_tool_name\": ..., \"proposed_capability\": ..., \"implementation_outline\": ..., "
                "\"priority\": \"high|medium|low\" } ] }`."
            )
            try:
                parsed = await self.llm.generate_structured(prompt, CapabilityGapLLMList, reasoning=True)
                for item in parsed.specs:
                    platform = item.source_platform or "general"
                    tool_name = item.proposed_tool_name or "custom_connector"
                    gap_id = hashlib.sha256(f"{platform}|{tool_name}".encode()).hexdigest()[:12]
                    spec = CapabilityGapSpec(
                        gap_id=gap_id,
                        source_platform=platform,
                        failure_reason=item.failure_reason,
                        proposed_tool_name=tool_name,
                        proposed_capability=item.proposed_capability,
                        implementation_outline=item.implementation_outline,
                        priority=item.priority or "medium",
                    )
                    await self.db.upsert_capability_gap(spec)
                    specs.append(spec)
            except Exception as exc:
                logger.warning("Gemini capability-gap analysis fallback used: %s", exc)

        if not specs:
            # Deterministic grouping fallback
            by_platform: dict[str, list[str]] = {}
            for f in failures:
                by_platform.setdefault(f["platform"], []).append(f["error_message"])
            for j in manual_jobs + failed_jobs:
                by_platform.setdefault(j.platform, []).append(j.result_notes or "Manual action required")

            for platform, reasons in by_platform.items():
                tool_name = f"{platform.replace(':', '_')}_adapter_tool"
                gap_id = hashlib.sha256(f"{platform}|{tool_name}".encode()).hexdigest()[:12]
                spec = CapabilityGapSpec(
                    gap_id=gap_id,
                    source_platform=platform,
                    failure_reason="; ".join(sorted(set(reasons)))[:300],
                    proposed_tool_name=tool_name,
                    proposed_capability=f"Dedicated resilient scraping/application connector for {platform}",
                    implementation_outline=(
                        f"Add structured parser & multi-step form field map for {platform}; "
                        "surface clear human-in-the-loop prompt on login/CAPTCHA."
                    ),
                    priority="high" if len(reasons) >= 3 else "medium",
                    occurrences=len(reasons),
                )
                await self.db.upsert_capability_gap(spec)
                specs.append(spec)

        all_gaps = await self.db.list_capability_gaps()
        export_path = self.settings.user_data_path / "data" / "capability_gaps.json"
        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_path.write_text(
            json.dumps([g.model_dump(mode="json") for g in all_gaps], indent=2),
            encoding="utf-8",
        )
        return all_gaps
