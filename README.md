# JobSR — Autonomous AI Job Search & Outreach Agent

Self-hosted job search pipeline powered by **Google Gemini**, **LangGraph**, **PostgreSQL**, **Google Sheets**, **Gmail API**, and **Telegram**.

## Features Implemented
- Multi-portal & company watchlist scrapers with 24-hour recency, entity resolution, and INR/USD filtering
- PDF resume parsing, recruiter/lead contact research, and role-specific draft generation
- Two-way PostgreSQL <-> Google Sheets sync, Gmail OAuth sender, and Telegram approval bot (`AUTO_APPLY_ENABLED=false` by default)

## Setup
```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp .env.example .env
cp -r user_data.example user_data
.venv/bin/pytest -v
```

## CLI Commands & Background Execution
```bash
.venv/bin/job-agent init-sheet
.venv/bin/job-agent auth-gmail
.venv/bin/job-agent search-once
.venv/bin/job-agent run
```

Run persistently in background with `tmux`:
```bash
tmux new -s job-agent
.venv/bin/job-agent run
```
