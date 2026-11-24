"""Google Cloud Gmail API connector (OAuth 2.0) for sending job application emails with resume attachments."""

from __future__ import annotations

import asyncio
import base64
import logging
from email.message import EmailMessage
from pathlib import Path
from typing import TYPE_CHECKING

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from job_agent.config import Settings, get_settings
from job_agent.resilience import run_with_retry_and_timeout

if TYPE_CHECKING:
    from job_agent.tools.quota_monitor import QuotaMonitor

logger = logging.getLogger(__name__)

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]


class GmailCloudTool:
    """Sends application emails via the Google Cloud Gmail API using OAuth 2.0 credentials."""

    def __init__(
        self,
        settings: Settings | None = None,
        quota_monitor: QuotaMonitor | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.quota_monitor = quota_monitor

    @property
    def has_oauth_client(self) -> bool:
        return self.settings.gmail_oauth_credentials_path.exists()

    @property
    def is_configured(self) -> bool:
        return self.settings.gmail_token_path.exists() or self.has_oauth_client

    @property
    def is_authorized(self) -> bool:
        return self.settings.gmail_token_path.exists()

    def _load_credentials_sync(self) -> Credentials:
        token_path = self.settings.gmail_token_path
        creds: Credentials | None = None
        if token_path.exists():
            creds = Credentials.from_authorized_user_file(str(token_path), GMAIL_SCOPES)

        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text(creds.to_json(), encoding="utf-8")
            return creds

        if creds and creds.valid:
            return creds

        raise RuntimeError(
            "Gmail OAuth token not found or expired. Run `.venv/bin/job-agent auth-gmail` once to authorize."
        )

    def authorize_interactive_sync(self) -> Path:
        """Run one-time OAuth 2.0 browser flow using Google Cloud Desktop Client JSON and save refresh token."""
        client_path = self.settings.gmail_oauth_credentials_path
        if not client_path.exists():
            raise FileNotFoundError(
                f"Gmail OAuth client JSON not found at {client_path}. "
                "Download OAuth 2.0 Desktop Client JSON from Google Cloud Console."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(client_path), GMAIL_SCOPES)
        creds = flow.run_local_server(port=0)
        token_path = self.settings.gmail_token_path
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")
        return token_path

    async def authorize_interactive(self) -> Path:
        return await asyncio.to_thread(self.authorize_interactive_sync)

    def _build_raw_message(
        self,
        to_email: str,
        subject: str,
        body: str,
        attachment_path: Path | None = None,
    ) -> dict[str, str]:
        msg = EmailMessage()
        sender = self.settings.gmail_sender_email
        msg["From"] = f"{self.settings.email_from_name} <{sender}>" if sender else self.settings.email_from_name
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)

        if attachment_path and attachment_path.exists():
            msg.add_attachment(
                attachment_path.read_bytes(),
                maintype="application",
                subtype="pdf",
                filename=attachment_path.name,
            )

        raw_bytes = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        return {"raw": raw_bytes}

    def _send_sync(
        self,
        to_email: str,
        subject: str,
        body: str,
        attachment_path: Path | None = None,
    ) -> str:
        creds = self._load_credentials_sync()
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        payload = self._build_raw_message(to_email, subject, body, attachment_path)
        result = service.users().messages().send(userId="me", body=payload).execute()
        return str(result.get("id", ""))

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        attachment_path: Path | None = None,
    ) -> str:
        """Send an email via Google Cloud Gmail API and return the sent Gmail message ID."""
        try:
            msg_id = await run_with_retry_and_timeout(
                lambda: asyncio.to_thread(self._send_sync, to_email, subject, body, attachment_path),
                timeout_seconds=self.settings.http_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name=f"gmail.send_email({to_email})",
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("gmail")
            logger.info("Sent Gmail message %s to %s", msg_id, to_email)
            return msg_id
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("gmail", error=exc)
            raise
