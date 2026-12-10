# AGENT.md — Architecture & Agent Engineering Guide

Guide for contributors and AI coding agents working on **JobSR**.

---

## 1. Agent Architecture (`src/job_agent/agent/graph.py`)

`JobAgentOrchestrator` coordinates two LangGraph workflows backed by `GeminiClient` (`src/job_agent/llm.py`), `JobDatabase` (`src/job_agent/db.py`), and `QuotaMonitor` (`src/job_agent/tools/quota_monitor.py`):

### A. Scheduled Discovery Pipeline (`DiscoveryState`)
Runs on a configurable interval (`SEARCH_INTERVAL_MINUTES=30`) via `APScheduler`, or on demand (`job-agent search-once`, Telegram `/search_now`, or Dashboard **Run Search Now**):

```text
scrape_sources ──▶ filter_and_deduplicate ──▶ analyze_and_draft ──▶ publish_to_sheet_and_telegram ──▶ audit_capability_gaps ──▶ END
```

1. **`scrape_sources`**: Runs enabled connectors concurrently in `MultiSourceJobScraper.search_all()` (`company_watchlist` ATS APIs + HTML pages, `linkedin`, `indeed`, `naukri`, `hirist`, `wellfound`, and `web_discovery` via `ddgs` + Gemini Google Search Grounding). Resolves actual hiring company names rather than job-board wrappers.
2. **`filter_and_deduplicate`**: Computes deterministic `job_id = sha256(company|title|url)[:14]`, drops previously stored/seen jobs, rejects `/go/v1/` cloaked links, and applies configurable 24h recency, role, experience bounds, location/remote rules, and INR/USD monthly compensation thresholds (`src/job_agent/tools/compensation.py`).
3. **`analyze_and_draft`**:
   - First scores every filtered job **deterministically** (zero LLM calls) so the highest-fit opportunities are prioritized first.
   - Enriches up to `MAX_LLM_ENRICHMENTS_PER_CYCLE` (default `3`) jobs within `MAX_LLM_CALLS_PER_CYCLE` (default `10`) using `ToolRequirementAnalyzer.analyze_skill_gap`, `ContactResearchTool.research_for_job`, and `ApplicationDraftTool.draft_for_job`.
   - Falls back cleanly to deterministic scoring/templated drafts if the daily Gemini budget is exhausted or `GEMINI_API_KEY` is unset.
4. **`publish_to_sheet_and_telegram`**: Upserts enriched `JobRecord` entries into PostgreSQL, appends rows to Google Sheets, and sends inline approval cards (`View`, `Confirm`, `Skip`, `Regenerate`) to Telegram.
5. **`audit_capability_gaps`**: Audits recent `scrape_failures` and manual-action bottlenecks via `ToolRequirementAnalyzer.analyze_agent_capability_gaps()` and exports specs to `user_data/data/capability_gaps.json`.

### B. Interactive ReAct Agent (`ChatAgentState`)
Powers `job-agent chat "..."`, `POST /agent/ask`, and the Dashboard **Agent Studio**:

```text
agent (Gemini + bound tools) ◀──▶ tools (ToolNode) ──▶ END
```

Uses `build_langchain_tools(self.toolbox)` with `SlidingWindowRateLimiter`, per-request timeouts (`LLM_TIMEOUT_SECONDS`), and daily budget checks (`QuotaMonitor`).

---

## 2. Registered Agent Tools (`src/job_agent/agent/tool_registry.py`)

| Tool Name | Underlying Module | Responsibility |
| :--- | :--- | :--- |
| `search_jobs_tool` | `tools/search_scrape.py` | Multi-platform, ATS watchlist, and web-search job discovery |
| `research_company_contacts_tool` | `tools/contact_research_tool.py` | Finds public recruiters, leads, and executives for tailored outreach |
| `list_jobs_in_sheet_tool` | `tools/sheets_tool.py` | Appends pending/tracked jobs to Google Sheets |
| `sync_db_to_sheet_tool` | `tools/sheets_tool.py` | Full sync from PostgreSQL into Google Sheets |
| `edit_google_sheet_tool` | `tools/sheets_tool.py` | Natural-language Sheet column/cell/highlight editor (`user_data/sheet_layout.yaml`) |
| `poll_sheet_confirmations_tool` | `tools/sheets_tool.py` | Two-way Sheet ⇄ DB sync (`Confirmed`, `Manual Status`, inline edits, manual rows) |
| `send_telegram_notification_tool` | `tools/telegram_tool.py` | Sends interactive Telegram approval card for a tracked `job_id` |
| `apply_to_confirmed_job_tool` | `tools/application_tool.py` | Confirmation-gated executor (Gmail OAuth API or `MANUAL_LINK` fallback) |
| `analyze_new_tool_requirements_tool` | `tools/requirement_analyzer.py` | Turns repeated scrape/apply failures into capability-gap specs |
| `analyze_skill_gap_tool` | `tools/requirement_analyzer.py` | Compares a tracked `job_id` JD against the candidate resume & profile |

---

## 3. Core Engineering Invariants

1. **Human-in-the-Loop Safety Gate**:
   - `apply_to_confirmed_job_tool` and `JobApplicationTool.apply()` must **never** send emails or apply unless `job.confirmed` is explicitly true (when `REQUIRE_EXPLICIT_CONFIRMATION=true`) and `AUTO_APPLY_ENABLED=true`.
   - `AUTO_APPLY_ENABLED` defaults to `false` so drafts are always prepared for manual review first.
2. **Strict `user_data/` Isolation**:
   - Never hardcode personal names, resumes, emails, API keys, cities, experience ranges, or company lists inside `src/` or `tests/`.
   - All user configuration, resumes, credentials, logs, runtime JSON exports, and Sheet layouts belong inside `user_data/` (resolved via `Settings` and `load_yaml_config` in `src/job_agent/config.py`), with reusable templates in `user_data.example/`.
   - Never read, print, or commit `.env` or `user_data/`.
3. **Excluded Scope (Browser Automation)**:
   - Automated browser/Playwright portal form-filling is excluded from this public repository (see `CONTRIBUTING.md`). Do not add `playwright` dependencies or browser-bypass modules to `src/`.
4. **Quota & Resilience Discipline (`src/job_agent/resilience.py`)**:
   - All outbound HTTP/LLM calls should go through `run_with_retry_and_timeout(...)` with explicit timeouts.
   - Gemini rate limits (`15 RPM`, `250K TPM`, `500 RPD` free tier resetting at midnight `America/Los_Angeles`) are protected by `SlidingWindowRateLimiter`; RPM `429` errors honor server `retryDelay` and re-acquire limiter slots, while daily `RPD` exhaustion aborts retries immediately to avoid wasted quota.
5. **PostgreSQL vs. Google Sheets Split**:
   - PostgreSQL (`src/job_agent/db.py`) is the single system of record (`jobs`, `scrape_failures`, `capability_gaps`, `api_usage_daily`). Google Sheets is the interactive human review interface synchronized two-way.

---

## 4. Verification Commands

Run these checks before opening any Pull Request:

```bash
# 1. Bytecode syntax check
.venv/bin/python -m compileall -q src tests

# 2. Full unit & integration suite (local + simulated fresh clone without user_data/)
.venv/bin/pytest -v
USER_DATA_DIR=/tmp/job_agent_fresh_check .venv/bin/pytest -v

# 3. Validate Docker Compose configuration against .env.example
docker compose --env-file .env.example config -q
```
