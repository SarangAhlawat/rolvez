# Copyright (C) 2026 Sarang Ahlawat
# SPDX-License-Identifier: AGPL-3.0-or-later
"""LangGraph StateGraph pipeline + interactive tool-calling agent for job discovery & application."""

from __future__ import annotations

import logging
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from job_agent.agent.tool_registry import AgentToolbox, build_langchain_tools
from job_agent.config import Settings, get_settings, load_yaml_config
from job_agent.db import JobDatabase
from job_agent.llm import GeminiClient
from job_agent.models import (
    ApplicationOutcome,
    ApplicationStatus,
    CapabilityGapSpec,
    CompensationSummary,
    DraftApplication,
    JobRecord,
    JobType,
    RawJobPosting,
    SkillGapAnalysis,
    compute_job_id,
)
from job_agent.resilience import run_with_retry_and_timeout
from job_agent.tools.application_tool import JobApplicationTool
from job_agent.tools.compensation import filter_raw_job
from job_agent.tools.contact_research_tool import ContactResearchTool
from job_agent.tools.draft_tool import ApplicationDraftTool
from job_agent.tools.gmail_tool import GmailCloudTool
from job_agent.tools.quota_monitor import QuotaMonitor
from job_agent.tools.requirement_analyzer import ToolRequirementAnalyzer
from job_agent.tools.resume_tool import load_candidate_context
from job_agent.tools.search_scrape import MultiSourceJobScraper
from job_agent.tools.sheets_tool import GoogleSheetsTool
from job_agent.tools.telegram_tool import TelegramTool

logger = logging.getLogger(__name__)


class DiscoveryState(TypedDict):
    """State passed through the LangGraph 30-minute discovery & notification pipeline."""

    platforms: list[str] | None
    raw_jobs: list[RawJobPosting]
    filtered_items: list[tuple[RawJobPosting, Any, Any]]
    enriched_jobs: list[JobRecord]
    sheet_rows_added: int
    telegram_sent: int
    capability_gaps: list[CapabilityGapSpec]
    errors: list[str]


class ChatAgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


