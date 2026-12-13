"""Tests for first-time setup wizard (`rolvez init`) and preflight diagnostics (`rolvez doctor`)."""

from __future__ import annotations

from pathlib import Path

import yaml

from job_agent.config import Settings
from job_agent.setup_wizard import (
    apply_profile_to_yamls,
    ensure_user_data_scaffold,
    is_placeholder,
    run_doctor,
    run_init_wizard,
    update_env_file,
)


def _create_template_repo(tmp_path: Path) -> Path:
    (tmp_path / ".env.example").write_text(
        "# Comment\nGEMINI_API_KEY=your_gemini_api_key_here\nDATABASE_URL=postgresql://localhost/db\n",
        encoding="utf-8",
    )
    ex = tmp_path / "user_data.example"
    (ex / "credentials").mkdir(parents=True)
    (ex / "candidate_profile.yaml").write_text("name: Your Name\nemail: you@example.com\n", encoding="utf-8")
    (ex / "search_preferences.yaml").write_text("target_roles:\n  - AI Engineer\n", encoding="utf-8")
    (ex / "companies.yaml").write_text("companies: []\n", encoding="utf-8")
    (ex / "prompts.yaml").write_text("draft: hello\n", encoding="utf-8")
    (ex / "credentials" / "gmail_oauth_client.example.json").write_text("{}", encoding="utf-8")
    return tmp_path


def test_scaffold_preserves_existing_and_skips_example_json(tmp_path: Path) -> None:
    root = _create_template_repo(tmp_path)
    res1 = ensure_user_data_scaffold(project_root=root)
    assert (root / ".env").exists()
    assert (root / "user_data" / "candidate_profile.yaml").exists()
    assert not (root / "user_data" / "credentials" / "gmail_oauth_client.example.json").exists()
    assert len(res1["created"]) >= 5

    # Modify a user file and verify second run does not overwrite it
    cp = root / "user_data" / "candidate_profile.yaml"
    cp.write_text("name: Alice\n", encoding="utf-8")
    res2 = ensure_user_data_scaffold(project_root=root, force=False)
    assert "Alice" in cp.read_text(encoding="utf-8")
    assert str(cp) in res2["skipped"]


def test_update_env_file_preserves_comments_and_appends(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("# Header\nGEMINI_API_KEY=old_key\nOTHER=1\n", encoding="utf-8")

    update_env_file(env_path, {"GEMINI_API_KEY": "new_key", "NEW_VAR": "abc"})
    text = env_path.read_text(encoding="utf-8")
    assert "# Header" in text
    assert "GEMINI_API_KEY=new_key" in text
    assert "OTHER=1" in text
    assert "NEW_VAR=abc" in text


def test_apply_profile_to_yamls(tmp_path: Path) -> None:
    root = _create_template_repo(tmp_path)
    ensure_user_data_scaffold(project_root=root)

    apply_profile_to_yamls(
        root / "user_data",
        {
            "name": "Riya Sharma",
            "email": "riya@example.org",
            "core_skills": ["Python", "FastAPI"],
            "target_roles": ["Backend Engineer"],
            "role_keywords": ["Backend", "FastAPI"],
        },
    )

    cp = yaml.safe_load((root / "user_data" / "candidate_profile.yaml").read_text(encoding="utf-8"))
    sp = yaml.safe_load((root / "user_data" / "search_preferences.yaml").read_text(encoding="utf-8"))
    assert cp["name"] == "Riya Sharma"
    assert cp["core_skills"] == ["Python", "FastAPI"]
    assert sp["target_roles"] == ["Backend Engineer"]
    assert sp["role_keywords"] == ["backend", "fastapi"]


def test_init_non_interactive_and_doctor(tmp_path: Path) -> None:
    root = _create_template_repo(tmp_path)
    run_init_wizard(project_root=root, non_interactive=True)

    env_text = (root / ".env").read_text(encoding="utf-8")
    assert "sqlite+aiosqlite:///./user_data/data/job_agent.db" in env_text
    assert is_placeholder("your_gemini_api_key_here")

    # Doctor should fail while GEMINI_API_KEY is still a placeholder
    sqlite_path = root / "user_data" / "data" / "job_agent.db"
    cfg_missing_key = Settings(
        _env_file=None,
        user_data_dir=str(root / "user_data"),
        gemini_api_key="your_gemini_api_key_here",
        database_url=f"sqlite+aiosqlite:///{sqlite_path}",
    )
    ok_bad, _ = run_doctor(project_root=root, settings=cfg_missing_key)
    assert ok_bad is False

    # Doctor should pass once GEMINI_API_KEY is configured (optional integrations remain WARN)
    cfg_ok = Settings(
        _env_file=None,
        user_data_dir=str(root / "user_data"),
        gemini_api_key="AIzaSyDummyValidKey123",
        database_url=f"sqlite+aiosqlite:///{sqlite_path}",
    )
    ok_good, checks = run_doctor(project_root=root, settings=cfg_ok)
    assert ok_good is True
    assert any(c.name == "Database" and c.status == "OK" for c in checks)
