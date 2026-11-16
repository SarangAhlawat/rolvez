# Personal User Space (`user_data/`)

Copy this entire `user_data.example/` directory to `user_data/` before running the agent:

```bash
cp -r user_data.example user_data
```

All personal files, credentials, logs, and runtime exports live inside `user_data/`, which is **git-ignored as a single directory**.

## Contents of `user_data/`

| Path | Purpose |
| :--- | :--- |
| `resume.pdf` | Your PDF resume (text and embedded URLs are parsed automatically). |
| `candidate_profile.yaml` | Your name, contact info, links, availability, compensation targets, and project highlights. |
| `search_preferences.yaml` | Your target roles, allowed cities/remote rules, experience bounds (`min_experience_years`, `max_low_experience_years`, `max_experience_years`, `min_single_exp_reject`), compensation thresholds, optional `portal_urls`, and search queries. |
| `companies.yaml` | Watchlist of target company career pages (Ashby, Greenhouse, Lever, or generic HTML). |
| `prompts.yaml` | Custom LLM prompt templates for skill-gap scoring, contact research, outreach drafting, capability audits, and Sheet editing. |
| `sheet_layout.yaml` | *(Optional / auto-created)* Persisted Google Sheet column layout customized via the NL Sheet Editor (see `sheet_layout.yaml.example`). |
| `credentials/` | Place `google_service_account.json` and `gmail_oauth_client.json` here; `gmail_token.json` is saved here automatically (see `credentials/README.md`). |
| `logs/` | Rotating runtime log files (`job_agent.log`). |
| `data/` | Exported agent diagnostics (`capability_gaps.json`). |
