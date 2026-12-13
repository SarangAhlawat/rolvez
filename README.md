# JobSR — Autonomous AI Job Search & Outreach Agent

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/Orchestration-LangGraph-1C3C3C)
![Gemini](https://img.shields.io/badge/LLM-Google%20Gemini-4285F4?logo=google&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/Database-PostgreSQL%20%2B%20SQLAlchemy-336791?logo=postgresql&logoColor=white)
![FastAPI](https://img.shields.io/badge/API%20%26%20UI-FastAPI-009688?logo=fastapi&logoColor=white)
![Docker](https://img.shields.io/badge/Deploy-Docker%20Compose-2496ED?logo=docker&logoColor=white)
![License](https://img.shields.io/badge/License-AGPL--3.0-blue)

**JobSR** is an open-source, self-hosted agentic AI pipeline created by **[Sarang Ahlawat](https://sarangahlawat.com)** that continuously discovers fresh job and internship openings (last 24 hours), scores role fit and skill gaps against your resume, researches recruiters and hiring leads, drafts tailored outreach payloads, and puts every opportunity in your hands across **Google Sheets**, **Telegram**, and a live **FastAPI Command Dashboard** — **never sending anything without your explicit approval.**

---

## Who It's For

- **Job Seekers, Students & Early-Career Engineers:** Stop spending hours refreshing five portals and rewriting cold emails. Customize `user_data/` once with your resume, target roles, locations, experience bounds, and compensation rules, then review pre-scored, ready-to-send leads from one dashboard or Telegram.
- **Engineers & Hiring Managers Reviewing This Repo:** Showcases production-oriented agentic engineering — deterministic deduplication and pre-scoring before LLM calls, Gemini free-tier `RPM` / `TPM` / `RPD` pacing with midnight Pacific quota resets, two-way PostgreSQL ⇄ Google Sheets synchronization, async SQLAlchemy 2.0 ORM, and a clean local + Docker runtime.
- **Open-Source Contributors:** Built cleanly around a portable `user_data/` workspace, typed LangGraph tools, and a 31-test automated suite (`pytest`), ready to extend with new job boards, outreach channels, or analytics.

---

## What It Does & How It Works

Every 30 minutes (configurable), `JobAgentOrchestrator` runs a 5-stage **LangGraph `StateGraph`**:

1. **Discover:** Scrapes **LinkedIn**, **Indeed India**, **Naukri**, **Hirist**, **Wellfound**, **Greenhouse / Lever / Ashby** startup boards, custom company career pages (`user_data/companies.yaml`), and web search (`ddgs` + Gemini Search Grounding) — resolving actual hiring companies instead of aggregator names.
2. **Filter & Deduplicate:** Rejects stale postings (>24h), cloaked URLs, mismatches against your configured experience range/locations/INR-USD compensation, and duplicates already stored in PostgreSQL.
3. **Score, Research & Draft:** Pre-scores candidates deterministically first so Gemini budget enriches top matches — producing skill-gap feedback, public recruiter/lead/founder contacts, and role-specific email or portal drafts.
4. **Sync Two-Way for Human Review:** Stores the system of record in **PostgreSQL**, syncs rows to **Google Sheets** (`Confirmed` checkboxes, `Manual Status` dropdown, custom NL columns) and **Telegram** inline cards, and serves a live **Command Dashboard** at `http://127.0.0.1:8080/`.
5. **Apply Safely (Confirmation-Gated):** Never sends an email unless explicitly confirmed via Google Sheet, Telegram, or Dashboard. Automated applying (`AUTO_APPLY_ENABLED=false`) stays on hold by default so you review every draft first or authorize Gmail OAuth sends selectively.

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
    DB --> QM["API Quota Monitor & Reminders"]
    GS & TG & UI -->|Explicit Confirmation| APP["Confirmation-Gated Applier (Gmail API / Manual Link)"]
```

---

## Key Engineering Highlights

- **Zero Hardcoded Personal Data (`user_data/`):** Every personal resume, target role, experience bound (`min_experience_years`, `max_low_experience_years`, `max_experience_years`, `min_single_exp_reject`), city/remote preference, prompt template, credential, log file, and runtime export lives inside git-ignored `user_data/` (with ready-to-copy templates in `user_data.example/`).
- **Gemini Free-Tier Quota Engineering:** Uses `SlidingWindowRateLimiter` (`12 RPM` / `220K TPM` guardrails for the `15 RPM` / `250K TPM` / `500 RPD` tier), tracks daily `RPD` resets at **midnight Pacific Time** (`America/Los_Angeles`), caps per-cycle LLM usage (`MAX_LLM_ENRICHMENTS_PER_CYCLE=3`, `MAX_LLM_CALLS_PER_CYCLE=10`), retries RPM `429`s after server `retryDelay`, aborts immediately on daily RPD exhaustion, and sends debounced Telegram/Dashboard quota alerts.
- **Two-Way Google Sheets ⇄ PostgreSQL & NL Sheet Editor:** PostgreSQL guarantees deduplication, audit logs, and quota state; Google Sheets serves as the human review surface (supporting manual rows, inline cell edits, `Manual Status` updates, and natural-language layout edits via `POST /sheet/edit`).
- **Self-Diagnosing Tool Gap Analyzer:** Logs recurring scraping/application errors and generates structured `CapabilityGapSpec` proposals (`user_data/data/capability_gaps.json` + Dashboard view).
- **Command Dashboard (`http://127.0.0.1:8080/`):** Zero-build dark UI with 6 views (**Pipeline**, **Routines & Quotas**, **Agent & Sheet Studio**, **Tool Gaps & Failures**, **Tools & Usage**, and **Live Logs**), routine countdowns, and a one-click **Copy Draft** drawer.

---

## Tech Stack

| Layer | Technologies |
| :--- | :--- |
| **LLM & Orchestration** | `google-genai` (`gemini-3.5-flash-lite`), `langgraph`, `langchain-core`, `langchain-google-genai` |
| **Backend & Scheduling** | `FastAPI`, `Uvicorn`, `APScheduler`, `Typer`, `Pydantic v2` |
| **Database & ORM** | `PostgreSQL 16`, `SQLAlchemy 2.0 (asyncio)`, `asyncpg` |
| **HTTP & Scraping** | `httpx`, `BeautifulSoup4`, `lxml`, `ddgs` |
| **Cloud & Messaging** | `Google Sheets API (gspread)`, `Google Cloud Gmail API (OAuth 2.0)`, `python-telegram-bot` |
| **Reliability & Testing** | `tenacity`, `asyncio.wait_for`, `RotatingFileHandler`, `pytest` (`pytest-asyncio`), `Docker` |

---

## Quick Start

### 1. Clone & Create Your Private `user_data/` Space

```bash
git clone https://github.com/SarangAhlawat/job-sr.git && cd job-sr
cp .env.example .env
cp -r user_data.example user_data
# Add user_data/resume.pdf, credentials JSONs, and customize user_data/*.yaml
```

*(See [user_data.example/README.md](user_data.example/README.md) for every customizable file and folder.)*

### 2. Run Locally (`.venv`) OR with Docker Compose

#### Option A: Local Python (`.venv`)
```bash
python3 -m venv .venv   # or: uv venv --python /usr/bin/python3.12 .venv
.venv/bin/pip install -e ".[dev]"

# Start PostgreSQL (local service OR Postgres-only container)
docker compose up -d postgres
# (If port 5432 is busy locally: POSTGRES_PORT=5433 docker compose up -d postgres)

.venv/bin/job-agent init-sheet
.venv/bin/job-agent run
```

#### Option B: Full Docker Stack (`Dockerfile` + `docker-compose.yml`)
Starts **PostgreSQL 16** (with healthcheck) and the **JobSR container**, mounts `./user_data:/app/user_data` for persistent configs/credentials/logs, and exposes `http://127.0.0.1:8080`:

```bash
docker compose up -d --build
docker compose exec job-agent job-agent init-sheet
docker compose logs -f job-agent
```

*(Note: If host port `5432` is already used by a local PostgreSQL service, set `POSTGRES_PORT=5433` in `.env` — the `job-agent` container still connects internally to `postgres:5432`. If you use Gmail OAuth, generate `user_data/credentials/gmail_token.json` once locally via `.venv/bin/job-agent auth-gmail` before sending emails from Docker.)*

### 3. Credentials Setup

| Integration | Setup Steps | Target Config |
| :--- | :--- | :--- |
| **Gemini API** | Create a key in [Google AI Studio](https://aistudio.google.com/apikey) | `GEMINI_API_KEY` in `.env` |
| **Google Sheets** | Enable **Sheets** & **Drive APIs** -> create Service Account JSON -> share your sheet ([sheets.new](https://sheets.new)) as **Editor** with `client_email` | `./user_data/credentials/google_service_account.json` & `GOOGLE_SHEET_ID` in `.env` |
| **Gmail API (OAuth 2.0)** | Enable **Gmail API** -> configure OAuth Consent (**External**, test user + `gmail.send` scope) -> create **Desktop app** JSON -> run `.venv/bin/job-agent auth-gmail` | `./user_data/credentials/gmail_oauth_client.json` |
| **Telegram Bot** | Create bot via `@BotFather`, send `/start`, get numeric chat ID via `@userinfobot` | `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID` in `.env` |

---

## Project Structure

```text
job-sr/
├── .github/workflows/ci.yml       # Automated GitHub Actions compile + pytest + Compose check
├── AGENT.md                       # LangGraph workflow, tools & contributor invariants
├── CHANGELOG.md                   # Semantic-versioned release history (v0.1.0+)
├── CODE_OF_CONDUCT.md             # Contributor Covenant community standards
├── CONTRIBUTING.md                # PR workflow, privacy rules & CLA sign-off guide
├── CLA.md                         # Contributor License Agreement
├── LICENSE                        # GNU Affero General Public License v3.0 (AGPL-3.0)
├── NOTICE                         # Copyright, dual-licensing & attribution notices
├── SECURITY.md                    # Vulnerability reporting & security design notes
├── TRADEMARK.md                   # JobSR / JobSR Command trademark & brand policy
├── Dockerfile                     # Non-root Python 3.12 container for agent & FastAPI UI
├── .dockerignore                  # Keeps .env, .venv, and user_data/ out of image layers
├── docker-compose.yml             # Full stack: PostgreSQL 16 + job-agent
├── pyproject.toml                 # Dependencies & pytest configuration
├── .env.example                   # Environment variable template
├── user_data.example/             # Copy to user_data/ (single git-ignored personal space)
│   ├── README.md                  # Customization instructions
│   ├── candidate_profile.yaml     # Resume metadata, links, availability & compensation
│   ├── search_preferences.yaml    # Target roles, locations, experience bounds & queries
│   ├── companies.yaml             # Target company career watchlist (ATS & HTML)
│   ├── prompts.yaml               # Customizable LLM prompt templates
│   ├── sheet_layout.yaml.example  # Optional custom Google Sheet column layout
│   ├── credentials/               # Service Account & Gmail OAuth JSON templates
│   ├── logs/                      # Rotating runtime log folder (job_agent.log)
│   └── data/                      # Exported diagnostics folder (capability_gaps.json)
├── src/job_agent/
│   ├── agent/                     # LangGraph pipelines (`graph.py`) & tools (`tool_registry.py`)
│   ├── dashboard/                 # Zero-build Web Command Dashboard (`index.html`)
│   ├── tools/                     # Scrapers, filters, contact research, drafting, Sheets, Gmail, Telegram, quota monitor
│   ├── config.py                  # Pydantic Settings (.env + YAML loader)
│   ├── db.py                      # Async SQLAlchemy 2.0 ORM models & repository
│   ├── llm.py                     # Gemini SDK client with RPM/TPM limiter & quota hooks
│   ├── resilience.py              # Sliding-window RPM/TPM limiter, retryDelay & timeouts
│   ├── logging_config.py          # Console + rotating file logger
│   ├── main.py                    # FastAPI app, scheduler lifespan & REST routes
│   └── cli.py                     # Typer CLI commands
└── tests/                         # Automated unit & integration tests (31 tests)
```

---

## CLI, Dashboard, API & Telegram

### CLI Commands
```bash
.venv/bin/job-agent init-sheet       # Initialize Google Sheet headers, checkboxes & dropdowns
.venv/bin/job-agent sync-sheet       # Sync PostgreSQL jobs to Google Sheet (--overwrite-all)
.venv/bin/job-agent auth-gmail       # One-time Google Cloud Gmail OAuth authorization
.venv/bin/job-agent search-once      # Run one discovery, research & drafting cycle
.venv/bin/job-agent apply-confirmed  # Process confirmed jobs
.venv/bin/job-agent analyze-gaps     # Audit scraping/apply failures for new tool specs
.venv/bin/job-agent chat "..."       # Query the interactive LangGraph Gemini agent
.venv/bin/job-agent run              # Start 24/7 daemon + Dashboard (http://127.0.0.1:8080)
```

### Keeping Local Runs Alive in Background (`tmux`)
```bash
tmux new -s job-agent
cd /path/to/job-sr && .venv/bin/job-agent run
# Detach: Ctrl+B then D | Reattach: tmux attach -t job-agent | List: tmux ls
```

### Key REST Endpoints (`http://127.0.0.1:8080`)
- `GET /` — Command Dashboard UI
- `GET /health` & `GET /scheduler` — Integration status & next search/poll countdowns
- `GET /jobs`, `POST /jobs/search-now`, `POST /jobs/poll-sheet-now`, `POST /jobs/sync-sheet` — Pipeline & sync controls
- `POST /jobs/{job_id}/confirm`, `/skip`, `/regenerate`, `/manual-status` — Review actions
- `POST /sheet/edit` & `POST /agent/ask` — NL Google Sheet Editor & LangGraph chat agent
- `GET /tools`, `GET /logs`, `GET /gaps`, `GET /failures`, `GET /quota` — Diagnostics, logs & quota monitoring

### Telegram Bot Commands
Send `/help` in Telegram: `/start`, `/help`, `/status`, `/pending`, `/search_now`, `/poll_now`, `/timer`, `/gaps`, `/quota`.

---

## Testing

```bash
.venv/bin/python -m compileall -q src tests
.venv/bin/pytest -v
```

31 automated tests cover compensation normalization (INR/USD), configurable experience/location/24h filters, real company resolution, cloaked-URL rejection, resume PDF parsing, SQLAlchemy ORM upserts, confirmation gating, Gmail MIME payloads, full two-way Sheet ⇄ DB sync, NL Sheet layout persistence, quota-aware `429` retries & `SlidingWindowRateLimiter`, FastAPI endpoints, Telegram chat authorization, input validation & security headers, timeouts, and rotating logs.

---

## License, Contributing & Branding

- **Agent Architecture Guide:** See [AGENT.md](AGENT.md) for the LangGraph node topology, registered tools, and engineering invariants.
- **License:** Publicly licensed under **GNU AGPL-3.0** (`AGPL-3.0-or-later`) — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
- **Copyright:** `Copyright (C) 2026 Sarang Ahlawat` (original author and copyright holder of his contributions).
- **Contributing, CLA & Code of Conduct:** Contributions follow [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and require acceptance of [CLA.md](CLA.md), under which contributors **retain copyright ownership** in their own contributions while granting Sarang Ahlawat rights to distribute, sublicense, and commercially or proprietarily relicense them.
- **Security & Releases:** Report vulnerabilities privately per [SECURITY.md](SECURITY.md), and track updates in [CHANGELOG.md](CHANGELOG.md).
- **Trademarks:** **JobSR** and **JobSR Command** brand usage and fork naming rules are governed by [TRADEMARK.md](TRADEMARK.md).

## Author

**Sarang Ahlawat** | [Portfolio](https://sarangahlawat.com) • [GitHub](https://github.com/SarangAhlawat) • [LinkedIn](https://www.linkedin.com/in/sarangahlawat)
