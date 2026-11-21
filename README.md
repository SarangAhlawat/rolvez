# JobSR — AI Job Search & Outreach Agent

Self-hosted Python pipeline for discovering and filtering fresher & internship opportunities.

## Architecture Progress
- **Personal Workspace (`user_data/`):** Isolated YAML configs (`candidate_profile.yaml`, `search_preferences.yaml`, `companies.yaml`, `prompts.yaml`) and PDF resume parsing
- **Database:** Async PostgreSQL + SQLAlchemy 2.0 ORM (`src/job_agent/db.py`)
- **Quota & Resilience:** `SlidingWindowRateLimiter` (`12 RPM` / `220K TPM` / `500 RPD` free-tier guardrails) + `tenacity` retries
- **Filtering:** Experience bounds, target cities/remote rules, and INR/USD monthly compensation normalizer
