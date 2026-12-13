"""Tests for local Ollama LLM provider integration and doctor checks."""

from __future__ import annotations

from pathlib import Path

import httpx
import respx
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from pydantic import BaseModel

from job_agent.config import Settings
from job_agent.llm import GeminiClient, OllamaChatModel
from job_agent.setup_wizard import ensure_user_data_scaffold, run_doctor, run_init_wizard


class _SampleSchema(BaseModel):
    score: int
    reason: str


@respx.mock
async def test_ollama_generate_text_and_structured() -> None:
    route = respx.post("http://localhost:11434/api/chat").mock(
        side_effect=[
            httpx.Response(200, json={"message": {"content": "Hello from local Qwen!"}}),
            httpx.Response(200, json={"message": {"content": '```json\n{"score": 88, "reason": "Strong Python"}\n```'}}),
        ]
    )

    cfg = Settings(
        _env_file=None,
        llm_provider="ollama",
        ollama_base_url="http://localhost:11434",
        ollama_model="qwen2.5:3b",
    )
    client = GeminiClient(settings=cfg)
    assert client.is_ollama is True
    assert client.is_configured is True
    assert client.has_web_grounding is False

    txt = await client.generate_text("Say hi")
    assert txt == "Hello from local Qwen!"

    parsed = await client.generate_structured("Score candidate", _SampleSchema)
    assert parsed.score == 88
    assert parsed.reason == "Strong Python"

    summary, urls = await client.search_web_grounded("python jobs")
    assert summary == "" and urls == []
    assert route.call_count == 2


@respx.mock
async def test_ollama_langchain_bind_tools() -> None:
    respx.post("http://localhost:11434/api/chat").mock(
        return_value=httpx.Response(
            200,
            json={
                "message": {
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "get_count", "arguments": {"status": "pending"}}}
                    ],
                }
            },
        )
    )

    @tool
    def get_count(status: str) -> str:
        """Get count of jobs by status."""
        return status

    cfg = Settings(_env_file=None, llm_provider="ollama", ollama_model="qwen2.5:3b")
    lc_model = GeminiClient(settings=cfg).get_langchain_llm()
    assert isinstance(lc_model, OllamaChatModel)

    bound = lc_model.bind_tools([get_count])
    ai_msg = await bound.ainvoke([HumanMessage(content="How many pending jobs?")])
    assert ai_msg.tool_calls
    assert ai_msg.tool_calls[0]["name"] == "get_count"
    assert ai_msg.tool_calls[0]["args"] == {"status": "pending"}


@respx.mock
def test_doctor_checks_ollama_tags(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text("LLM_PROVIDER=ollama\n", encoding="utf-8")
    ex = tmp_path / "user_data.example"
    ex.mkdir()
    for name in ("candidate_profile.yaml", "search_preferences.yaml", "companies.yaml", "prompts.yaml"):
        (ex / name).write_text("ok: true\n", encoding="utf-8")
    ensure_user_data_scaffold(project_root=tmp_path)

    respx.get("http://localhost:11434/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": "qwen2.5:3b"}]})
    )
    sqlite_path = tmp_path / "user_data" / "data" / "job_agent.db"
    cfg = Settings(
        _env_file=None,
        user_data_dir=str(tmp_path / "user_data"),
        llm_provider="ollama",
        ollama_base_url="http://localhost:11434",
        ollama_model="qwen2.5:3b",
        database_url=f"sqlite+aiosqlite:///{sqlite_path}",
    )
    ok, checks = run_doctor(project_root=tmp_path, settings=cfg)
    assert ok is True
    assert any(c.name == "LLM Provider & Model" and "qwen2.5:3b" in c.detail for c in checks)
    assert any(c.name == "Ollama Local LLM" and c.status == "OK" for c in checks)


def test_init_non_interactive_with_ollama_flags(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text("LLM_PROVIDER=gemini\nOLLAMA_MODEL=qwen2.5:3b\n", encoding="utf-8")
    ex = tmp_path / "user_data.example"
    ex.mkdir()
    for name in ("candidate_profile.yaml", "search_preferences.yaml", "companies.yaml", "prompts.yaml"):
        (ex / name).write_text("ok: true\n", encoding="utf-8")

    run_init_wizard(
        project_root=tmp_path,
        non_interactive=True,
        provider_opt="ollama",
        model_opt="llama3.2:3b",
    )
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "LLM_PROVIDER=ollama" in env_text
    assert "OLLAMA_MODEL=llama3.2:3b" in env_text
    assert "OLLAMA_REASONING_MODEL=llama3.2:3b" in env_text


@respx.mock
def test_doctor_shows_ollama_setup_steps_when_model_missing(tmp_path: Path, capsys) -> None:
    (tmp_path / ".env.example").write_text("LLM_PROVIDER=ollama\n", encoding="utf-8")
    ex = tmp_path / "user_data.example"
    ex.mkdir()
    for name in ("candidate_profile.yaml", "search_preferences.yaml", "companies.yaml", "prompts.yaml"):
        (ex / name).write_text("ok: true\n", encoding="utf-8")
    ensure_user_data_scaffold(project_root=tmp_path)

    respx.get("http://localhost:11434/api/tags").mock(
        return_value=httpx.Response(200, json={"models": []})
    )
    sqlite_path = tmp_path / "user_data" / "data" / "job_agent.db"
    cfg = Settings(
        _env_file=None,
        user_data_dir=str(tmp_path / "user_data"),
        llm_provider="ollama",
        ollama_base_url="http://localhost:11434",
        ollama_model="qwen2.5:3b",
        database_url=f"sqlite+aiosqlite:///{sqlite_path}",
    )
    ok, _ = run_doctor(project_root=tmp_path, settings=cfg)
    assert ok is False
    out = capsys.readouterr().out
    assert "ollama pull qwen2.5:3b" in out
