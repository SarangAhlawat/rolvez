# Contributing to Rolvez

Thank you for contributing to **Rolvez**, originally created and maintained by **Sarang Ahlawat**.

By participating in this project, you agree to keep contributions respectful, well-tested, privacy-safe, and aligned with the licensing and contributor rules below.

---

## 1. Licensing & Contributor License Agreement (Required)

- **Public License:** The public repository is licensed under the **GNU Affero General Public License v3.0 (`AGPL-3.0-or-later`)** (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).
- **CLA Requirement:** Every contribution submitted via Pull Request requires acceptance of our [Contributor License Agreement (CLA.md)](CLA.md).
  - **You keep copyright ownership** of your own contributions.
  - At the same time, you grant **Sarang Ahlawat** the right to use, modify, distribute, sublicense, and commercially or proprietarily relicense your contributions alongside the project (including closed-source or hosted commercial editions).

### How to Sign the CLA on a Pull Request

Until an automated CLA bot is enabled on the repository, opening a Pull Request with the CLA confirmation in the [Pull Request template](.github/PULL_REQUEST_TEMPLATE.md) (or including the statement below in your PR description/first comment) and signing off commits (`git commit -s`) constitutes acceptance:

```text
I have read and agree to the terms of the Contributor License Agreement in CLA.md, and I confirm that I have the right to grant the licenses described therein for my contribution.
```

PRs without CLA confirmation cannot be merged.

---

## 2. Privacy & Personalization Architecture (`user_data/` vs `user_data.example/`)

To keep the repository clean and universal for every user:

1. **Never commit personal files:** Everything personal or user-generated (your `resume.pdf`, credentials, logs, exported `data/`, custom `sheet_layout.yaml`, YAMLs, and private extensions) belongs inside `user_data/`, which is git-ignored as a single directory alongside `.env`. Do not bypass `.gitignore`.
2. **No hardcoded personal data in `src/`:** Never hardcode personal names, resumes, emails, API keys, cities, experience limits, or company watchlists inside `src/job_agent/`. Always read settings via `Settings` (`.env`) or `load_yaml_config(...)` (`user_data/` with fallback to `user_data.example/`).
3. **Update templates when adding config keys:** If your PR adds a new preference key to `search_preferences.yaml`, `candidate_profile.yaml`, `companies.yaml`, or `prompts.yaml`, add documented defaults to `user_data.example/` as well.

---

## 3. Out-of-Scope Contributions

- **Automated Portal / Browser Submission Connectors:** Browser automation and automated portal form-submission modules are intentionally excluded from this open-source repository. Pull requests adding Playwright/browser-based auto-apply or anti-bot/CAPTCHA-bypass features will be closed as out of scope.
- **Trademarks & Branding:** Do not modify or add branding assets that conflict with [TRADEMARK.md](TRADEMARK.md).

---

## 4. Development & Verification Workflow

Read [AGENT.md](AGENT.md) first for the LangGraph discovery pipeline, registered tools, and architecture invariants.

1. Create a virtual environment and install editable + dev dependencies:
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -e ".[dev]"
   ```
2. Make focused, clean changes on a feature branch (do not edit `LICENSE`, `NOTICE`, `CLA.md`, or `TRADEMARK.md` unless specifically requested).
3. Verify compilation, tests, and no personal/secret leaks before opening your PR:
   ```bash
   .venv/bin/python -m compileall -q src tests
   .venv/bin/pytest -v
   git status
   ```
4. Open your Pull Request with:
   - A clear description of what changed and why
   - Test evidence (`pytest` output)
   - Your `CLA.md` acceptance statement
