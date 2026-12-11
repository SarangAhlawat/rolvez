# JobSR — Autonomous AI Job Search & Outreach Agent

Self-hosted LangGraph + Google Gemini pipeline for 24h job discovery, recruiter research, role-specific drafting, two-way Google Sheets sync, Telegram approvals, and FastAPI monitoring.

## Architecture

```mermaid
flowchart LR
    S["APScheduler (30m Discovery / 60s Poll)"] --> G["LangGraph StateGraph"]
    G --> SCR["Multi-Source Scrapers & Watchlists"]
    SCR --> FLT["24h, Role, Experience, Location & INR/USD Filters"]
    FLT --> GAP["Skill Gap & Contact Research (Gemini)"]
    GAP --> DRF["Role-Specific Draft Generator"]
    DRF --> DB[("PostgreSQL + SQLAlchemy")]
    DRF <--> GS["Google Sheets Tracker (2-Way Sync)"]
    DRF --> TG["Telegram Inline Approval Cards"]
    DB <--> UI["FastAPI + Web Dashboard (:8080)"]
```

## Tech Stack
- **Orchestration & LLM:** `LangGraph`, `langchain-google-genai`, `google-genai` (`gemini-3.5-flash-lite`)
- **Backend & DB:** `FastAPI`, `Uvicorn`, `APScheduler`, `PostgreSQL 16`, `SQLAlchemy 2.0`
- **Integrations:** `gspread`, `google-api-python-client`, `python-telegram-bot`, `httpx`, `ddgs`

## CLI, REST API & Telegram
- **CLI:** `.venv/bin/job-agent init-sheet | sync-sheet | auth-gmail | search-once | analyze-gaps | chat | run`
- **Dashboard (`http://127.0.0.1:8080/`):** `GET /`, `/health`, `/jobs`, `/scheduler`, `/tools`, `/logs`, `/quota`, `POST /sheet/edit`, `POST /agent/ask`
- **Telegram:** `/start`, `/help`, `/status`, `/pending`, `/search_now`, `/poll_now`, `/timer`, `/gaps`, `/quota`
- **Tests:** `.venv/bin/pytest -v`

## Docker Deployment (`Dockerfile` + `docker-compose.yml`)
```bash
docker compose up -d --build
docker compose exec job-agent job-agent init-sheet
docker compose logs -f job-agent
```

## Governance & Documentation
- [AGENT.md](AGENT.md) • [LICENSE](LICENSE) (`AGPL-3.0`) • [NOTICE](NOTICE) • [CLA.md](CLA.md)
- [CONTRIBUTING.md](CONTRIBUTING.md) • [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) • [SECURITY.md](SECURITY.md) • [TRADEMARK.md](TRADEMARK.md)
