# Changelog

All notable changes to **Rolvez** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **First-Time Setup Wizard & Preflight (`rolvez init`, `rolvez doctor`, `src/job_agent/setup_wizard.py`)**: Interactive workspace scaffolding, SQLite/PostgreSQL selection, AI resume auto-fill, configuration review/edit loop, optional `.env` preview, `--provider`/`--model`/`--db` CLI flags, and Ollama/Gemini/DB health checks.
- **Local LLM Support via Ollama (`src/job_agent/llm.py`, `dashboard/index.html`)**: Added `LLM_PROVIDER=ollama` (`qwen2.5:3b` default for 8 GB RAM laptops) with tool-calling `OllamaChatModel`, DuckDuckGo web search fallback, and active provider/model + SQLite status indicators in the dashboard.
- **GitHub Collaboration Templates (`.github/`)**: Added `PULL_REQUEST_TEMPLATE.md` (with concise CLA acceptance checklist), structured `ISSUE_TEMPLATE/` forms (`bug_report.yml`, `feature_request.yml`, `config.yml`), and `CODEOWNERS`.

## [0.1.0] - 2026-12-13

### Added
- **LangGraph Discovery & Chat Orchestration (`src/job_agent/agent/graph.py`, `tool_registry.py`)**:
  - 5-stage scheduled discovery pipeline (`scrape_sources` -> `filter_and_deduplicate` -> `analyze_and_draft` -> `publish_to_sheet_and_telegram` -> `audit_capability_gaps`) running every 30 minutes via `APScheduler`.
  - Interactive ReAct tool-calling agent (`rolvez chat`, `POST /agent/ask`, Dashboard Studio) with 10 registered `@tool` bindings.
- **Multi-Source Job Discovery & Filtering (`tools/search_scrape.py`, `tools/compensation.py`)**:
  - Scrapes LinkedIn, Indeed India, Naukri, Hirist, Wellfound, Greenhouse/Lever/Ashby company watchlists, HTML career pages, `ddgs`, and Gemini Google Search Grounding for last-24-hour openings.
  - Resolves actual hiring company names and filters by configurable role keywords, experience bounds, target cities/remote rules, and INR/USD monthly compensation.
- **Contact Research, Skill-Gap Analysis & Drafting (`tools/contact_research_tool.py`, `draft_tool.py`, `requirement_analyzer.py`)**:
  - Researches public recruiters, engineering leads, and executives, scores JD vs. resume skill gaps, generates role-tailored outreach payloads, and exports recurring capability-gap specs.
- **Two-Way Google Sheets Sync & NL Sheet Editor (`tools/sheets_tool.py`)**:
  - Separates PostgreSQL (`db.py`, async SQLAlchemy 2.0) as system of record from Google Sheets human review (`Confirmed` checkboxes, `Manual Status` dropdown, manual rows, inline cell edits, and natural-language layout edits).
- **Confirmation-Gated Outreach & Telegram Bot (`tools/application_tool.py`, `gmail_tool.py`, `telegram_tool.py`)**:
  - Sends Gmail OAuth 2.0 application emails (or returns `MANUAL_LINK`) strictly after confirmation, with `AUTO_APPLY_ENABLED=false` manual safety default and Telegram `chat_id` authorization enforcement.
- **Resilience, Rate Limiting & Quota Monitoring (`resilience.py`, `llm.py`, `tools/quota_monitor.py`)**:
  - `SlidingWindowRateLimiter` (`12 RPM` / `220K TPM`), midnight Pacific (`America/Los_Angeles`) daily RPD tracking, quota-aware `429 retryDelay` retries, timeouts, rotating logs (`user_data/logs/job_agent.log`), and debounced quota reminders.
- **Command Dashboard & Docker Deployment (`dashboard/index.html`, `main.py`, `Dockerfile`, `docker-compose.yml`)**:
  - 6-view dark FastAPI dashboard with HTTP security headers, Pydantic input validation, log redaction, and full local `.venv` or Docker Compose setup.
- **Portable User Workspace & Governance (`user_data.example/`, `AGENT.md`, `LICENSE`, `CLA.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, `TRADEMARK.md`, `NOTICE`)**:
  - Single git-ignored `user_data/` space with complete `user_data.example/` templates, GNU AGPL-3.0 licensing, CLA preserving contributor copyright, trademark rules, and GitHub Actions CI.
