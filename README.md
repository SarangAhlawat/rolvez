<div align="center">

# Rolvez

**Autonomous AI Job Search, Contact Research & Confirmation-Gated Outreach Agent**

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![LangGraph](https://img.shields.io/badge/Orchestration-LangGraph-1C3C3C)](src/job_agent/agent/graph.py)
[![Google Gemini](https://img.shields.io/badge/LLM-Google%20Gemini-4285F4?logo=google&logoColor=white)](src/job_agent/llm.py)
[![PostgreSQL + SQLAlchemy](https://img.shields.io/badge/Database-PostgreSQL%20%2B%20SQLAlchemy-336791?logo=postgresql&logoColor=white)](src/job_agent/db.py)
[![FastAPI](https://img.shields.io/badge/API%20%26%20UI-FastAPI-009688?logo=fastapi&logoColor=white)](src/job_agent/main.py)
[![Docker Compose](https://img.shields.io/badge/Deploy-Docker%20Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)

**Rolvez** is an open-source, self-hosted AI job-search agent by **[Sarang Ahlawat](https://sarangahlawat.com)** that discovers last-24h job and internship openings, scores skill fit against your resume, researches hiring leads, drafts tailored outreach, and syncs two-way with **Google Sheets**, **Telegram**, and a live **FastAPI Dashboard** — **never sending anything without your explicit approval.**

[Why Rolvez](#why-i-built-this) • [How It Works](#how-it-works) • [Quick Start](#quick-start) • [API & CLI](#cli-dashboard-api--telegram) • [Contributing](#license-contributing--branding)

</div>

---

## Why I Built This

Finding genuine fresher and early-career AI/Python roles meant checking five job boards every morning, filtering out listings secretly asking for 3+ years of experience, and writing tailored outreach from scratch. I built **Rolvez** to automate discovery, filtering, contact research, and drafting within Gemini's free-tier limits while keeping human review and approval mandatory before anything leaves my inbox.

---

## Who It's For

| Audience | What You Get |
| :--- | :--- |
| **Job Seekers & Early-Career Engineers** | Drop your resume and targets into `user_data/` once. Stop refreshing five portals daily — get pre-scored, noise-filtered leads with researched hiring contacts and ready-to-review drafts. |
| **Engineering Teams & Recruiters** | Production-minded agentic architecture: deterministic pre-scoring before LLM spend, Gemini free-tier `RPM`/`TPM`/`RPD` pacing, two-way PostgreSQL ⇄ Sheets sync, hardened API/bot boundaries, and Docker + CI. |
| **Open-Source Contributors** | Clean modular tools, zero hardcoded personal state (`user_data.example/` fallback), an ultra-light [AGENT.md](AGENT.md) context map, and a 40-test automated suite. |

---

## How It Works

Every 30 minutes (configurable), `JobAgentOrchestrator` runs a 5-stage **LangGraph `StateGraph`** — **never sending an email or applying without your explicit confirmation**:

```mermaid
flowchart LR
    S["APScheduler (30m Discovery / 60s Poll)"] --> G["LangGraph StateGraph"]
    G --> SCR["1. Multi-Source Scrapers & ATS Watchlists"]
    SCR --> FLT["2. 24h, Role, Experience, Location & INR/USD Filters"]
    FLT --> GAP["3. Deterministic Pre-Score -> Gemini Skill Gap & Contact Research"]
    GAP --> DRF["4. Role-Tailored Draft Generator"]
    DRF --> DB[("PostgreSQL + SQLAlchemy")]
    DRF <--> GS["Google Sheets (2-Way Sync)"]
    DRF --> TG["Telegram Inline Approval Cards"]
    DB <--> UI["FastAPI Command Dashboard (:8080)"]
    DB --> QM["API Quota Monitor & Alerts"]
    GS & TG & UI -->|Explicit Confirmation| APP["5. Gated Applier (Gmail OAuth / Manual Link)"]
```

1. **Discover:** Scrapes **LinkedIn**, **Indeed India**, **Naukri**, **Hirist**, **Wellfound**, **Greenhouse / Lever / Ashby** startup boards, custom career pages (`user_data/companies.yaml`), `ddgs`, and Gemini Search Grounding — resolving actual hiring companies instead of platform wrappers.
2. **Filter & Deduplicate:** Rejects postings older than 24h, cloaked `/go/v1/` links, experience/location/INR-USD compensation mismatches, and duplicates already tracked in PostgreSQL.
3. **Research & Draft (Budget-First):** Scores every match deterministically first so Gemini budget enriches top leads with skill-gap feedback, public recruiter/lead/founder contacts, and role-specific drafts.
4. **Review Two-Way:** Syncs seamlessly between PostgreSQL (system of record) and **Google Sheets** (`Confirmed` checkboxes, `Manual Status` dropdown, custom NL columns), **Telegram** cards, and the **Command Dashboard**.
5. **Apply Safely:** `AUTO_APPLY_ENABLED=false` stays off by default so you review every payload manually or send selectively via authorized Gmail OAuth.

---

## Engineering Highlights

- **Zero Hardcoded Personal State (`user_data/`):** Resumes, target roles, configurable experience bounds (`min_experience_years`, `max_low_experience_years`, `max_experience_years`, `min_single_exp_reject`), cities, prompt templates, credentials, logs, and diagnostics all live inside one git-ignored `user_data/` directory.
- **Gemini Free-Tier Quota Engineering:** `SlidingWindowRateLimiter` (`12 RPM` / `220K TPM` guardrails for `15 RPM` / `250K TPM` / `500 RPD`), per-cycle LLM caps (`MAX_LLM_ENRICHMENTS_PER_CYCLE=3`, `MAX_LLM_CALLS_PER_CYCLE=10`), `tenacity` retries honoring `retryDelay` on transient `429`s while aborting immediately on daily `RPD` exhaustion (`America/Los_Angeles` midnight reset), plus debounced Telegram/Dashboard alerts.
- **Two-Way Google Sheets ⇄ PostgreSQL & NL Sheet Editor:** PostgreSQL handles deduplication, logs, and quotas; Google Sheets handles human review (syncing `Manual Status`, manual rows, cell edits, and natural-language column/formatting updates via `POST /sheet/edit`).
- **Self-Diagnosing Capability Gap Analyzer:** Aggregates repeated scrape/apply bottlenecks into structured `CapabilityGapSpec` proposals exported to `user_data/data/capability_gaps.json`.
- **Hardened Local Web & Bot Surface:** Zero-build 6-view dark dashboard (**Pipeline**, **Routines & Quotas**, **Agent & Sheet Studio**, **Tool Gaps & Failures**, **Tools & Usage**, **Live Logs**), Telegram `chat_id` verification, Sheet formula-injection escaping, Pydantic/path bounds, security headers, log redaction, and `data-*` XSS-safe rendering.

---

## Quick Start

**Prerequisites:**
- **Python 3.11+** (or Docker + Docker Compose)
- **Gemini API Key** (free from [Google AI Studio](https://aistudio.google.com/apikey)) **OR Local Ollama** (offline; `qwen2.5:3b` runs smoothly on an 8 GB RAM Ryzen 5 U laptop)
- **Your `resume.pdf`** + basic profile details (name, email, target roles, preferred locations - auto-filled from your resume during `rolvez init` or fill manually if no resume)
- *Optional:* Google Sheets Service Account JSON, Gmail OAuth Client JSON, or Telegram Bot token as needed (all skippable; SQLite works out of the box)

### 1. Clone & Initialize Your `user_data/` Space

```bash
git clone https://github.com/SarangAhlawat/rolvez.git && cd rolvez

# LINUX/MAC/WSL (FOR WINDOWS SEE COMMENT BELOW)
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"

# Interactive 2-minute setup (scaffolds .env + user_data/, chooses SQLite or PostgreSQL,
# and optionally auto-fills your profile & target roles from resume.pdf via Gemini)
.venv/bin/rolvez init
.venv/bin/rolvez doctor
.venv/bin/rolvez run

# WINDOWS (PowerShell): replace `python3` -> `python` and `.venv/bin/` -> `.venv\Scripts\`

#   python -m venv .venv; .venv\Scripts\pip install -e ".[dev]"
#   .venv\Scripts\rolvez init; .venv\Scripts\rolvez doctor; .venv\Scripts\rolvez run
```
*(With SQLite selected, the project is now running. Or manually `cp .env.example .env && cp -r user_data.example user_data` — see [user_data.example/README.md](user_data.example/README.md).)*

### 2. Optional: PostgreSQL, Google Sheets, or Docker Compose

<table>
<tr>
<th>Option A: Local Python + PostgreSQL / Sheets</th>
<th>Option B: Full Docker Stack</th>
</tr>
<tr>
<td>

```bash
# Only needed if you chose PostgreSQL (skip if using SQLite)
docker compose up -d postgres

# Optional: if using Google Sheets
.venv/bin/rolvez init-sheet

.venv/bin/rolvez run
```

</td>
<td>

```bash
# Starts PostgreSQL 16 + Rolvez container
# Mounts ./user_data:/app/user_data
docker compose up -d --build
docker compose exec rolvez rolvez init-sheet
docker compose logs -f rolvez
```

</td>
</tr>
</table>

> [!TIP]
> - If host port `5432` is already used by a local PostgreSQL service, set `POSTGRES_PORT=5433` in `.env` (`rolvez` inside Docker still connects internally to `postgres:5432`).
> - If using Gmail OAuth from Docker, generate `user_data/credentials/gmail_token.json` once locally via `.venv/bin/rolvez auth-gmail`.

### 3. Credentials Setup

| Integration | Quick Setup | Config Target |
| :--- | :--- | :--- |
| **Gemini API** | Create key in [Google AI Studio](https://aistudio.google.com/apikey) | `LLM_PROVIDER=gemini`, `GEMINI_API_KEY` in `.env` |
| **Ollama (Local LLM)** | Install [Ollama](https://ollama.com) -> `ollama pull qwen2.5:3b` (fits 8 GB RAM) | `LLM_PROVIDER=ollama`, `OLLAMA_MODEL=qwen2.5:3b` in `.env` |
| **Google Sheets** | Enable **Sheets** & **Drive APIs** -> download Service Account JSON -> share your sheet ([sheets.new](https://sheets.new)) as **Editor** with `client_email` | `./user_data/credentials/google_service_account.json` & `GOOGLE_SHEET_ID` in `.env` |
| **Gmail API (OAuth 2.0)** | Enable **Gmail API** -> OAuth Consent (**External**, test user + `gmail.send`) -> **Desktop app** JSON -> `.venv/bin/rolvez auth-gmail` | `./user_data/credentials/gmail_oauth_client.json` |
| **Telegram Bot** | Create bot via `@BotFather`, send `/start`, get numeric ID via `@userinfobot` | `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID` in `.env` |

> [!TIP]
> **Running Offline with Ollama (8 GB RAM Laptop Guide):**
> 1. Install [Ollama](https://ollama.com) and pull a 3B quantized model (`~1.9 GB`, leaves plenty of RAM on an 8 GB Ryzen 5 U laptop):
>    ```bash
>    ollama pull qwen2.5:3b
>    ```
>    *(Alternatives: `llama3.2:3b` (`~2.0 GB`), or `qwen2.5:1.5b` (`~1.0 GB`) if free RAM is tight. Avoid 7B/8B models on 8 GB RAM to prevent swapping.)*
> 2. Select **Ollama** during `.venv/bin/rolvez init` (or set `LLM_PROVIDER=ollama`, `OLLAMA_MODEL=qwen2.5:3b` in `.env`).
> 3. Web discovery automatically uses DuckDuckGo (`ddgs`) instead of Gemini Google Search Grounding.

---

## Tech Stack & Project Structure

**Core Stack:** `Python 3.12` • `LangGraph` • `google-genai` (`gemini-3.5-flash-lite`) • `FastAPI` • `APScheduler` • `PostgreSQL 16` • `SQLAlchemy 2.0` • `gspread` • `python-telegram-bot` • `httpx` • `tenacity` • `Docker`

**Key directories:** `src/job_agent/` (core agent, dashboard, tools) • `user_data.example/` (config & prompt templates) • `tests/` (40 automated tests) • `.github/` (CI, PR & issue templates)

<details>
<summary><span style="color: #58a6ff;"><strong>View full repository structure</strong></span></summary>

```text
rolvez/
├── .github/
│   ├── CODEOWNERS                 # Default repository reviewer (@SarangAhlawat)
│   ├── PULL_REQUEST_TEMPLATE.md   # PR checklist & short CLA confirmation
│   ├── ISSUE_TEMPLATE/            # Structured bug report & feature request forms
│   └── workflows/ci.yml           # Automated GitHub Actions compile + pytest + Compose check
├── AGENT.md                       # Compact architecture & invariant guide for AI agents/contributors
├── CHANGELOG.md                   # Semantic-versioned release history (v0.1.0+)
├── CODE_OF_CONDUCT.md             # Contributor Covenant community standards
├── CONTRIBUTING.md                # PR workflow, privacy rules & CLA sign-off guide
├── CLA.md                         # Contributor License Agreement
├── LICENSE                        # GNU Affero General Public License v3.0 (AGPL-3.0)
├── NOTICE                         # Copyright, dual-licensing & attribution notices
├── SECURITY.md                    # Vulnerability reporting & security design notes
├── TRADEMARK.md                   # Rolvez / Rolvez Command trademark & brand policy
├── Dockerfile                     # Non-root Python 3.12 container for agent & FastAPI UI
├── .dockerignore                  # Keeps .env, .venv, and user_data/ out of image layers
├── docker-compose.yml             # Full stack: PostgreSQL 16 + rolvez container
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
│   ├── llm.py                     # Unified LLM client (Google Gemini SDK & local Ollama `/api/chat`)
│   ├── resilience.py              # Sliding-window RPM/TPM limiter, retryDelay & timeouts
│   ├── logging_config.py          # Console + rotating file logger
│   ├── setup_wizard.py            # First-time setup wizard (`init`) & preflight checks (`doctor`)
│   ├── main.py                    # FastAPI app, scheduler lifespan & REST routes
│   └── cli.py                     # Typer CLI commands
└── tests/                         # Automated unit & integration tests (40 tests)
```

</details>

---

## CLI, Dashboard, API & Telegram

Dashboard runs at **`http://127.0.0.1:8080/`** alongside Telegram commands (`/help`).

### CLI Commands
```bash
.venv/bin/rolvez init                # Interactive setup (--provider, --model, --db, -y, config review & .env preview)
.venv/bin/rolvez doctor              # Verify config, database, resume, LLM/Ollama & optional credentials
.venv/bin/rolvez run                 # Start 24/7 daemon + Dashboard (http://127.0.0.1:8080)
.venv/bin/rolvez search-once         # Run one discovery, research & drafting cycle
.venv/bin/rolvez apply-confirmed     # Process confirmed jobs
.venv/bin/rolvez init-sheet          # Initialize Google Sheet headers, checkboxes & dropdowns
.venv/bin/rolvez sync-sheet          # Sync PostgreSQL/SQLite jobs to Google Sheet (--overwrite-all)
.venv/bin/rolvez auth-gmail          # One-time Google Cloud Gmail OAuth authorization
.venv/bin/rolvez analyze-gaps        # Audit scraping/apply failures for new tool specs
.venv/bin/rolvez chat "..."          # Query the interactive LangGraph Gemini agent
```

### Keeping Local Runs Alive in Background (`tmux`)
```bash
# Install tmux if not installed:
#   Ubuntu/Debian: sudo apt update && sudo apt install -y tmux
#   macOS:         brew install tmux
#   Windows:       use WSL (wsl -> sudo apt install -y tmux) or `docker compose up -d`
tmux new -s rolvez
cd /path/to/rolvez && .venv/bin/rolvez run
# Detach: Ctrl+B then D | Reattach: tmux attach -t rolvez | List: tmux ls
```

### Key REST Endpoints (`http://127.0.0.1:8080`)
- `GET /` — Command Dashboard UI
- `GET /health` & `GET /scheduler` — Integration status & next search/poll countdowns
- `GET /jobs`, `POST /jobs/search-now`, `POST /jobs/poll-sheet-now`, `POST /jobs/sync-sheet` — Pipeline & two-way sync controls
- `POST /jobs/{job_id}/confirm`, `/skip`, `/regenerate`, `/manual-status` — Review actions
- `POST /sheet/edit` & `POST /agent/ask` — NL Google Sheet Editor & LangGraph chat agent
- `GET /tools`, `GET /logs`, `GET /gaps`, `GET /failures`, `GET /quota` — Diagnostics, logs & quota monitoring

### Telegram Bot Commands
`/start`, `/help`, `/status`, `/pending`, `/search_now`, `/poll_now`, `/timer`, `/gaps`, `/quota`

---

## Testing

```bash
.venv/bin/python -m compileall -q src tests
.venv/bin/pytest -v
```

40 automated tests verify INR/USD compensation normalization, configurable experience/location/24h filters, company resolution, cloaked-URL rejection, PDF resume parsing, SQLAlchemy upserts, confirmation gating, Gmail MIME payloads, two-way Sheet ⇄ DB sync, NL Sheet persistence, Ollama local LLM & tool-calling, `rolvez init`/`doctor` onboarding, `429 retryDelay` & `SlidingWindowRateLimiter`, FastAPI bounds & headers, Telegram `chat_id` authorization, timeouts, and rotating logs.

---

## License, Contributing & Branding

- **Agent Context Guide:** Read [AGENT.md](AGENT.md) first for the compact architecture map and coding invariants.
- **License & Notice:** Publicly licensed under **GNU AGPL-3.0** (`AGPL-3.0-or-later`) — see [LICENSE](LICENSE) and [NOTICE](NOTICE) (`Copyright (C) 2026 Sarang Ahlawat`).
- **Contributing, CLA & Conduct:** Contributions follow [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and require [CLA.md](CLA.md) (contributors **retain copyright ownership** in their own contributions while granting Sarang Ahlawat commercial & proprietary relicensing rights).
- **Security & Releases:** Report vulnerabilities via [SECURITY.md](SECURITY.md) and track releases in [CHANGELOG.md](CHANGELOG.md).
- **Trademarks:** **Rolvez** and **Rolvez Command** branding rules are governed by [TRADEMARK.md](TRADEMARK.md).

<div align="center">

Built by **[Sarang Ahlawat](https://sarangahlawat.com)** • [GitHub](https://github.com/SarangAhlawat) • [LinkedIn](https://www.linkedin.com/in/sarangahlawat)

</div>
