# Copyright (C) 2026 Sarang Ahlawat
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Typer CLI entrypoint for running the agent daemon, single searches, Sheet setup, and gap analysis."""

from __future__ import annotations

import asyncio

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from job_agent.agent.graph import JobAgentOrchestrator
from job_agent.config import get_settings
from job_agent.logging_config import setup_logging
from job_agent.setup_wizard import run_doctor, run_init_wizard

app = typer.Typer(help="Rolvez - AI Job Search & Outreach Agent CLI")
console = Console()


@app.callback()
def _init_logging() -> None:
    s = get_settings()
    setup_logging(s.log_level, s.log_file_path)


@app.command("init")
def init_cmd(
    non_interactive: bool = typer.Option(False, "--non-interactive", "-y", help="Scaffold .env and user_data/ with defaults without prompts."),
    force: bool = typer.Option(False, "--force", help="Overwrite existing .env and user_data/ template files."),
    skip_optional: bool = typer.Option(False, "--skip-optional", help="Skip optional Google Sheets, Gmail, and Telegram prompts."),
    provider: str | None = typer.Option(None, "--provider", help="LLM provider: 'gemini' (default) or 'ollama'."),
    model: str | None = typer.Option(None, "--model", help="Override LLM model (e.g. 'qwen2.5:3b' for Ollama or 'gemini-3.5-flash-lite' for Gemini)."),
    db: str | None = typer.Option(None, "--db", help="Database backend: 'sqlite' (default) or 'postgres'."),
) -> None:
    """Interactive first-time setup wizard for .env, user_data/, LLM provider, database, resume, and credentials."""
    run_init_wizard(
        non_interactive=non_interactive,
        force=force,
        skip_optional=skip_optional,
        provider_opt=provider,
        model_opt=model,
        db_opt=db,
    )


@app.command("doctor")
def doctor_cmd() -> None:
    """Verify .env, user_data/, database connectivity, resume, and optional integration credentials."""
    ok, _ = run_doctor()
    if not ok:
        raise typer.Exit(code=1)


@app.command()
def run() -> None:
    """Start the 24/7 FastAPI + 30-min Scheduler + Google Sheet Poller + Telegram Bot daemon."""
    settings = get_settings()
    uvicorn.run("job_agent.main:app", host=settings.api_host, port=settings.api_port, reload=False)


@app.command("search-once")
def search_once(platform: list[str] = typer.Option(None, "--platform", "-p")) -> None:
    """Run one discovery, filtering, skill-gap, drafting, Sheet & Telegram cycle immediately."""

    async def _run() -> None:
        orch = JobAgentOrchestrator()
        res = await orch.run_discovery_cycle(platforms=platform or None)
        table = Table(title="Discovery Cycle Results")
        table.add_column("Job ID", style="cyan")
        table.add_column("Company")
        table.add_column("Role")
        table.add_column("Location")
        table.add_column("Score", justify="right")
        table.add_column("Channel")
        for j in res["enriched_jobs"]:
            table.add_row(
                j.job_id,
                j.company,
                j.title,
                j.location,
                str(j.skill_gap.match_score),
                j.draft.channel.value,
            )
        console.print(table)
        console.print(
            f"[green]Raw:[/green] {len(res['raw_jobs'])} | "
            f"[green]Queued:[/green] {len(res['enriched_jobs'])} | "
            f"[green]Sheet rows:[/green] {res['sheet_rows_added']} | "
            f"[green]Telegram sent:[/green] {res['telegram_sent']}"
        )

    asyncio.run(_run())


@app.command("apply-confirmed")
def apply_confirmed() -> None:
    """Poll Google Sheet & SQLite for confirmed jobs and apply to them."""

    async def _run() -> None:
        orch = JobAgentOrchestrator()
        outcomes = await orch.poll_and_apply_confirmed()
        if not outcomes:
            console.print("No newly confirmed jobs found.")
            return
        for o in outcomes:
            console.print(f"[{o.status.value}] {o.job_id} ({o.channel_used.value}): {o.message}")

    asyncio.run(_run())


@app.command("init-sheet")
def init_sheet() -> None:
    """Initialize Google Sheet headers, formatting, Confirmed checkboxes, and Manual Status dropdown."""

    async def _run() -> None:
        orch = JobAgentOrchestrator()
        url = await orch.sheets.ensure_initialized()
        console.print(f"[bold green]Google Sheet ready:[/bold green] {url}")

    asyncio.run(_run())


@app.command("sync-sheet")
def sync_sheet(overwrite_all: bool = typer.Option(False, "--overwrite-all")) -> None:
    """Run full two-way sync between Google Sheet and PostgreSQL."""

    async def _run() -> None:
        orch = JobAgentOrchestrator()
        res = await orch.sync_two_way(overwrite_all=overwrite_all)
        console.print(f"[bold green]Two-way Google Sheet <-> DB synced:[/bold green] {res}")

    asyncio.run(_run())


@app.command("auth-gmail")
def auth_gmail() -> None:
    """Authorize Google Cloud Gmail API (OAuth 2.0) once and save refresh token."""
    orch = JobAgentOrchestrator()
    token_path = asyncio.run(orch.gmail.authorize_interactive())
    console.print(f"[bold green]Gmail OAuth token saved:[/bold green] {token_path}")


@app.command("analyze-gaps")
def analyze_gaps() -> None:
    """Run the New Tool / Capability Gap Analyzer on recorded scraping & application failures."""

    async def _run() -> None:
        orch = JobAgentOrchestrator()
        await orch.db.init()
        specs = await orch.analyzer.analyze_agent_capability_gaps()
        if not specs:
            console.print("No capability gaps detected yet.")
            return
        table = Table(title="New Tool / Connector Requirement Analysis")
        table.add_column("Priority")
        table.add_column("Platform")
        table.add_column("Proposed Tool")
        table.add_column("Capability")
        for s in specs:
            table.add_row(s.priority, s.source_platform, s.proposed_tool_name, s.proposed_capability)
        console.print(table)

    asyncio.run(_run())


@app.command("chat")
def chat(prompt: str) -> None:
    """Ask the LangGraph Gemini agent to execute tools or summarize job search status."""

    async def _run() -> None:
        orch = JobAgentOrchestrator()
        await orch.db.init()
        reply = await orch.ask_interactive_agent(prompt)
        console.print(reply)

    asyncio.run(_run())


if __name__ == "__main__":
    app()
