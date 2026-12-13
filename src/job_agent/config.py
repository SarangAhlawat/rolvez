"""Application settings loaded from environment variables and YAML config files."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime settings sourced from `.env` and environment variables."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Personal User Data Space
    user_data_dir: str = Field(default="./user_data", alias="USER_DATA_DIR")

    # LLM Provider ("gemini" or "ollama")
    llm_provider: str = Field(default="gemini", alias="LLM_PROVIDER")

    # Gemini
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3.5-flash-lite", alias="GEMINI_MODEL")
    gemini_reasoning_model: str = Field(default="gemini-3.5-flash-lite", alias="GEMINI_REASONING_MODEL")

    # Ollama (Local LLM — recommended for 8 GB RAM laptops: qwen2.5:3b)
    ollama_base_url: str = Field(default="http://localhost:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="qwen2.5:3b", alias="OLLAMA_MODEL")
    ollama_reasoning_model: str = Field(default="qwen2.5:3b", alias="OLLAMA_REASONING_MODEL")

    # PostgreSQL / SQLAlchemy Async
    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/job_agent",
        alias="DATABASE_URL",
    )

    # Google Sheets (Service Account)
    google_service_account_file: str = Field(
        default="./user_data/credentials/google_service_account.json",
        alias="GOOGLE_SERVICE_ACCOUNT_FILE",
    )
    google_sheet_id: str = Field(default="", alias="GOOGLE_SHEET_ID")
    google_sheet_worksheet: str = Field(default="Jobs", alias="GOOGLE_SHEET_WORKSHEET")
    google_share_email: str = Field(default="", alias="GOOGLE_SHARE_EMAIL")

    # Google Cloud Gmail API (OAuth 2.0)
    gmail_oauth_credentials_file: str = Field(
        default="./user_data/credentials/gmail_oauth_client.json",
        alias="GMAIL_OAUTH_CREDENTIALS_FILE",
    )
    gmail_token_file: str = Field(
        default="./user_data/credentials/gmail_token.json",
        alias="GMAIL_TOKEN_FILE",
    )
    gmail_sender_email: str = Field(default="", alias="GMAIL_SENDER_EMAIL")
    email_from_name: str = Field(default="Job Applicant", alias="EMAIL_FROM_NAME")

    # Telegram
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")

    # Application Safety Gate
    require_explicit_confirmation: bool = Field(default=True, alias="REQUIRE_EXPLICIT_CONFIRMATION")
    auto_apply_enabled: bool = Field(default=False, alias="AUTO_APPLY_ENABLED")

    # Scheduling & Limits
    search_interval_minutes: int = Field(default=30, alias="SEARCH_INTERVAL_MINUTES")
    sheet_poll_interval_seconds: int = Field(default=60, alias="SHEET_POLL_INTERVAL_SECONDS")
    usd_to_inr_rate: float = Field(default=85.0, alias="USD_TO_INR_RATE")
    min_match_score: int = Field(default=55, alias="MIN_MATCH_SCORE")
    max_applications_per_cycle: int = Field(default=10, alias="MAX_APPLICATIONS_PER_CYCLE")

    # API Quota Soft Limits & Reminders (aligned with Gemini 3.5 Flash Lite Free Tier: 15 RPM, 250K TPM, 500 RPD, 1500 Search RPD)
    gemini_rpm_limit: int = Field(default=12, alias="GEMINI_RPM_LIMIT")
    gemini_tpm_limit: int = Field(default=220000, alias="GEMINI_TPM_LIMIT")
    gemini_daily_soft_limit: int = Field(default=500, alias="GEMINI_DAILY_SOFT_LIMIT")
    gemini_search_grounding_rpd: int = Field(default=1500, alias="GEMINI_SEARCH_GROUNDING_RPD")
    # 48 cycles/day (every 30m) * 3 enriched jobs * ~3 calls + 1 search = ~480 RPD <= 500 RPD Free Tier
    max_llm_enrichments_per_cycle: int = Field(default=3, alias="MAX_LLM_ENRICHMENTS_PER_CYCLE")
    max_llm_calls_per_cycle: int = Field(default=10, alias="MAX_LLM_CALLS_PER_CYCLE")
    sheets_daily_soft_limit: int = Field(default=2000, alias="SHEETS_DAILY_SOFT_LIMIT")
    gmail_daily_soft_limit: int = Field(default=100, alias="GMAIL_DAILY_SOFT_LIMIT")
    quota_warn_percent: int = Field(default=80, alias="QUOTA_WARN_PERCENT")
    quota_reminder_cooldown_minutes: int = Field(default=30, alias="QUOTA_REMINDER_COOLDOWN_MINUTES")

    # Retries, Timeouts & Logging
    http_timeout_seconds: float = Field(default=25.0, alias="HTTP_TIMEOUT_SECONDS")
    llm_timeout_seconds: float = Field(default=45.0, alias="LLM_TIMEOUT_SECONDS")
    scraper_source_timeout_seconds: float = Field(default=90.0, alias="SCRAPER_SOURCE_TIMEOUT_SECONDS")
    retry_max_attempts: int = Field(default=3, alias="RETRY_MAX_ATTEMPTS")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    log_file: str = Field(default="./user_data/logs/job_agent.log", alias="LOG_FILE")
    api_host: str = Field(default="127.0.0.1", alias="API_HOST")
    api_port: int = Field(default=8080, alias="API_PORT")

    @staticmethod
    def _resolve_path(raw: str) -> Path:
        p = Path(raw)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        return p

    def _resolve_user_subpath(self, raw: str, legacy_prefix: str) -> Path:
        """Resolve relative legacy paths (e.g. ./logs/..., ./credentials/...) inside `USER_DATA_DIR`."""
        rel = Path(raw)
        if not rel.is_absolute() and rel.parts and rel.parts[0] == legacy_prefix:
            root_candidate = PROJECT_ROOT / rel
            if not root_candidate.exists():
                return self.user_data_path / rel
        return self._resolve_path(raw)

    @property
    def user_data_path(self) -> Path:
        p = self._resolve_path(self.user_data_dir)
        return p

    @property
    def service_account_path(self) -> Path:
        p = self._resolve_user_subpath(self.google_service_account_file, "credentials")
        if not p.exists():
            alt = self.user_data_path / "credentials" / p.name
            if alt.exists():
                return alt
        return p

    @property
    def gmail_oauth_credentials_path(self) -> Path:
        p = self._resolve_user_subpath(self.gmail_oauth_credentials_file, "credentials")
        if not p.exists():
            alt = self.user_data_path / "credentials" / p.name
            if alt.exists():
                return alt
        return p

    @property
    def gmail_token_path(self) -> Path:
        p = self._resolve_user_subpath(self.gmail_token_file, "credentials")
        if not p.exists():
            alt = self.user_data_path / "credentials" / p.name
            if alt.exists():
                return alt
        return p

    @property
    def log_file_path(self) -> Path:
        p = self._resolve_user_subpath(self.log_file, "logs")
        p.parent.mkdir(parents=True, exist_ok=True)
        return p


def resolve_user_data_path(relative_name: str) -> Path:
    """Resolve a user config/asset path inside `USER_DATA_DIR`, falling back to `user_data.example/`."""
    clean_name = relative_name.removeprefix("config/").removeprefix("user_data/")
    settings = get_settings()
    primary = settings.user_data_path / clean_name
    if primary.exists():
        return primary
    example = PROJECT_ROOT / "user_data.example" / clean_name
    if example.exists():
        return example
    return primary


def load_yaml_config(relative_path: str) -> dict[str, Any]:
    """Load a YAML configuration file from `user_data/` (or `user_data.example/` fallback)."""
    path = resolve_user_data_path(relative_path)
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()
