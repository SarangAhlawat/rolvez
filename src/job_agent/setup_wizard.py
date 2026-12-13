# Copyright (C) 2026 Sarang Ahlawat
# SPDX-License-Identifier: AGPL-3.0-or-later
"""First-time setup wizard (`rolvez init`) and preflight diagnostics (`rolvez doctor`)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import typer
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from sqlalchemy import text

from job_agent.config import PROJECT_ROOT, Settings
from job_agent.db import JobDatabase
from job_agent.tools.resume_tool import extract_pdf_resume

logger = logging.getLogger(__name__)
console = Console()

_PLACEHOLDER_PREFIXES = ("your_", "replace_", "example_")
_PLACEHOLDER_VALUES = {"", "you@example.com", "your name"}
_SKIP_EXAMPLE_FILES = {
    "README.md",
    "gmail_oauth_client.example.json",
    "google_service_account.example.json",
    "sheet_layout.yaml.example",
}


@dataclass
class DoctorCheck:
    """Result of a single preflight diagnostic check."""

    name: str
    status: str  # "OK" | "WARN" | "FAIL"
    detail: str
    required: bool = True


def is_placeholder(value: str | None) -> bool:
    """Return True if a config value is empty or an unedited template placeholder."""
    cleaned = (value or "").strip()
    lowered = cleaned.lower()
    if lowered in _PLACEHOLDER_VALUES:
        return True
    return any(lowered.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


def ensure_user_data_scaffold(
    project_root: Path = PROJECT_ROOT,
    user_data_dir: Path | None = None,
    force: bool = False,
) -> dict[str, list[str]]:
    """Create `.env` and `user_data/` from example templates without clobbering existing files."""
    target_user_data = user_data_dir or (project_root / "user_data")
    example_user_data = project_root / "user_data.example"
    env_example = project_root / ".env.example"
    env_file = project_root / ".env"

    created: list[str] = []
    skipped: list[str] = []

    if env_example.exists():
        if not env_file.exists() or force:
            shutil.copy2(env_example, env_file)
            created.append(str(env_file))
        else:
            skipped.append(str(env_file))

    target_user_data.mkdir(parents=True, exist_ok=True)
    for subdir in ("credentials", "data", "logs"):
        (target_user_data / subdir).mkdir(parents=True, exist_ok=True)

    if example_user_data.exists():
        for src in example_user_data.rglob("*"):
            rel = src.relative_to(example_user_data)
            if src.is_dir():
                (target_user_data / rel).mkdir(parents=True, exist_ok=True)
                continue
            if src.name in _SKIP_EXAMPLE_FILES:
                continue
            dest = target_user_data / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists() or force:
                shutil.copy2(src, dest)
                created.append(str(dest))
            else:
                skipped.append(str(dest))

    return {"created": created, "skipped": skipped}


def update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Update or append KEY=value entries in `.env` while preserving comments and formatting."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    remaining = dict(updates)
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            new_lines.append(f"{key}={remaining.pop(key)}")
        else:
            new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def extract_profile_from_resume(
    resume_path: Path,
    api_key: str = "",
    model: str = "gemini-3.5-flash-lite",
    provider: str = "gemini",
    ollama_base_url: str = "http://localhost:11434",
) -> dict[str, Any] | None:
    """Extract candidate profile and target role suggestions from a PDF resume via Gemini or Ollama."""
    if not resume_path.exists():
        return None
    if provider != "ollama" and is_placeholder(api_key):
        return None
    pdf_data = extract_pdf_resume(resume_path)
    raw_text = (pdf_data.get("raw_text") or "").strip()
    if not raw_text:
        return None

    prompt = (
        "Extract structured job-search profile data from this resume text. "
        "Return ONLY valid JSON with keys: "
        "name (string), email (string), phone (string), current_location (string), "
        "links (object with linkedin, github, portfolio strings), "
        "experience_years (number), degree (string), institution (string), "
        "core_skills (array of up to 12 strings), highlights (array of up to 3 concise strings), "
        "target_roles (array of up to 5 strings), role_keywords (array of up to 10 lowercase strings).\n\n"
        f"Resume text:\n{raw_text[:12000]}"
    )

    try:
        if provider == "ollama":
            url = f"{ollama_base_url.rstrip('/')}/api/chat"
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.1},
            }
            with httpx.Client(timeout=90.0) as client:
                resp = client.post(url, json=payload)
                resp.raise_for_status()
                text_out = ((resp.json().get("message") or {}).get("content") or "").strip()
        else:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            text_out = (response.text or "").strip()
        if not text_out:
            return None
        parsed = json.loads(text_out)
        return parsed if isinstance(parsed, dict) else None
    except Exception as exc:  # pragma: no cover - network/SDK failure falls back cleanly
        logger.warning("Resume auto-fill via %s failed: %s", provider, exc)
        return None


def _check_ollama(base_url: str, model: str) -> tuple[bool, str]:
    """Verify Ollama daemon reachability and whether the configured model is pulled."""
    url = f"{base_url.rstrip('/')}/api/tags"
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(url)
            resp.raise_for_status()
            models = [m.get("name", "") for m in (resp.json().get("models") or [])]
    except Exception as exc:
        return False, f"Ollama unreachable at {base_url} ({exc}). Start with `ollama serve`."

    matched = any(m == model or m.startswith(f"{model}:") or model.startswith(f"{m}:") for m in models if m)
    if not matched:
        return False, f"Ollama running, but `{model}` is not pulled. Run: `ollama pull {model}`"
    return True, f"Ollama ready ({model} at {base_url})"


def apply_profile_to_yamls(user_data_dir: Path, profile_data: dict[str, Any]) -> None:
    """Merge extracted or prompted profile fields into `candidate_profile.yaml` and `search_preferences.yaml`."""
    cp_path = user_data_dir / "candidate_profile.yaml"
    sp_path = user_data_dir / "search_preferences.yaml"

    if cp_path.exists():
        cp = yaml.safe_load(cp_path.read_text(encoding="utf-8")) or {}
    else:
        cp = {}

    for key in ("name", "email", "phone", "current_location", "experience_years"):
        val = profile_data.get(key)
        if val not in (None, ""):
            cp[key] = val

    if isinstance(profile_data.get("links"), dict):
        cp.setdefault("links", {})
        for link_k in ("linkedin", "github", "portfolio"):
            if profile_data["links"].get(link_k):
                cp["links"][link_k] = profile_data["links"][link_k]

    if isinstance(profile_data.get("core_skills"), list) and profile_data["core_skills"]:
        cp["core_skills"] = profile_data["core_skills"]
    if isinstance(profile_data.get("highlights"), list) and profile_data["highlights"]:
        cp["highlights"] = profile_data["highlights"]

    cp.setdefault("availability", {})
    for avail_k in ("degree", "institution"):
        if profile_data.get(avail_k):
            cp["availability"][avail_k] = profile_data[avail_k]

    cp_path.write_text(yaml.safe_dump(cp, sort_keys=False, allow_unicode=True), encoding="utf-8")

    if sp_path.exists():
        sp = yaml.safe_load(sp_path.read_text(encoding="utf-8")) or {}
    else:
        sp = {}

    if isinstance(profile_data.get("target_roles"), list) and profile_data["target_roles"]:
        sp["target_roles"] = profile_data["target_roles"]
    if isinstance(profile_data.get("role_keywords"), list) and profile_data["role_keywords"]:
        sp["role_keywords"] = [str(k).lower() for k in profile_data["role_keywords"]]
    if isinstance(profile_data.get("allowed_cities"), list) and profile_data["allowed_cities"]:
        sp.setdefault("locations", {})
        sp["locations"]["allowed_cities"] = [str(c).lower() for c in profile_data["allowed_cities"]]
    if "remote_allowed" in profile_data:
        sp.setdefault("locations", {})
        sp["locations"]["remote_allowed"] = bool(profile_data["remote_allowed"])
    for exp_k in ("min_experience_years", "max_experience_years", "max_job_age_hours"):
        if profile_data.get(exp_k) is not None:
            sp[exp_k] = int(profile_data[exp_k])

    sp_path.write_text(yaml.safe_dump(sp, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _copy_if_provided(src_raw: str, dest: Path) -> bool:
    """Copy a user-supplied file into `dest` if it exists; return True on success."""
    cleaned = src_raw.strip().strip('"').strip("'")
    if not cleaned:
        return False
    src = Path(cleaned).expanduser()
    if not src.exists() or not src.is_file():
        console.print(f"[yellow]File not found:[/yellow] {src} (skipped)")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != dest.resolve():
        shutil.copy2(src, dest)
    return True


def run_init_wizard(
    project_root: Path = PROJECT_ROOT,
    non_interactive: bool = False,
    force: bool = False,
    skip_optional: bool = False,
) -> None:
    """Run the interactive (or `--non-interactive`) first-time setup wizard."""
    user_data_dir = project_root / "user_data"
    env_path = project_root / ".env"
    scaffold = ensure_user_data_scaffold(project_root=project_root, user_data_dir=user_data_dir, force=force)

    if non_interactive:
        sqlite_url = "sqlite+aiosqlite:///./user_data/data/job_agent.db"
        update_env_file(env_path, {"DATABASE_URL": sqlite_url})
        console.print(
            Panel.fit(
                f"[bold green]Rolvez workspace scaffolded[/bold green]\n"
                f"Created: {len(scaffold['created'])} file(s) | Existing kept: {len(scaffold['skipped'])}\n"
                f"Database defaulted to SQLite: [cyan]{sqlite_url}[/cyan]\n\n"
                f"Next: add [cyan]GEMINI_API_KEY[/cyan] in [cyan].env[/cyan], copy your [cyan]resume.pdf[/cyan] "
                f"to [cyan]user_data/resume.pdf[/cyan], and run [bold]rolvez doctor[/bold].",
                title="rolvez init --non-interactive",
            )
        )
        return

    console.print(
        Panel.fit(
            "Welcome to [bold cyan]Rolvez[/bold cyan]! This wizard configures your local workspace, "
            "database, resume profile, and optional integrations in under 2 minutes.",
            title="Rolvez First-Time Setup",
        )
    )

    env_updates: dict[str, str] = {}

    # 1. LLM Provider (Gemini or local Ollama)
    console.print("\n[bold]1. LLM Provider[/bold]")
    console.print("  [1] Google Gemini (Cloud API — free tier at https://aistudio.google.com/apikey)")
    console.print("  [2] Ollama (Local offline LLM — recommended `qwen2.5:3b` for 8 GB RAM laptops)")
    llm_choice = typer.prompt("Choose LLM provider [1/2]", default="1").strip()

    provider = "gemini"
    gemini_key = ""
    gemini_model = "gemini-3.5-flash-lite"
    ollama_url = "http://localhost:11434"
    ollama_model = "qwen2.5:3b"

    if llm_choice == "2":
        provider = "ollama"
        env_updates["LLM_PROVIDER"] = "ollama"
        ollama_url = typer.prompt("OLLAMA_BASE_URL", default="http://localhost:11434").strip()
        ollama_model = typer.prompt(
            "OLLAMA_MODEL (qwen2.5:3b ~1.9 GB fits 8 GB RAM Ryzen 5 U; or llama3.2:3b / qwen2.5:1.5b)",
            default="qwen2.5:3b",
        ).strip()
        ollama_reasoning = typer.prompt("OLLAMA_REASONING_MODEL", default=ollama_model).strip()
        env_updates["OLLAMA_BASE_URL"] = ollama_url
        env_updates["OLLAMA_MODEL"] = ollama_model
        env_updates["OLLAMA_REASONING_MODEL"] = ollama_reasoning
        ok_ol, msg_ol = _check_ollama(ollama_url, ollama_model)
        console.print(f"[green]{msg_ol}[/green]" if ok_ol else f"[yellow]{msg_ol}[/yellow]")
    else:
        env_updates["LLM_PROVIDER"] = "gemini"
        gemini_key = typer.prompt("GEMINI_API_KEY (leave blank to configure later)", default="", show_default=False).strip()
        if gemini_key:
            env_updates["GEMINI_API_KEY"] = gemini_key
        gemini_model = typer.prompt("GEMINI_MODEL", default="gemini-3.5-flash-lite").strip()
        gemini_reasoning = typer.prompt("GEMINI_REASONING_MODEL", default=gemini_model).strip()
        env_updates["GEMINI_MODEL"] = gemini_model
        env_updates["GEMINI_REASONING_MODEL"] = gemini_reasoning

    # 2. Database choice
    console.print("\n[bold]2. Database[/bold]")
    console.print("  [1] SQLite (zero-config local file — recommended for quick start)")
    console.print("  [2] PostgreSQL (local or Docker)")
    db_choice = typer.prompt("Choose database [1/2]", default="1").strip()
    if db_choice == "2":
        pg_url = typer.prompt(
            "DATABASE_URL",
            default="postgresql+asyncpg://postgres:postgres@localhost:5432/job_agent",
        ).strip()
        env_updates["DATABASE_URL"] = pg_url
    else:
        env_updates["DATABASE_URL"] = "sqlite+aiosqlite:///./user_data/data/job_agent.db"

    # 3. Resume & Profile
    console.print("\n[bold]3. Resume & Candidate Profile[/bold]")
    resume_dest = user_data_dir / "resume.pdf"
    resume_hint = str(resume_dest) if resume_dest.exists() else ""
    resume_input = typer.prompt(
        "Path to your resume.pdf (Enter to skip)",
        default=resume_hint,
        show_default=bool(resume_hint),
    )
    has_resume = resume_dest.exists() or _copy_if_provided(resume_input, resume_dest)

    extracted: dict[str, Any] | None = None
    can_autofill = has_resume and ((provider == "gemini" and bool(gemini_key)) or provider == "ollama")
    if can_autofill:
        if typer.confirm(
            f"Auto-fill candidate_profile.yaml & search_preferences.yaml from resume.pdf using {provider}?",
            default=True,
        ):
            with console.status("Extracting profile from resume.pdf..."):
                extracted = extract_profile_from_resume(
                    resume_dest,
                    api_key=gemini_key,
                    model=ollama_model if provider == "ollama" else gemini_model,
                    provider=provider,
                    ollama_base_url=ollama_url,
                )
            if extracted:
                apply_profile_to_yamls(user_data_dir, extracted)
                console.print(f"[green]Auto-filled profile for:[/green] {extracted.get('name', 'Candidate')}")
            else:
                console.print("[yellow]Could not auto-fill from resume; falling back to quick prompts.[/yellow]")

    if not extracted or typer.confirm("Customize candidate profile & search filters now?", default=False):
        name = typer.prompt("Your full name (Enter to keep default)", default="", show_default=False).strip()
        email = typer.prompt("Your email (Enter to keep default)", default="", show_default=False).strip()
        phone = typer.prompt("Phone number (Enter to keep default)", default="", show_default=False).strip()
        location = typer.prompt("Current city/country (Enter to keep default)", default="", show_default=False).strip()
        skills_raw = typer.prompt("Core skills, comma-separated (Enter to keep default)", default="", show_default=False).strip()
        roles_raw = typer.prompt(
            "Target roles, comma-separated (Enter to keep defaults)",
            default="",
            show_default=False,
        ).strip()
        cities_raw = typer.prompt(
            "Preferred cities, comma-separated (Enter to keep defaults)",
            default="",
            show_default=False,
        ).strip()
        manual_data: dict[str, Any] = {}
        if name:
            manual_data["name"] = name
            env_updates["EMAIL_FROM_NAME"] = name
        if email:
            manual_data["email"] = email
            env_updates["GMAIL_SENDER_EMAIL"] = email
            env_updates["GOOGLE_SHARE_EMAIL"] = email
        if phone:
            manual_data["phone"] = phone
        if location:
            manual_data["current_location"] = location
        if skills_raw:
            manual_data["core_skills"] = [s.strip() for s in skills_raw.split(",") if s.strip()]
        if roles_raw:
            roles = [r.strip() for r in roles_raw.split(",") if r.strip()]
            manual_data["target_roles"] = roles
            manual_data["role_keywords"] = [r.lower() for r in roles]
        if cities_raw:
            manual_data["allowed_cities"] = [c.strip() for c in cities_raw.split(",") if c.strip()]
        if typer.confirm("Customize experience bounds, links & remote preference?", default=False):
            linkedin = typer.prompt("LinkedIn URL (Enter to skip)", default="", show_default=False).strip()
            github = typer.prompt("GitHub URL (Enter to skip)", default="", show_default=False).strip()
            portfolio = typer.prompt("Portfolio URL (Enter to skip)", default="", show_default=False).strip()
            if any((linkedin, github, portfolio)):
                manual_data["links"] = {
                    k: v for k, v in (("linkedin", linkedin), ("github", github), ("portfolio", portfolio)) if v
                }
            manual_data["remote_allowed"] = typer.confirm("Allow remote roles?", default=True)
            manual_data["min_experience_years"] = typer.prompt("Minimum experience years", default=0, type=int)
            manual_data["max_experience_years"] = typer.prompt("Maximum experience years", default=2, type=int)
            manual_data["max_job_age_hours"] = typer.prompt("Max job posting age (hours)", default=24, type=int)
        if manual_data:
            apply_profile_to_yamls(user_data_dir, manual_data)
    if extracted:
        if extracted.get("name"):
            env_updates.setdefault("EMAIL_FROM_NAME", str(extracted["name"]))
        if extracted.get("email"):
            env_updates.setdefault("GMAIL_SENDER_EMAIL", str(extracted["email"]))
            env_updates.setdefault("GOOGLE_SHARE_EMAIL", str(extracted["email"]))

    # 4. Optional Integrations
    if not skip_optional and typer.confirm("\nConfigure optional integrations (Google Sheets, Gmail, Telegram) now?", default=False):
        console.print("\n[bold]4a. Google Sheets[/bold] (optional)")
        sa_path = typer.prompt("Path to google_service_account.json (Enter to skip)", default="", show_default=False)
        _copy_if_provided(sa_path, user_data_dir / "credentials" / "google_service_account.json")
        sheet_id = typer.prompt("Existing GOOGLE_SHEET_ID (Enter to auto-create later)", default="", show_default=False).strip()
        if sheet_id:
            env_updates["GOOGLE_SHEET_ID"] = sheet_id
        worksheet = typer.prompt("GOOGLE_SHEET_WORKSHEET", default="Jobs").strip()
        if worksheet:
            env_updates["GOOGLE_SHEET_WORKSHEET"] = worksheet

        console.print("\n[bold]4b. Gmail OAuth[/bold] (optional)")
        gmail_path = typer.prompt("Path to gmail_oauth_client.json (Enter to skip)", default="", show_default=False)
        _copy_if_provided(gmail_path, user_data_dir / "credentials" / "gmail_oauth_client.json")

        console.print("\n[bold]4c. Telegram Bot[/bold] (optional)")
        tg_token = typer.prompt("TELEGRAM_BOT_TOKEN (Enter to skip)", default="", show_default=False).strip()
        tg_chat = typer.prompt("TELEGRAM_CHAT_ID (Enter to skip)", default="", show_default=False).strip()
        if tg_token:
            env_updates["TELEGRAM_BOT_TOKEN"] = tg_token
        if tg_chat:
            env_updates["TELEGRAM_CHAT_ID"] = tg_chat

    # 5. Runtime, Safety & Server Settings (all have sensible defaults)
    if typer.confirm("\nCustomize runtime, safety & dashboard settings (intervals, match score, host/port)?", default=False):
        env_updates["SEARCH_INTERVAL_MINUTES"] = str(typer.prompt("SEARCH_INTERVAL_MINUTES", default=30, type=int))
        env_updates["MIN_MATCH_SCORE"] = str(typer.prompt("MIN_MATCH_SCORE (0-100)", default=55, type=int))
        env_updates["MAX_APPLICATIONS_PER_CYCLE"] = str(typer.prompt("MAX_APPLICATIONS_PER_CYCLE", default=10, type=int))
        env_updates["REQUIRE_EXPLICIT_CONFIRMATION"] = "true" if typer.confirm("REQUIRE_EXPLICIT_CONFIRMATION?", default=True) else "false"
        env_updates["AUTO_APPLY_ENABLED"] = "true" if typer.confirm("AUTO_APPLY_ENABLED?", default=False) else "false"
        env_updates["API_HOST"] = typer.prompt("API_HOST", default="127.0.0.1").strip()
        env_updates["API_PORT"] = str(typer.prompt("API_PORT", default=8080, type=int))
        env_updates["LOG_LEVEL"] = typer.prompt("LOG_LEVEL", default="INFO").strip()

    if env_updates:
        update_env_file(env_path, env_updates)

    console.print(
        Panel.fit(
            "[bold green]Setup complete![/bold green]\n\n"
            "Recommended next steps:\n"
            "  1. [cyan]rolvez doctor[/cyan]       — verify config, DB, and credentials\n"
            "  2. [cyan]rolvez search-once[/cyan]  — run your first job discovery cycle\n"
            "  3. [cyan]rolvez run[/cyan]          — launch the dashboard & scheduler",
            title="Ready to Run",
        )
    )


async def _check_database(database_url: str) -> tuple[bool, str]:
    """Verify database connectivity with a lightweight `SELECT 1`."""
    db: JobDatabase | None = None
    try:
        db = JobDatabase(database_url)
        async with db.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True, f"Connected ({db.engine.dialect.name})"
    except Exception as exc:
        return False, f"Connection failed: {exc}"
    finally:
        if db is not None:
            await db.engine.dispose()


def run_doctor(project_root: Path = PROJECT_ROOT, settings: Settings | None = None) -> tuple[bool, list[DoctorCheck]]:
    """Run preflight checks on `.env`, `user_data/`, DB, resume, and optional integrations."""
    cfg = settings or Settings()
    env_file = project_root / ".env"
    user_data_dir = cfg.user_data_path

    checks: list[DoctorCheck] = []
    checks.append(
        DoctorCheck(
            name=".env file",
            status="OK" if env_file.exists() else "FAIL",
            detail=str(env_file) if env_file.exists() else "Missing (.env). Run `rolvez init`.",
            required=True,
        )
    )

    missing_yamls = [
        name
        for name in ("candidate_profile.yaml", "search_preferences.yaml", "companies.yaml", "prompts.yaml")
        if not (user_data_dir / name).exists()
    ]
    checks.append(
        DoctorCheck(
            name="user_data/ YAMLs",
            status="OK" if not missing_yamls else "FAIL",
            detail=f"All core YAMLs present in {user_data_dir}"
            if not missing_yamls
            else f"Missing: {', '.join(missing_yamls)}. Run `rolvez init`.",
            required=True,
        )
    )

    if (cfg.llm_provider or "gemini").strip().lower() == "ollama":
        ol_ok, ol_detail = _check_ollama(cfg.ollama_base_url, cfg.ollama_model)
        checks.append(
            DoctorCheck(
                name="Ollama Local LLM",
                status="OK" if ol_ok else "FAIL",
                detail=ol_detail,
                required=True,
            )
        )
    else:
        gemini_ok = not is_placeholder(cfg.gemini_api_key)
        checks.append(
            DoctorCheck(
                name="Gemini API Key",
                status="OK" if gemini_ok else "FAIL",
                detail=f"Configured ({cfg.gemini_model})" if gemini_ok else "GEMINI_API_KEY not set in .env (or set LLM_PROVIDER=ollama)",
                required=True,
            )
        )

    db_ok, db_detail = asyncio.run(_check_database(cfg.database_url))
    checks.append(
        DoctorCheck(
            name="Database",
            status="OK" if db_ok else "FAIL",
            detail=db_detail,
            required=True,
        )
    )

    resume_path = user_data_dir / "resume.pdf"
    checks.append(
        DoctorCheck(
            name="Resume PDF",
            status="OK" if resume_path.exists() else "WARN",
            detail=str(resume_path) if resume_path.exists() else "Optional for scraping, recommended at user_data/resume.pdf",
            required=False,
        )
    )

    sa_path = cfg.service_account_path
    checks.append(
        DoctorCheck(
            name="Google Sheets (optional)",
            status="OK" if sa_path.exists() else "WARN",
            detail="Service account JSON found" if sa_path.exists() else "Not configured (local DB/dashboard still works)",
            required=False,
        )
    )

    gmail_client = cfg.gmail_oauth_credentials_path
    gmail_token = cfg.gmail_token_path
    if gmail_client.exists() and gmail_token.exists():
        gmail_status, gmail_detail = "OK", "OAuth client + token ready"
    elif gmail_client.exists():
        gmail_status, gmail_detail = "WARN", "Client JSON found; run `rolvez auth-gmail` to authorize"
    else:
        gmail_status, gmail_detail = "WARN", "Not configured (manual apply links still work)"
    checks.append(DoctorCheck(name="Gmail OAuth (optional)", status=gmail_status, detail=gmail_detail, required=False))

    tg_ok = not is_placeholder(cfg.telegram_bot_token) and not is_placeholder(cfg.telegram_chat_id)
    checks.append(
        DoctorCheck(
            name="Telegram Bot (optional)",
            status="OK" if tg_ok else "WARN",
            detail="Bot token & chat ID configured" if tg_ok else "Not configured (optional)",
            required=False,
        )
    )

    table = Table(title="Rolvez Preflight Check (rolvez doctor)")
    table.add_column("Check", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Details")

    color_map = {"OK": "green", "WARN": "yellow", "FAIL": "red"}
    for c in checks:
        color = color_map.get(c.status, "white")
        table.add_row(c.name, f"[{color}]{c.status}[/{color}]", c.detail)

    console.print(table)
    all_required_ok = all(c.status == "OK" for c in checks if c.required)
    return all_required_ok, checks