class JobAgentOrchestrator:
    """Coordinates the LangGraph discovery pipeline, approval syncing, and confirmed applications."""

    def __init__(
        self,
        settings: Settings | None = None,
        db: JobDatabase | None = None,
        llm: GeminiClient | None = None,
        scraper: MultiSourceJobScraper | None = None,
        sheets: GoogleSheetsTool | None = None,
        telegram: TelegramTool | None = None,
        gmail: GmailCloudTool | None = None,
        applier: JobApplicationTool | None = None,
        analyzer: ToolRequirementAnalyzer | None = None,
        drafter: ApplicationDraftTool | None = None,
        contact_research: ContactResearchTool | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.db = db or JobDatabase(self.settings.database_url)
        self.telegram = telegram or TelegramTool(self.db, self.settings)
        self.quota_monitor = QuotaMonitor(self.db, self.settings, notify_fn=self.telegram.send_text)
        self.llm = llm or GeminiClient(self.settings, quota_monitor=self.quota_monitor)
        self.quota_monitor.gemini_limiter = self.llm.rate_limiter
        self.scraper = scraper or MultiSourceJobScraper(self.db, self.settings, self.llm)
        self.sheets = sheets or GoogleSheetsTool(self.settings, quota_monitor=self.quota_monitor)
        self.gmail = gmail or GmailCloudTool(self.settings, quota_monitor=self.quota_monitor)
        self.applier = applier or JobApplicationTool(self.db, self.settings, self.gmail)
        self.analyzer = analyzer or ToolRequirementAnalyzer(self.db, self.llm)
        self.drafter = drafter or ApplicationDraftTool(self.llm)
        self.contact_research = contact_research or ContactResearchTool(self.llm)
        self._last_audited_failure_id: int = 0

        self.toolbox = AgentToolbox(
            settings=self.settings,
            db=self.db,
            llm=self.llm,
            scraper=self.scraper,
            sheets=self.sheets,
            telegram=self.telegram,
            applier=self.applier,
            analyzer=self.analyzer,
            contact_research=self.contact_research,
        )

        # Wire Telegram interactive callbacks
        self.telegram.on_confirm_callback = self.handle_telegram_confirm
        self.telegram.on_skip_callback = self.handle_telegram_skip
        self.telegram.on_regen_callback = self.handle_telegram_regen
        self.telegram.on_search_now_callback = self.run_discovery_summary
        self.telegram.on_gaps_callback = self.run_gap_report_text
        self.telegram.on_quota_callback = self.run_quota_report_text

        self._discovery_graph = self._build_discovery_graph()

    def _build_discovery_graph(self):
        graph = StateGraph(DiscoveryState)
        graph.add_node("scrape_sources", self._node_scrape_sources)
        graph.add_node("filter_and_deduplicate", self._node_filter_and_dedup)
        graph.add_node("analyze_and_draft", self._node_analyze_and_draft)
        graph.add_node("publish_to_sheet_and_telegram", self._node_publish)
        graph.add_node("audit_capability_gaps", self._node_audit_gaps)

        graph.set_entry_point("scrape_sources")
        graph.add_edge("scrape_sources", "filter_and_deduplicate")
        graph.add_edge("filter_and_deduplicate", "analyze_and_draft")
        graph.add_edge("analyze_and_draft", "publish_to_sheet_and_telegram")
        graph.add_edge("publish_to_sheet_and_telegram", "audit_capability_gaps")
        graph.add_edge("audit_capability_gaps", END)
        return graph.compile()

    async def _node_scrape_sources(self, state: DiscoveryState) -> dict[str, Any]:
        raw = await self.scraper.search_all(platforms=state.get("platforms"))
        return {"raw_jobs": raw}

    async def _node_filter_and_dedup(self, state: DiscoveryState) -> dict[str, Any]:
        prefs = load_yaml_config("search_preferences.yaml")
        existing_ids = await self.db.get_existing_job_ids()
        seen_this_run: set[str] = set()
        filtered: list[tuple[RawJobPosting, Any, Any]] = []

        for raw in state.get("raw_jobs", []):
            job_id = compute_job_id(raw.company, raw.title, raw.url)
            if job_id in existing_ids or job_id in seen_this_run:
                continue
            ok, job_type, comp, _reason = filter_raw_job(
                raw, usd_to_inr=self.settings.usd_to_inr_rate, prefs=prefs
            )
            if ok:
                seen_this_run.add(job_id)
                filtered.append((raw, job_type, comp))

        return {"filtered_items": filtered}

    async def _node_analyze_and_draft(self, state: DiscoveryState) -> dict[str, Any]:
        ctx = load_candidate_context()
        enriched: list[JobRecord] = []
        llm_jobs_used = 0
        llm_calls_budget = max(0, self.settings.max_llm_calls_per_cycle)
        max_llm_jobs = max(0, self.settings.max_llm_enrichments_per_cycle)
        daily_exhausted = await self.quota_monitor.is_daily_budget_exhausted("gemini")

        # Pre-score deterministically and rank top candidates so LLM budget enriches the best roles first
        no_llm = GeminiClient(Settings(GEMINI_API_KEY=""))
        scored_items: list[tuple[int, RawJobPosting, Any, Any]] = []
        orig_llm_analyzer = self.analyzer.llm
        try:
            self.analyzer.llm = no_llm
            for raw, job_type, comp in state.get("filtered_items", []):
                pre_gap = await self.analyzer.analyze_skill_gap(raw, ctx)
                scored_items.append((pre_gap.match_score, raw, job_type, comp))
        finally:
            self.analyzer.llm = orig_llm_analyzer

        scored_items.sort(key=lambda x: x[0], reverse=True)

        for _pre_score, raw, job_type, comp in scored_items:
            job_id = compute_job_id(raw.company, raw.title, raw.url)
            # Each LLM-enriched job uses up to ~3 Gemini calls (skill_gap + contact_research + draft)
            can_use_llm = (
                (not daily_exhausted)
                and (llm_jobs_used < max_llm_jobs)
                and (llm_calls_budget >= 3)
                and self.llm.is_configured
            )

            if can_use_llm:
                try:
                    skill_gap = await self.analyzer.analyze_skill_gap(raw, ctx)
                    llm_calls_budget -= 1
                    if skill_gap.match_score < self.settings.min_match_score:
                        continue
                    research = await self.contact_research.research_for_job(raw)
                    llm_calls_budget -= 1
                    if research.best_email and not raw.recruiter_email:
                        raw.recruiter_email = research.best_email
                    draft = await self.drafter.draft_for_job(raw, job_type, ctx, research=research)
                    llm_calls_budget -= 1
                    llm_jobs_used += 1
                except Exception as exc:
                    logger.warning("LLM enrichment fallback used for %s: %s", job_id, exc)
                    daily_exhausted = await self.quota_monitor.is_daily_budget_exhausted("gemini")
                    can_use_llm = False

            if not can_use_llm:
                orig_a, orig_d = self.analyzer.llm, self.drafter.llm
                try:
                    self.analyzer.llm = no_llm
                    self.drafter.llm = no_llm
                    skill_gap = await self.analyzer.analyze_skill_gap(raw, ctx)
                    if skill_gap.match_score < self.settings.min_match_score:
                        continue
                    research = None
                    draft = await self.drafter.draft_for_job(raw, job_type, ctx, research=None)
                finally:
                    self.analyzer.llm = orig_a
                    self.drafter.llm = orig_d
            contact = (
                (research.best_contact_summary if research else "")
                or raw.recruiter_name
                or raw.recruiter_email
                or raw.recruiter_linkedin
                or ""
            )
            job = JobRecord(
                job_id=job_id,
                company=raw.company,
                title=raw.title,
                url=raw.url,
                platform=raw.platform,
                location=raw.location,
                job_type=job_type,
                compensation=comp,
                posted_time=raw.posted_time,
                description=raw.description,
                recruiter_contact=contact[:240],
                recruiter_email=raw.recruiter_email,
                skill_gap=skill_gap,
                draft=draft,
                status=ApplicationStatus.PENDING_REVIEW,
                confirmed=False,
            )
            await self.db.upsert_job(job)
            enriched.append(job)

        return {"enriched_jobs": enriched}

    async def _node_publish(self, state: DiscoveryState) -> dict[str, Any]:
        jobs = state.get("enriched_jobs", [])
        rows_added = 0
        tg_sent = 0
        if not jobs:
            return {"sheet_rows_added": 0, "telegram_sent": 0}

        try:
            row_map = await self.sheets.append_jobs(jobs)
            rows_added = len(row_map)
            for j in jobs:
                if j.job_id in row_map:
                    j.sheet_row_index = row_map[j.job_id]
                    await self.db.upsert_job(j)
        except Exception as exc:
            logger.warning("Google Sheet append failed: %s", exc)

        for j in jobs:
            try:
                msg_id = await self.telegram.send_job_for_approval(j)
                if msg_id is not None:
                    j.telegram_message_id = msg_id
                    await self.db.upsert_job(j)
                    tg_sent += 1
            except Exception as exc:
                logger.warning("Telegram notify failed for %s: %s", j.job_id, exc)

        return {"sheet_rows_added": rows_added, "telegram_sent": tg_sent}

    async def _node_audit_gaps(self, state: DiscoveryState) -> dict[str, Any]:
        recent = await self.db.get_recent_failures(limit=1)
        latest_id = recent[0]["id"] if recent else 0
        if latest_id <= self._last_audited_failure_id:
            return {"capability_gaps": await self.db.list_capability_gaps()}
        if await self.quota_monitor.is_daily_budget_exhausted("gemini"):
            return {"capability_gaps": await self.db.list_capability_gaps()}
        gaps = await self.analyzer.analyze_agent_capability_gaps()
        self._last_audited_failure_id = latest_id
        return {"capability_gaps": gaps}

    async def run_discovery_cycle(self, platforms: list[str] | None = None) -> DiscoveryState:
        """Execute one full discovery -> filter -> skill-gap -> draft -> sheet/telegram cycle."""
        await self.db.init()
        initial: DiscoveryState = {
            "platforms": platforms,
            "raw_jobs": [],
            "filtered_items": [],
            "enriched_jobs": [],
            "sheet_rows_added": 0,
            "telegram_sent": 0,
            "capability_gaps": [],
            "errors": [],
        }
        return await self._discovery_graph.ainvoke(initial)

    async def run_discovery_summary(self) -> str:
        res = await self.run_discovery_cycle()
        return (
            f"✅ Search cycle finished:\n"
            f"• Raw scraped: {len(res['raw_jobs'])}\n"
            f"• New matching jobs queued: {len(res['enriched_jobs'])}\n"
            f"• Added to Google Sheet: {res['sheet_rows_added']}\n"
            f"• Telegram cards sent: {res['telegram_sent']}\n"
            f"• Tracked capability gaps: {len(res['capability_gaps'])}"
        )

    async def sync_all_db_to_sheet(self, overwrite_all: bool = False) -> dict[str, int]:
        await self.db.init()
        jobs = await self.db.list_jobs(limit=500)
        return await self.sheets.sync_all_from_db(jobs, overwrite_all=overwrite_all)

    @staticmethod
    def _extract_edited_draft_body(draft_cell: str) -> str | None:
        text = (draft_cell or "").strip()
        if not text:
            return None
        marker = "Message / Cover Note:\n"
        if marker in text:
            after = text.split(marker, 1)[1]
            for stop in ("\n\nForm Answers:", "\n\nAttachment:"):
                if stop in after:
                    after = after.split(stop, 1)[0]
            return after.strip() or None
        if len(text) > 20 and not text.startswith("Channel:"):
            return text
        return None

    async def sync_sheet_to_db(self, decisions: dict[str, Any] | None = None) -> dict[str, int]:
        """Pull all edits, Manual Status entries, and manually added rows from Google Sheet into PostgreSQL."""
        await self.db.init()
        data = decisions if decisions is not None else await self.sheets.poll_sheet_decisions()
        updated_count = 0
        added_count = 0

        for jid, upd in data.get("row_updates", {}).items():
            job = await self.db.get_job(jid)
            if not job:
                continue
            changed = False
            for field in ("company", "title", "url", "location"):
                new_val = (upd.get(field) or "").strip()
                if new_val and getattr(job, field) != new_val:
                    setattr(job, field, new_val)
                    changed = True

            rc = (upd.get("recruiter_contact") or "").strip()
            if rc and job.recruiter_contact != rc:
                job.recruiter_contact = rc[:240]
                if "@" in rc and not job.recruiter_email:
                    job.recruiter_email = rc
                changed = True

            notes = (upd.get("result_notes") or "").strip()
            if notes and job.result_notes != notes:
                job.result_notes = notes
                changed = True

            manual_val = (upd.get("manual_status") or "").strip()
            if manual_val != job.manual_status:
                job.manual_status = manual_val
                if "applied" in manual_val.lower():
                    job.status = ApplicationStatus.APPLIED
                    job.result_notes = f"Marked manually in Sheet: {manual_val}"
                elif manual_val.lower() in ("rejected", "not interested"):
                    job.status = ApplicationStatus.SKIPPED
                    job.result_notes = f"Marked manually in Sheet: {manual_val}"
                elif manual_val:
                    job.result_notes = f"Manual Status: {manual_val}"
                changed = True

            edited_body = self._extract_edited_draft_body(upd.get("draft_payload", ""))
            if edited_body and edited_body != job.draft.cover_note_or_email_body:
                job.draft.cover_note_or_email_body = edited_body
                changed = True

            sheet_status = (upd.get("status") or "").strip()
            if sheet_status and sheet_status != job.status.value:
                try:
                    job.status = ApplicationStatus(sheet_status)
                    changed = True
                except ValueError:
                    pass

            if changed:
                await self.db.upsert_job(job)
                updated_count += 1

        # Backward-compatible handling if caller supplied only `manual_statuses` without `row_updates`
        for jid, manual_val in data.get("manual_statuses", {}).items():
            if jid in data.get("row_updates", {}):
                continue
            job = await self.db.get_job(jid)
            if job and job.manual_status != manual_val:
                job.manual_status = manual_val
                if "applied" in manual_val.lower():
                    job.status = ApplicationStatus.APPLIED
                    job.result_notes = f"Marked manually in Sheet: {manual_val}"
                elif manual_val.lower() in ("rejected", "not interested"):
                    job.status = ApplicationStatus.SKIPPED
                    job.result_notes = f"Marked manually in Sheet: {manual_val}"
                else:
                    job.result_notes = f"Manual Status: {manual_val}"
                await self.db.upsert_job(job)
                updated_count += 1

        for nr in data.get("new_rows", []):
            jid = nr["job_id"]
            if await self.db.job_exists(jid):
                continue
            raw = RawJobPosting(
                company=nr["company"],
                title=nr["title"],
                url=nr["url"],
                platform=nr.get("platform") or "google_sheet_manual",
                location=nr.get("location") or "Unspecified",
                compensation_raw=nr.get("compensation") or "Not Specified",
                posted_time=nr.get("posted_time") or "Manual Entry",
                recruiter_email=nr["recruiter_contact"] if "@" in nr.get("recruiter_contact", "") else "",
            )
            jtype = JobType(nr["job_type"]) if nr.get("job_type") in ("internship", "full_time_fresher") else JobType.UNKNOWN
            draft = await self.drafter.draft_for_job(raw, jtype)
            if nr.get("draft_payload"):
                body = self._extract_edited_draft_body(nr["draft_payload"])
                if body:
                    draft.cover_note_or_email_body = body
            manual_val = nr.get("manual_status", "")
            status = ApplicationStatus.APPLIED if "applied" in manual_val.lower() else ApplicationStatus.PENDING_REVIEW
            job = JobRecord(
                job_id=jid,
                company=raw.company,
                title=raw.title,
                url=raw.url,
                platform=raw.platform,
                location=raw.location,
                job_type=jtype,
                compensation=CompensationSummary(raw_text=raw.compensation_raw),
                posted_time=raw.posted_time,
                recruiter_contact=nr.get("recruiter_contact", ""),
                recruiter_email=raw.recruiter_email,
                skill_gap=SkillGapAnalysis(match_score=70, summary="Added manually in Google Sheet"),
                draft=draft,
                status=status,
                manual_status=manual_val,
                confirmed=bool(nr.get("confirmed")),
                confirmed_via="google_sheet" if nr.get("confirmed") else "",
                result_notes=nr.get("result_notes", ""),
            )
            await self.db.upsert_job(job)
            await self._safe_sync_sheet(job)
            added_count += 1

        return {"updated_from_sheet": updated_count, "added_from_sheet": added_count}

    async def sync_two_way(self, overwrite_all: bool = False) -> dict[str, Any]:
        """Full two-way sync: Sheet -> PostgreSQL first (preserving user edits), then PostgreSQL -> Sheet."""
        s2d = await self.sync_sheet_to_db()
        d2s = await self.sync_all_db_to_sheet(overwrite_all=overwrite_all)
        return {**s2d, **d2s}

    async def poll_and_apply_confirmed(self) -> list[ApplicationOutcome]:
        """Poll Google Sheet -> DB (edits, Manual Status, Confirmed, Skipped, new rows), then process confirmed."""
        await self.db.init()
        try:
            decisions = await self.sheets.poll_sheet_decisions()
            await self.sync_sheet_to_db(decisions=decisions)
            for jid in decisions.get("skipped", []):
                job = await self.db.update_status(jid, ApplicationStatus.SKIPPED, "Skipped via Google Sheet")
                if job:
                    await self._safe_sync_sheet(job)
            for jid in decisions.get("confirmed", []):
                job = await self.db.mark_confirmed(jid, via="google_sheet")
                if job:
                    edited = self._extract_edited_draft_body(decisions.get("edited_drafts", {}).get(jid, ""))
                    if edited:
                        job.draft.cover_note_or_email_body = edited
                        await self.db.upsert_job(job)
        except Exception as exc:
            logger.debug("Sheet poll warning: %s", exc)

        confirmed_jobs = await self.db.list_confirmed_unapplied(limit=self.settings.max_applications_per_cycle)
        outcomes: list[ApplicationOutcome] = []
        for job in confirmed_jobs:
            outcome = await self.applier.apply(job)
            outcomes.append(outcome)
            refreshed = await self.db.get_job(job.job_id)
            if refreshed:
                await self.sheets.sync_job_row(refreshed)
            if outcome.needs_human_action and outcome.screenshot_path:
                await self.telegram.send_photo_alert(
                    outcome.screenshot_path,
                    f"⚠️ Manual action needed for {job.title} @ {job.company}\n"
                    f"Reason: {outcome.message}\nURL: {job.url}",
                )
            else:
                icon = "✅" if outcome.success else "❌"
                await self.telegram.send_text(
                    f"{icon} <b>{job.title}</b> @ {job.company}\n"
                    f"Channel: {outcome.channel_used.value}\n"
                    f"Status: {outcome.status.value}\n"
                    f"Details: {outcome.message}"
                )
        return outcomes

    async def _safe_sync_sheet(self, job: JobRecord) -> None:
        try:
            await self.sheets.sync_job_row(job)
        except Exception as exc:
            logger.warning("Sheet sync warning for %s: %s", job.job_id, exc)

    async def handle_telegram_confirm(self, job_id: str) -> str:
        job = await self.db.mark_confirmed(job_id, via="telegram")
        if not job:
            return f"⚠️ Job {job_id} not found."
        await self._safe_sync_sheet(job)
        outcome = await self.applier.apply(job)
        refreshed = await self.db.get_job(job_id)
        if refreshed:
            await self._safe_sync_sheet(refreshed)
        if outcome.needs_human_action and outcome.screenshot_path:
            await self.telegram.send_photo_alert(
                outcome.screenshot_path,
                f"⚠️ Needs manual action for {job.title} @ {job.company}: {outcome.message}\n{job.url}",
            )
        return f"{'✅' if outcome.success else '⚠️'} {job.title} @ {job.company}: {outcome.status.value} — {outcome.message}"

    async def handle_telegram_skip(self, job_id: str) -> str:
        job = await self.db.update_status(job_id, ApplicationStatus.SKIPPED, "Skipped via Telegram")
        if not job:
            return f"⚠️ Job {job_id} not found."
        await self._safe_sync_sheet(job)
        return f"⏭️ Skipped {job.title} @ {job.company}."

    async def handle_telegram_regen(self, job_id: str) -> JobRecord | None:
        job = await self.db.get_job(job_id)
        if not job:
            return None
        raw = RawJobPosting(
            company=job.company,
            title=job.title,
            url=job.url,
            platform=job.platform,
            location=job.location,
            job_type=job.job_type,
            description=job.description,
            recruiter_email=job.recruiter_email,
        )
        research = await self.contact_research.research_for_job(raw)
        if research.best_email and not raw.recruiter_email:
            raw.recruiter_email = research.best_email
            job.recruiter_email = research.best_email
        if research.best_contact_summary:
            job.recruiter_contact = research.best_contact_summary[:240]
        job.draft = await self.drafter.draft_for_job(raw, job.job_type, research=research)
        await self.db.upsert_job(job)
        await self._safe_sync_sheet(job)
        return job

    async def run_gap_report_text(self) -> str:
        specs = await self.analyzer.analyze_agent_capability_gaps()
        if not specs:
            return "No agent capability gaps recorded yet."
        lines = ["🛠️ <b>New Tool / Connector Requirement Analysis:</b>"]
        for s in specs[:10]:
            lines.append(
                f"• <b>{s.proposed_tool_name}</b> [{s.priority}] ({s.source_platform}, {s.occurrences}x): "
                f"{s.proposed_capability} — <i>{s.failure_reason[:120]}</i>"
            )
        return "\n".join(lines)

    async def run_quota_report_text(self) -> str:
        summary = await self.quota_monitor.get_status_summary()
        lines = [f"📈 <b>API Quota & Rate-Limit Status ({summary['date']}):</b>"]
        for p in summary["providers"]:
            icon = "🚨" if p["status"] == "rate_limited" else ("⚠️" if p["status"] == "warning" else "✅")
            lines.append(
                f"{icon} <b>{p['provider'].upper()}</b>: {p['calls_count']} / {p['soft_limit']} "
                f"({p['usage_percent']}%) | 429/Quota errors: {p['rate_limit_hits']}"
            )
        return "\n".join(lines)

    async def ask_interactive_agent(self, user_instruction: str) -> str:
        """Run a Gemini LangGraph tool-calling agent turn with all tools bound."""
        tools = build_langchain_tools(self.toolbox)
        llm_with_tools = self.llm.get_langchain_llm().bind_tools(tools)
        tool_node = ToolNode(tools)

        async def call_model(state: ChatAgentState) -> dict[str, Any]:
            if self.llm.is_ollama:
                resp = await llm_with_tools.ainvoke(state["messages"])
                return {"messages": [resp]}
            est = self.llm.estimate_tokens(str(state["messages"][-1].content))
            resp = await run_with_retry_and_timeout(
                lambda: llm_with_tools.ainvoke(state["messages"]),
                timeout_seconds=self.settings.llm_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name="langgraph.chat_model",
                rate_limiter=self.llm.rate_limiter,
                estimated_tokens=est,
                budget_check=lambda: self.quota_monitor.is_daily_budget_exhausted("gemini"),
            )
            await self.quota_monitor.record_call("gemini")
            return {"messages": [resp]}

        def should_continue(state: ChatAgentState) -> str:
            last = state["messages"][-1]
            if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
                return "tools"
            return END

        g = StateGraph(ChatAgentState)
        g.add_node("agent", call_model)
        g.add_node("tools", tool_node)
        g.set_entry_point("agent")
        g.add_conditional_edges("agent", should_continue, {"tools": "tools", END: END})
        g.add_edge("tools", "agent")
        app = g.compile()

        profile = load_yaml_config("candidate_profile.yaml")
        cand_name = profile.get("name", "the candidate")
        prompts_cfg = load_yaml_config("prompts.yaml")
        sys_tmpl = prompts_cfg.get(
            "agent_system_prompt",
            "You are {candidate_name}'s AI Job Search & Application Agent. "
            "Never apply to any job unless it is confirmed by the user.",
        )
        sys_msg = SystemMessage(content=sys_tmpl.format(candidate_name=cand_name))
        out = await app.ainvoke({"messages": [sys_msg, HumanMessage(content=user_instruction)]})
        content = out["messages"][-1].content
        if isinstance(content, list):
            parts = [p.get("text", str(p)) if isinstance(p, dict) else str(p) for p in content]
            return "\n".join(parts).strip()
        return str(content)
