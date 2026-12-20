"""Tests for Alembic migrations: fresh DB, legacy DB, idempotency, and CLI."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from sqlalchemy import inspect

from job_agent.db import Base, JobDatabase

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TABLES = {"jobs", "scrape_failures", "capability_gaps", "api_usage_daily"}


async def _table_columns(db: JobDatabase) -> dict[str, set[str]]:
    async with db.engine.connect() as conn:
        return await conn.run_sync(
            lambda sync_conn: {
                name: {col["name"] for col in inspect(sync_conn).get_columns(name)}
                for name in inspect(sync_conn).get_table_names()
            }
        )


async def test_fresh_database_is_migrated_to_head(tmp_path: Path):
    db = JobDatabase(tmp_path / "fresh.db")
    await db.init()
    try:
        columns = await _table_columns(db)
        assert EXPECTED_TABLES <= set(columns)
        for table_name, table in Base.metadata.tables.items():
            assert columns[table_name] == set(table.columns.keys()), table_name
        assert "alembic_version" in columns
    finally:
        await db.dispose()

    con = sqlite3.connect(tmp_path / "fresh.db")
    try:
        assert con.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0001_initial",)
        ]
    finally:
        con.close()


async def test_init_is_idempotent(tmp_path: Path):
    db = JobDatabase(tmp_path / "twice.db")
    await db.init()
    await db.init()
    await db.dispose()


async def test_legacy_database_without_manual_status_is_upgraded(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE jobs (
            job_id VARCHAR(32) PRIMARY KEY, company VARCHAR(255) NOT NULL,
            title VARCHAR(255) NOT NULL, url TEXT NOT NULL,
            platform VARCHAR(64) NOT NULL, location VARCHAR(255) NOT NULL,
            job_type VARCHAR(32) NOT NULL, compensation_json JSON NOT NULL,
            posted_time VARCHAR(128) NOT NULL, discovered_at DATETIME NOT NULL,
            description TEXT NOT NULL, recruiter_contact VARCHAR(255) NOT NULL,
            recruiter_email VARCHAR(255) NOT NULL, skill_gap_json JSON NOT NULL,
            draft_json JSON NOT NULL, status VARCHAR(48) NOT NULL,
            confirmed BOOLEAN NOT NULL, confirmed_via VARCHAR(32) NOT NULL,
            telegram_message_id INTEGER, sheet_row_index INTEGER,
            result_notes TEXT NOT NULL
        )
        """
    )
    con.execute(
        "INSERT INTO jobs VALUES ('legacy1','Acme','Dev','https://example.com/1','web',"
        "'Remote','full_time','{}','2026-01-01','2026-01-01 00:00:00','', '', '', '{}','{}',"
        "'pending', 0, '', NULL, NULL, '')"
    )
    con.commit()
    con.close()

    db = JobDatabase(db_path)
    await db.init()
    await db.dispose()

    con = sqlite3.connect(db_path)
    try:
        column_names = {row[1] for row in con.execute("PRAGMA table_info(jobs)")}
        assert "manual_status" in column_names
        assert con.execute("SELECT job_id, manual_status FROM jobs").fetchall() == [
            ("legacy1", "")
        ]
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert EXPECTED_TABLES <= tables
    finally:
        con.close()


def test_alembic_cli_upgrade_and_downgrade(tmp_path: Path):
    db_path = tmp_path / "cli.db"
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        "PYTHONPATH": str(PROJECT_ROOT / "src")
        + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
    }

    def run_alembic(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )

    upgraded = run_alembic("upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr + upgraded.stdout
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert EXPECTED_TABLES <= tables
    finally:
        con.close()

    downgraded = run_alembic("downgrade", "base")
    assert downgraded.returncode == 0, downgraded.stderr + downgraded.stdout
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not (EXPECTED_TABLES & tables)
    finally:
        con.close()
