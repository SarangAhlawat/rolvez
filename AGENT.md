# AGENT.md — Rolvez Context & Engineering Guide

Self-hosted autonomous AI job-search & outreach pipeline (`LangGraph`, `Google Gemini`, `PostgreSQL`, `SQLAlchemy`, `Google Sheets`, `Gmail OAuth`, `Telegram`, `FastAPI`).

## 1. Architecture at a Glance
- **Scheduled Discovery (`JobAgentOrchestrator._build_discovery_graph`)**: `scrape_sources` -> `filter_and_deduplicate` -> `analyze_and_draft` (deterministic pre-score first, then LLM skill-gap + contact research + draft within per-cycle budget) -> `publish_to_sheet_and_telegram` -> `audit_capability_gaps`.
- **Interactive ReAct (`ask_interactive_agent`)**: `agent` <-> `tools` (`ToolNode`) binding 10 `@tool` functions (`search_jobs_tool`, `research_company_contacts_tool`, `list_jobs_in_sheet_tool`, `sync_db_to_sheet_tool`, `edit_google_sheet_tool`, `poll_sheet_confirmations_tool`, `send_telegram_notification_tool`, `apply_to_confirmed_job_tool`, `analyze_new_tool_requirements_tool`, `analyze_skill_gap_tool`).
- **Persistence Split**: **PostgreSQL** (`db.py`) is the system of record; **Google Sheets** (`sheets_tool.py`) is the human review table synced two-way.

## 2. Progressive File Map (Open Only What You Need)
| Path | Load When Editing |
| :--- | :--- |
| `src/job_agent/config.py` | Env settings, quota caps, or `user_data/` vs `user_data.example/` resolution |
| `src/job_agent/models.py` | `JobRecord`, `DraftApplication`, status enums, `compute_job_id` |
| `src/job_agent/db.py` | Async SQLAlchemy tables (`jobs`, `scrape_failures`, `capability_gaps`, `api_usage_daily`) |
| `src/job_agent/resilience.py` & `llm.py` | `SlidingWindowRateLimiter`, quota-aware `429` retries, timeouts, Gemini & Ollama clients |
| `src/job_agent/tools/search_scrape.py` & `compensation.py` | Portal/ATS scrapers, company resolver, 24h/role/exp/location/INR-USD filters |
| `src/job_agent/tools/{contact_research_tool,draft_tool,requirement_analyzer}.py` | Hiring contact lookup, role-tailored drafts, JD skill & tool capability gap specs |
| `src/job_agent/tools/{sheets_tool,telegram_tool,gmail_tool,application_tool,quota_monitor}.py` | Two-way Sheet sync + NL editor, Telegram bot, Gmail OAuth, gated applier, reminders |
| `src/job_agent/agent/{graph.py,tool_registry.py}` | LangGraph workflows, cycle budgets, `@tool` bindings |
| `src/job_agent/{main.py,cli.py,setup_wizard.py}` & `dashboard/index.html` | FastAPI endpoints, APScheduler, Typer CLI (`init`/`doctor`), 6-view UI |
| `user_data.example/` & `tests/` | Template schemas (fallback when `user_data/` absent) & 40 `pytest` tests |

## 3. Hard Invariants
1. **Confirmation Gate:** Never send emails or apply unless `job.confirmed` is true (with `REQUIRE_EXPLICIT_CONFIRMATION=true`) and `AUTO_APPLY_ENABLED=true` (`false` by default).
2. **Privacy Isolation:** Never hardcode personal data, cities, resumes, keys, or prompts in `src/`/`tests/`; never read, log, or commit `.env` or `user_data/`.
3. **Excluded Scope:** Browser automation / Playwright portal submission is excluded from this public repo ([CONTRIBUTING.md](CONTRIBUTING.md)).
4. **Quota & Timeout Safety:** Wrap outbound calls in `run_with_retry_and_timeout`; honor server `retryDelay` on RPM `429`s and abort retries immediately on daily `RPD` exhaustion (`America/Los_Angeles` reset).
5. **Security Guards:** Keep Telegram `chat_id` verification, Sheet formula escaping (`=`, `+`, `-`, `@`), FastAPI Pydantic/path bounds, security headers, and `data-*` XSS-safe DOM bindings intact.

## 4. Verification Commands
```bash
.venv/bin/python -m compileall -q src tests
.venv/bin/pytest -q
USER_DATA_DIR=/tmp/job_agent_fresh_check .venv/bin/pytest -q
docker compose --env-file .env.example config -q
```
