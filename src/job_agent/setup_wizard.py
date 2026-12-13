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


def _read_env_dict(env_path: Path) -> dict[str, str]:
    """Parse existing `.env` key=value pairs without modifying comments."""
    if not env_path.exists():
        return {}
    data: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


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
        return False, f"Ollama unreachable at {base_url} ({exc})"

    matched = any(m == model or m.startswith(f"{model}:") or model.startswith(f"{m}:") for m in models if m)
    if not matched:
        return False, f"Ollama running, but `{model}` is not pulled yet"
    return True, f"Ollama ready ({model} at {base_url})"


def _print_ollama_setup_steps(model: str, reachable: bool) -> None:
    """Print step-by-step instructions to install/start Ollama and pull the model."""
    if not reachable:
        body = (
            "1. Install Ollama (if not installed):\n"
            "   - Linux:   [cyan]curl -fsSL https://ollama.com/install.sh | sh[/cyan]\n"
            "   - Win/Mac: [cyan]https://ollama.com/download[/cyan]\n"
            "2. Start the Ollama server:\n"
            "   [cyan]ollama serve[/cyan]  (or open the Ollama desktop app)\n"
            f"3. Pull the model:\n"
            f"   [cyan]ollama pull {model}[/cyan]\n"
            "4. Verify:\n"
            "   [cyan]rolvez doctor[/cyan]"
        )
    else:
        body = (
            f"1. Pull the missing model:\n"
            f"   [cyan]ollama pull {model}[/cyan]\n"
            "2. Verify:\n"
            "   [cyan]rolvez doctor[/cyan]"
        )
    console.print(Panel.fit(body, title="How to Set Up Ollama"))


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
    provider_opt: str | None = None,
    model_opt: str | None = None,
    db_opt: str | None = None,
) -> None:
    """Run the interactive (or `--non-interactive`) first-time setup wizard."""
    user_data_dir = project_root / "user_data"
    env_path = project_root / ".env"
    existing_env = _read_env_dict(env_path)
    scaffold = ensure_user_data_scaffold(project_root=project_root, user_data_dir=user_data_dir, force=force)

    default_provider = (provider_opt or existing_env.get("LLM_PROVIDER") or "gemini").strip().lower()
    if default_provider not in ("gemini", "ollama"):
        default_provider = "gemini"
    default_gemini_model = (
        model_opt if (model_opt and default_provider == "gemini") else existing_env.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
    )
    default_ollama_url = existing_env.get("OLLAMA_BASE_URL") or "http://localhost:11434"
    default_ollama_model = (
        model_opt if (model_opt and default_provider == "ollama") else existing_env.get("OLLAMA_MODEL") or "qwen2.5:3b"
    )
    default_db = (db_opt or ("postgres" if "postgresql" in existing_env.get("DATABASE_URL", "") else "sqlite")).strip().lower()

    if non_interactive:
        db_url = (
            existing_env.get("DATABASE_URL") or "postgresql+asyncpg://postgres:postgres@localhost:5432/job_agent"
            if default_db == "postgres"
            else "sqlite+aiosqlite:///./user_data/data/job_agent.db"
        )
        updates = {"LLM_PROVIDER": default_provider, "DATABASE_URL": db_url}
        if default_provider == "ollama":
            updates["OLLAMA_BASE_URL"] = default_ollama_url
            updates["OLLAMA_MODEL"] = default_ollama_model
            updates["OLLAMA_REASONING_MODEL"] = default_ollama_model
            next_hint = f"Pull model with [cyan]ollama pull {default_ollama_model}[/cyan]"
        else:
            updates["GEMINI_MODEL"] = default_gemini_model
            updates["GEMINI_REASONING_MODEL"] = default_gemini_model
            next_hint = "Add [cyan]GEMINI_API_KEY[/cyan] in [cyan].env[/cyan]"
        update_env_file(env_path, updates)
        console.print(
            Panel.fit(
                f"[bold green]Rolvez workspace scaffolded[/bold green]\n"
                f"Created: {len(scaffold['created'])} file(s) | Existing kept: {len(scaffold['skipped'])}\n"
                f"LLM Provider: [cyan]{default_provider}[/cyan] ([cyan]{default_ollama_model if default_provider == 'ollama' else default_gemini_model}[/cyan])\n"
                f"Database: [cyan]{db_url}[/cyan]\n\n"
                f"Next: {next_hint}, copy your [cyan]resume.pdf[/cyan] to [cyan]user_data/resume.pdf[/cyan], "
                f"then run [bold].venv/bin/rolvez doctor[/bold] and [bold].venv/bin/rolvez run[/bold].",
                title="rolvez init --non-interactive",
            )
        )
        return

    console.print(
        Panel.fit(
            "Welcome to [bold cyan]Rolvez[/bold cyan]! Press [bold]Enter[/bold] on any prompt to accept the shown [cyan]default[/cyan].",
            title="Rolvez First-Time Setup",
        )
    )

    env_updates: dict[str, str] = {}
    state: dict[str, Any] = {
        "provider": default_provider,
        "gemini_key": "" if is_placeholder(existing_env.get("GEMINI_API_KEY", "")) else existing_env.get("GEMINI_API_KEY", ""),
        "gemini_model": default_gemini_model,
        "ollama_url": default_ollama_url,
        "ollama_model": default_ollama_model,
        "db_url": existing_env.get("DATABASE_URL") or "sqlite+aiosqlite:///./user_data/data/job_agent.db",
        "name": "",
        "email": "",
        "roles": "",
        "has_resume": (user_data_dir / "resume.pdf").exists(),
        "sheets": (user_data_dir / "credentials" / "google_service_account.json").exists(),
        "gmail": (user_data_dir / "credentials" / "gmail_oauth_client.json").exists(),
        "telegram": bool(existing_env.get("TELEGRAM_BOT_TOKEN")) and not is_placeholder(existing_env.get("TELEGRAM_BOT_TOKEN")),
    }

    def _prompt_llm() -> None:
        console.print("\n[bold]1. LLM Provider & Model[/bold]")
        console.print(
            f"  [1] Google Gemini (Cloud API — https://aistudio.google.com/apikey)"
            f"{'  [cyan](default)[/cyan]' if state['provider'] == 'gemini' else ''}"
        )
        console.print(
            f"  [2] Ollama (Local offline LLM — recommended `qwen2.5:3b` for 8 GB RAM laptops)"
            f"{'  [cyan](default)[/cyan]' if state['provider'] == 'ollama' else ''}"
        )
        llm_choice = typer.prompt(
            "Choose LLM provider [1=Gemini, 2=Ollama]",
            default="2" if state["provider"] == "ollama" else "1",
            show_default=True,
        ).strip()
        if llm_choice == "2" or llm_choice.lower() == "ollama":
            state["provider"] = "ollama"
            env_updates["LLM_PROVIDER"] = "ollama"
            state["ollama_model"] = typer.prompt(
                "OLLAMA_MODEL (8 GB RAM Ryzen 5 U: qwen2.5:3b ~1.9GB | llama3.2:3b | qwen2.5:1.5b)",
                default=state["ollama_model"],
                show_default=True,
            ).strip()
            env_updates["OLLAMA_BASE_URL"] = state["ollama_url"]
            env_updates["OLLAMA_MODEL"] = state["ollama_model"]
            env_updates["OLLAMA_REASONING_MODEL"] = existing_env.get("OLLAMA_REASONING_MODEL") or state["ollama_model"]
            ok_ol, msg_ol = _check_ollama(state["ollama_url"], state["ollama_model"])
            if ok_ol:
                console.print(f"[green]{msg_ol}[/green]")
            else:
                console.print(f"[yellow]{msg_ol}[/yellow]")
                _print_ollama_setup_steps(state["ollama_model"], reachable="Ollama running" in msg_ol)
        else:
            state["provider"] = "gemini"
            env_updates["LLM_PROVIDER"] = "gemini"
            key_hint = f"configured ({state['gemini_key'][:6]}...)" if state["gemini_key"] else "blank to skip"
            entered_key = typer.prompt(
                f"GEMINI_API_KEY (Enter keeps {key_hint})",
                default="",
                show_default=False,
            ).strip()
            if entered_key:
                state["gemini_key"] = entered_key
            if state["gemini_key"]:
                env_updates["GEMINI_API_KEY"] = state["gemini_key"]
            state["gemini_model"] = typer.prompt("GEMINI_MODEL", default=state["gemini_model"], show_default=True).strip()
            env_updates["GEMINI_MODEL"] = state["gemini_model"]
            env_updates["GEMINI_REASONING_MODEL"] = existing_env.get("GEMINI_REASONING_MODEL") or state["gemini_model"]

    def _prompt_db() -> None:
        console.print("\n[bold]2. Database[/bold]")
        cur_pg = "postgresql" in state["db_url"]
        console.print(f"  [1] SQLite (zero-config local file){'  [cyan](default)[/cyan]' if not cur_pg else ''}")
        console.print(f"  [2] PostgreSQL (local or Docker){'  [cyan](default)[/cyan]' if cur_pg else ''}")
        db_choice = typer.prompt(
            "Choose database [1=SQLite, 2=PostgreSQL]",
            default="2" if cur_pg else "1",
            show_default=True,
        ).strip()
        if db_choice == "2" or db_choice.lower() in ("postgres", "postgresql"):
            state["db_url"] = typer.prompt(
                "DATABASE_URL",
                default=state["db_url"] if cur_pg else "postgresql+asyncpg://postgres:postgres@localhost:5432/job_agent",
                show_default=True,
            ).strip()
        else:
            state["db_url"] = "sqlite+aiosqlite:///./user_data/data/job_agent.db"
        env_updates["DATABASE_URL"] = state["db_url"]

    def _prompt_profile() -> None:
        console.print("\n[bold]3. Resume & Candidate Profile[/bold]")
        resume_dest = user_data_dir / "resume.pdf"
        resume_hint = str(resume_dest) if resume_dest.exists() else ""
        resume_input = typer.prompt(
            "Path to your resume.pdf (Enter to skip)",
            default=resume_hint,
            show_default=bool(resume_hint),
        )
        state["has_resume"] = resume_dest.exists() or _copy_if_provided(resume_input, resume_dest)

        extracted: dict[str, Any] | None = None
        can_autofill = state["has_resume"] and (
            (state["provider"] == "gemini" and bool(state["gemini_key"])) or state["provider"] == "ollama"
        )
        if can_autofill and typer.confirm(
            f"Auto-fill candidate_profile.yaml & search_preferences.yaml from resume.pdf using {state['provider']}?",
            default=True,
        ):
            with console.status("Extracting profile from resume.pdf..."):
                extracted = extract_profile_from_resume(
                    resume_dest,
                    api_key=state["gemini_key"],
                    model=state["ollama_model"] if state["provider"] == "ollama" else state["gemini_model"],
                    provider=state["provider"],
                    ollama_base_url=state["ollama_url"],
                )
            if extracted:
                apply_profile_to_yamls(user_data_dir, extracted)
                state["name"] = str(extracted.get("name") or "")
                state["email"] = str(extracted.get("email") or "")
                state["roles"] = ", ".join(extracted.get("target_roles") or [])
                console.print(f"[green]Auto-filled profile for:[/green] {state['name'] or 'Candidate'}")
            else:
                console.print("[yellow]Could not auto-fill from resume; falling back to quick prompts.[/yellow]")

        if not extracted:
            name = typer.prompt("Your full name (Enter to keep default)", default=state["name"], show_default=bool(state["name"])).strip()
            email = typer.prompt("Your email (Enter to keep default)", default=state["email"], show_default=bool(state["email"])).strip()
            roles_raw = typer.prompt("Target roles, comma-separated (Enter to keep defaults)", default=state["roles"], show_default=bool(state["roles"])).strip()
            manual_data: dict[str, Any] = {}
            if name:
                state["name"] = name
                manual_data["name"] = name
                env_updates["EMAIL_FROM_NAME"] = name
            if email:
                state["email"] = email
                manual_data["email"] = email
                env_updates["GMAIL_SENDER_EMAIL"] = email
                env_updates["GOOGLE_SHARE_EMAIL"] = email
            if roles_raw:
                state["roles"] = roles_raw
                roles = [r.strip() for r in roles_raw.split(",") if r.strip()]
                manual_data["target_roles"] = roles
                manual_data["role_keywords"] = [r.lower() for r in roles]
            if manual_data:
                apply_profile_to_yamls(user_data_dir, manual_data)
        else:
            if state["name"]:
                env_updates.setdefault("EMAIL_FROM_NAME", state["name"])
            if state["email"]:
                env_updates.setdefault("GMAIL_SENDER_EMAIL", state["email"])
                env_updates.setdefault("GOOGLE_SHARE_EMAIL", state["email"])

    def _prompt_integrations() -> None:
        console.print("\n[bold]4a. Google Sheets[/bold] (optional)")
        sa_dest = user_data_dir / "credentials" / "google_service_account.json"
        sa_path = typer.prompt("Path to google_service_account.json (Enter to skip)", default="", show_default=False)
        state["sheets"] = _copy_if_provided(sa_path, sa_dest) or sa_dest.exists()
        sheet_id = typer.prompt("Existing GOOGLE_SHEET_ID (Enter to auto-create later)", default="", show_default=False).strip()
        if sheet_id:
            env_updates["GOOGLE_SHEET_ID"] = sheet_id

        console.print("\n[bold]4b. Gmail OAuth[/bold] (optional)")
        gm_dest = user_data_dir / "credentials" / "gmail_oauth_client.json"
        gmail_path = typer.prompt("Path to gmail_oauth_client.json (Enter to skip)", default="", show_default=False)
        state["gmail"] = _copy_if_provided(gmail_path, gm_dest) or gm_dest.exists()

        console.print("\n[bold]4c. Telegram Bot[/bold] (optional)")
        tg_token = typer.prompt("TELEGRAM_BOT_TOKEN (Enter to skip)", default="", show_default=False).strip()
        tg_chat = typer.prompt("TELEGRAM_CHAT_ID (Enter to skip)", default="", show_default=False).strip()
        if tg_token:
            env_updates["TELEGRAM_BOT_TOKEN"] = tg_token
        if tg_chat:
            env_updates["TELEGRAM_CHAT_ID"] = tg_chat
        state["telegram"] = bool(tg_token or (existing_env.get("TELEGRAM_BOT_TOKEN") and not is_placeholder(existing_env.get("TELEGRAM_BOT_TOKEN"))))

    _prompt_llm()
    _prompt_db()
    _prompt_profile()
    if not skip_optional and typer.confirm("\nConfigure optional integrations (Google Sheets, Gmail, Telegram) now?", default=False):
        _prompt_integrations()

    # Last-second step: confirm all entered configs & allow editing any section
    while True:
        review = Table(title="Review Your Configuration")
        review.add_column("Section", style="cyan")
        review.add_column("Entered / Active Config")
        if state["provider"] == "ollama":
            ol_ok, _ = _check_ollama(state["ollama_url"], state["ollama_model"])
            llm_summary = (
                f"ollama ({state['ollama_model']}) | url={state['ollama_url']} | "
                f"{'[green]model ready[/green]' if ol_ok else '[yellow]needs ollama pull/serve[/yellow]'}"
            )
        else:
            api_status = (
                f"[green]api_key=set ({state['gemini_key'][:6]}...)[/green]"
                if state["gemini_key"]
                else "[red]api_key=NOT SET[/red]"
            )
            llm_summary = f"gemini ({state['gemini_model']}) | {api_status}"
        review.add_row("1. LLM Provider & Model", llm_summary)
        review.add_row("2. Database", state["db_url"])
        review.add_row(
            "3. Resume & Profile",
            f"resume.pdf={'yes' if state['has_resume'] else 'no'} | name={state['name'] or '(default)'} | roles={state['roles'] or '(default)'}",
        )
        review.add_row(
            "4. Optional Integrations",
            f"Sheets={'yes' if state['sheets'] else 'no'} | Gmail={'yes' if state['gmail'] else 'no'} | Telegram={'yes' if state['telegram'] else 'no'}",
        )
        console.print()
        console.print(review)

        if typer.confirm("Confirm all entered configurations?", default=True):
            break
        edit_choice = typer.prompt(
            "Which section would you like to edit? [1=LLM, 2=Database, 3=Profile, 4=Integrations, 0=Done]",
            default="0",
            show_default=True,
        ).strip()
        if edit_choice == "1":
            _prompt_llm()
        elif edit_choice == "2":
            _prompt_db()
        elif edit_choice == "3":
            _prompt_profile()
        elif edit_choice == "4":
            _prompt_integrations()
        else:
            break

    if env_updates:
        update_env_file(env_path, env_updates)

    # Final step: option to view complete .env file or continue to finish
    if typer.confirm("\nView complete .env file before finishing?", default=False):
        env_contents = env_path.read_text(encoding="utf-8") if env_path.exists() else "(no .env file)"
        console.print(Panel(env_contents.rstrip(), title=str(env_path), border_style="cyan"))

    console.print(
        Panel.fit(
            "[bold green]Setup complete![/bold green]\n\n"
            "Run these commands next:\n"
            "  1. [cyan].venv/bin/rolvez doctor[/cyan]  — verify config, DB, and LLM connectivity\n"
            "  2. [cyan].venv/bin/rolvez run[/cyan]     — start the dashboard (http://127.0.0.1:8080) & scheduler\n"
            "  *(Re-run [cyan].venv/bin/rolvez init[/cyan] anytime to reconfigure)*\n\n"
            "Next steps & `.env` tips:\n"
            f"  • Edit [cyan]{env_path}[/cyan] to tune defaults (`SEARCH_INTERVAL_MINUTES`, `MIN_MATCH_SCORE`, `API_PORT`, `AUTO_APPLY_ENABLED`).\n"
            "  • Customize [cyan]user_data/companies.yaml[/cyan] & [cyan]user_data/search_preferences.yaml[/cyan] for your target companies/filters.\n"
            "  • If using Gmail or Google Sheets, run [cyan].venv/bin/rolvez auth-gmail[/cyan] / [cyan].venv/bin/rolvez init-sheet[/cyan].",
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

    provider_norm = (cfg.llm_provider or "gemini").strip().lower()
    if provider_norm == "ollama":
        checks.append(
            DoctorCheck(
                name="LLM Provider & Model",
                status="OK",
                detail=f"ollama | model={cfg.ollama_model} | reasoning={cfg.ollama_reasoning_model}",
                required=True,
            )
        )
        ol_ok, ol_detail = _check_ollama(cfg.ollama_base_url, cfg.ollama_model)
        if ol_ok and cfg.ollama_reasoning_model != cfg.ollama_model:
            r_ok, r_detail = _check_ollama(cfg.ollama_base_url, cfg.ollama_reasoning_model)
            if not r_ok:
                ol_ok, ol_detail = False, r_detail
        checks.append(
            DoctorCheck(
                name="Ollama Local LLM",
                status="OK" if ol_ok else "FAIL",
                detail=ol_detail,
                required=True,
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="LLM Provider & Model",
                status="OK",
                detail=f"gemini | model={cfg.gemini_model} | reasoning={cfg.gemini_reasoning_model}",
                required=True,
            )
        )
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
    for c in checks:
        if c.name == "Ollama Local LLM" and c.status != "OK":
            missing_model = (
                cfg.ollama_reasoning_model
                if cfg.ollama_reasoning_model in c.detail
                else cfg.ollama_model
            )
            _print_ollama_setup_steps(missing_model, reachable="Ollama running" in c.detail)
    all_required_ok = all(c.status == "OK" for c in checks if c.required)
    return all_required_ok, checks
