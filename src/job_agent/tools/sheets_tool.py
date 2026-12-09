"""Google Sheets integration: dynamic layout, Manual Status sync, DB->Sheet sync, and NL Sheet Editor."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import gspread
import yaml
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError
from gspread.utils import rowcol_to_a1
from pydantic import BaseModel, Field

from job_agent.config import Settings, get_settings, load_yaml_config
from job_agent.models import ApplicationStatus, JobRecord, compute_job_id
from job_agent.resilience import run_with_retry_and_timeout

if TYPE_CHECKING:
    from job_agent.llm import GeminiClient
    from job_agent.tools.quota_monitor import QuotaMonitor

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

PHONE_PREFIX_RE = re.compile(r"^\+\d[\d\s-]{5,}$")


def get_layout_config_path() -> Path:
    return get_settings().user_data_path / "sheet_layout.yaml"

DEFAULT_COLUMNS: list[dict[str, str]] = [
    {"key": "job_id", "header": "Job ID"},
    {"key": "company", "header": "Company Name"},
    {"key": "title", "header": "Role"},
    {"key": "job_type", "header": "Job Type"},
    {"key": "platform", "header": "Platform"},
    {"key": "location", "header": "Location"},
    {"key": "compensation", "header": "Compensation"},
    {"key": "posted_time", "header": "Posted Time"},
    {"key": "discovered_at", "header": "Discovered At"},
    {"key": "url", "header": "Job URL"},
    {"key": "recruiter_contact", "header": "Recruiter / Contact"},
    {"key": "match_score", "header": "Match Score"},
    {"key": "skill_gaps", "header": "Skill & Tool Gaps"},
    {"key": "channel", "header": "Channel"},
    {"key": "draft_payload", "header": "Draft Application Payload"},
    {"key": "confirmed", "header": "Confirmed"},
    {"key": "status", "header": "Agent Status"},
    {"key": "manual_status", "header": "Manual Status"},
    {"key": "result_notes", "header": "Result / Notes"},
]

MANUAL_STATUS_OPTIONS = [
    "",
    "Applied Manually",
    "Interviewing",
    "Followed Up",
    "Offer",
    "Rejected",
    "Not Interested",
]

TRUTHY_VALUES = {"true", "yes", "y", "1", "confirmed", "confirm", "checked", "ok"}


class CellUpdateOp(BaseModel):
    job_id: str
    column_header: str
    value: str


class SheetLayoutOp(BaseModel):
    action: str = "none"  # add_column | remove_column | rename_column | reorder_columns | none
    column_header: str = ""
    new_header: str = ""
    after_header: str = ""
    default_value: str = ""
    ordered_headers: list[str] = Field(default_factory=list)


class SheetEditPlan(BaseModel):
    summary: str = ""
    layout_ops: list[SheetLayoutOp] = Field(default_factory=list)
    cell_updates: list[CellUpdateOp] = Field(default_factory=list)
    highlight_min_score: int | None = None
    resync_all_rows: bool = True


def load_sheet_columns() -> list[dict[str, str]]:
    """Load persisted custom Google Sheet column layout or return defaults."""
    layout_path = get_layout_config_path()
    if layout_path.exists():
        try:
            data = yaml.safe_load(layout_path.read_text(encoding="utf-8")) or {}
            cols = data.get("columns")
            if isinstance(cols, list) and cols and all("key" in c and "header" in c for c in cols):
                return cols
        except Exception as exc:
            logger.warning("Failed to load %s, using defaults: %s", layout_path, exc)
    return [dict(c) for c in DEFAULT_COLUMNS]


def save_sheet_columns(columns: list[dict[str, str]]) -> None:
    layout_path = get_layout_config_path()
    layout_path.parent.mkdir(parents=True, exist_ok=True)
    layout_path.write_text(
        yaml.safe_dump({"columns": columns}, sort_keys=False),
        encoding="utf-8",
    )


class GoogleSheetsTool:
    """Manages Google Sheet schema, DB->Sheet sync, Manual Status polling, and NL editing."""

    def __init__(
        self,
        settings: Settings | None = None,
        quota_monitor: QuotaMonitor | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.quota_monitor = quota_monitor
        self._sheet_id: str = self.settings.google_sheet_id

    @property
    def is_configured(self) -> bool:
        return self.settings.service_account_path.exists()

    def _get_client(self) -> gspread.Client:
        if not self.is_configured:
            raise FileNotFoundError(
                f"Google Service Account JSON not found at {self.settings.service_account_path}. "
                "See README.md for setup steps."
            )
        creds = Credentials.from_service_account_file(str(self.settings.service_account_path), scopes=SCOPES)
        return gspread.authorize(creds)

    def _get_or_create_worksheet_sync(
        self, force_reapply_headers: bool = False
    ) -> tuple[gspread.Spreadsheet, gspread.Worksheet, list[dict[str, str]]]:
        gc = self._get_client()
        if self._sheet_id:
            sh = gc.open_by_key(self._sheet_id)
        else:
            try:
                sh = gc.create("AI Job & Internship Agent Tracker")
            except APIError as exc:
                if "storage quota" in str(exc).lower() or "403" in str(exc):
                    sa_email = ""
                    try:
                        sa_data = json.loads(self.settings.service_account_path.read_text(encoding="utf-8"))
                        sa_email = sa_data.get("client_email", "")
                    except Exception:
                        pass
                    raise RuntimeError(
                        "Google Drive blocked creating a new sheet from a Service Account (0 storage quota).\n"
                        "Fix in 15 seconds:\n"
                        "  1. Open https://sheets.new in your browser to create an empty Google Sheet.\n"
                        f"  2. Click Share -> add `{sa_email or 'the client_email in google_service_account.json'}` as Editor.\n"
                        "  3. Copy the Sheet ID from the URL into GOOGLE_SHEET_ID in `.env`.\n"
                        "  4. Re-run `.venv/bin/job-agent init-sheet`."
                    ) from exc
                raise
            self._sheet_id = sh.id
            if self.settings.google_share_email:
                try:
                    sh.share(self.settings.google_share_email, perm_type="user", role="writer")
                except Exception as exc:
                    logger.warning("Could not auto-share Google Sheet: %s", exc)

        columns = load_sheet_columns()
        headers = [c["header"] for c in columns]
        ws_name = self.settings.google_sheet_worksheet or "Jobs"

        try:
            ws = sh.worksheet(ws_name)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=ws_name, rows=200, cols=max(20, len(headers)))

        # Always keep the Jobs tab first so opening the spreadsheet lands on it
        try:
            if ws.index != 0:
                ws.update_index(0)
        except Exception:
            pass

        existing_headers = ws.row_values(1)
        if force_reapply_headers or existing_headers != headers:
            if len(headers) > ws.col_count:
                ws.resize(cols=len(headers))
            end_cell = rowcol_to_a1(1, len(headers))
            ws.update(values=[headers], range_name=f"A1:{end_cell}")
            self._apply_sheet_formatting_sync(sh, ws, columns)
        return sh, ws, columns

    def _apply_sheet_formatting_sync(
        self,
        sh: gspread.Spreadsheet,
        ws: gspread.Worksheet,
        columns: list[dict[str, str]],
        data_row_count: int = 0,
    ) -> None:
        try:
            end_cell = rowcol_to_a1(1, len(columns))
            ws.freeze(rows=1)
            ws.format(f"A1:{end_cell}", {"textFormat": {"bold": True}})

            requests: list[dict[str, Any]] = [
                # Clear stale data validation on empty rows so rows stay clean
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": ws.id,
                            "startRowIndex": 1,
                            "endRowIndex": ws.row_count,
                            "startColumnIndex": 0,
                            "endColumnIndex": len(columns),
                        },
                        "rule": None,
                    }
                }
            ]
            if data_row_count > 0:
                end_row_idx = 1 + data_row_count
                keys = [c["key"] for c in columns]
                if "confirmed" in keys:
                    c_idx = keys.index("confirmed")
                    requests.append(
                        {
                            "setDataValidation": {
                                "range": {
                                    "sheetId": ws.id,
                                    "startRowIndex": 1,
                                    "endRowIndex": end_row_idx,
                                    "startColumnIndex": c_idx,
                                    "endColumnIndex": c_idx + 1,
                                },
                                "rule": {"condition": {"type": "BOOLEAN"}, "showCustomUi": True},
                            }
                        }
                    )
                if "manual_status" in keys:
                    m_idx = keys.index("manual_status")
                    requests.append(
                        {
                            "setDataValidation": {
                                "range": {
                                    "sheetId": ws.id,
                                    "startRowIndex": 1,
                                    "endRowIndex": end_row_idx,
                                    "startColumnIndex": m_idx,
                                    "endColumnIndex": m_idx + 1,
                                },
                                "rule": {
                                    "condition": {
                                        "type": "ONE_OF_LIST",
                                        "values": [{"userEnteredValue": v} for v in MANUAL_STATUS_OPTIONS if v],
                                    },
                                    "showCustomUi": True,
                                    "strict": False,
                                },
                            }
                        }
                    )
            sh.batch_update({"requests": requests})
        except Exception as exc:
            logger.debug("Sheet formatting skipped: %s", exc)

    async def ensure_initialized(self) -> str:
        sh, _, _ = await run_with_retry_and_timeout(
            lambda: asyncio.to_thread(self._get_or_create_worksheet_sync),
            timeout_seconds=self.settings.http_timeout_seconds,
            max_attempts=self.settings.retry_max_attempts,
            operation_name="sheets.ensure_initialized",
        )
        return sh.url

    def _job_to_row(
        self,
        job: JobRecord,
        columns: list[dict[str, str]] | None = None,
        existing_custom_cells: dict[str, str] | None = None,
    ) -> list[Any]:
        cols = columns or load_sheet_columns()
        gaps = ", ".join(job.skill_gap.missing_skills + job.skill_gap.missing_tools) or "Strong match"
        comp_display = job.compensation.raw_text
        if job.compensation.monthly_min_inr is not None:
            comp_display += f" (~₹{int(job.compensation.monthly_min_inr):,}/mo)"

        ist_dt = job.discovered_at.astimezone(ZoneInfo("Asia/Kolkata"))
        value_map: dict[str, Any] = {
            "job_id": job.job_id,
            "company": job.company,
            "title": job.title,
            "job_type": job.job_type.value,
            "platform": job.platform,
            "location": job.location,
            "compensation": comp_display,
            "posted_time": job.posted_time,
            "discovered_at": ist_dt.strftime("%Y-%m-%d %H:%M IST"),
            "url": job.url,
            "recruiter_contact": job.recruiter_contact or job.recruiter_email or "-",
            "match_score": job.skill_gap.match_score,
            "skill_gaps": gaps,
            "channel": job.draft.channel.value,
            "draft_payload": job.draft.preview_text(),
            "confirmed": job.confirmed,
            "status": job.status.value,
            "manual_status": job.manual_status,
            "result_notes": job.result_notes,
        }
        if existing_custom_cells:
            for k, v in existing_custom_cells.items():
                value_map.setdefault(k, v)

        def _safe_cell(val: Any) -> Any:
            if isinstance(val, str) and val.startswith(("=", "+", "-", "@")):
                if not PHONE_PREFIX_RE.match(val.strip()):
                    return "'" + val
            return val

        row: list[Any] = []
        for col in cols:
            key = col["key"]
            val = value_map.get(key, col.get("default", ""))
            row.append(_safe_cell(val))
        return row

    async def append_jobs(self, jobs: list[JobRecord]) -> dict[str, int]:
        """Append new jobs not yet listed in Google Sheet and return {job_id: row_index}."""
        if not jobs or not self.is_configured:
            return {}

        def _write_rows_at(
            sh: gspread.Spreadsheet,
            ws: gspread.Worksheet,
            cols: list[dict[str, str]],
            start_row: int,
            rows: list[list[Any]],
        ) -> None:
            if not rows:
                return
            needed_rows = start_row + len(rows) - 1
            if needed_rows > ws.row_count:
                ws.resize(rows=needed_rows + 50, cols=max(ws.col_count, len(cols)))
            end_cell = rowcol_to_a1(needed_rows, len(cols))
            ws.update(values=rows, range_name=f"A{start_row}:{end_cell}", value_input_option="USER_ENTERED")
            self._apply_sheet_formatting_sync(sh, ws, cols, data_row_count=needed_rows - 1)

        def _sync() -> dict[str, int]:
            sh, ws, cols = self._get_or_create_worksheet_sync()
            keys = [c["key"] for c in cols]
            id_col_num = (keys.index("job_id") + 1) if "job_id" in keys else 1
            col_vals = ws.col_values(id_col_num)
            existing_ids = {v.strip() for v in col_vals[1:] if v.strip()}
            to_append: list[JobRecord] = [j for j in jobs if j.job_id not in existing_ids]
            if not to_append:
                return {}
            last_non_empty = max((idx for idx, v in enumerate(col_vals, start=1) if v.strip()), default=1)
            start_row = max(2, last_non_empty + 1)
            rows = [self._job_to_row(j, cols) for j in to_append]
            _write_rows_at(sh, ws, cols, start_row, rows)
            return {j.job_id: start_row + idx for idx, j in enumerate(to_append)}

        try:
            res = await run_with_retry_and_timeout(
                lambda: asyncio.to_thread(_sync),
                timeout_seconds=self.settings.http_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name="sheets.append_jobs",
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets")
            logger.info("Appended %d rows to Google Sheet.", len(res))
            return res
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets", error=exc)
            raise

    async def sync_all_from_db(self, jobs: list[JobRecord], overwrite_all: bool = False) -> dict[str, int]:
        """Ensure all jobs from PostgreSQL are present in Google Sheet (and optionally re-render all rows)."""
        if not self.is_configured:
            return {"appended": 0, "updated": 0}

        def _sync() -> dict[str, int]:
            sh, ws, cols = self._get_or_create_worksheet_sync(force_reapply_headers=overwrite_all)
            keys = [c["key"] for c in cols]
            id_col_idx = keys.index("job_id") if "job_id" in keys else 0
            all_rows = ws.get_all_values()

            existing_by_id: dict[str, tuple[int, dict[str, str]]] = {}
            last_job_row = 1
            for r_num, row in enumerate(all_rows[1:], start=2):
                if len(row) <= id_col_idx or not row[id_col_idx].strip():
                    continue
                last_job_row = r_num
                jid = row[id_col_idx].strip()
                custom_vals = {
                    cols[i]["key"]: row[i]
                    for i in range(min(len(cols), len(row)))
                    if cols[i]["key"].startswith("custom_")
                }
                existing_by_id[jid] = (r_num, custom_vals)

            if overwrite_all:
                rendered = [self._job_to_row(j, cols, existing_by_id.get(j.job_id, (0, {}))[1]) for j in jobs]
                if len(all_rows) > 1:
                    ws.batch_clear([f"A2:{rowcol_to_a1(len(all_rows), max(ws.col_count, len(cols)))}"])
                if rendered:
                    needed_rows = 1 + len(rendered)
                    if needed_rows > ws.row_count:
                        ws.resize(rows=needed_rows + 50, cols=max(ws.col_count, len(cols)))
                    end_cell = rowcol_to_a1(needed_rows, len(cols))
                    ws.update(values=rendered, range_name=f"A2:{end_cell}", value_input_option="USER_ENTERED")
                self._apply_sheet_formatting_sync(sh, ws, cols, data_row_count=len(rendered))
                return {"appended": len(rendered), "updated": 0}

            missing = [j for j in jobs if j.job_id not in existing_by_id]
            if missing:
                rows = [self._job_to_row(j, cols) for j in missing]
                start_row = max(2, last_job_row + 1)
                needed_rows = start_row + len(rows) - 1
                if needed_rows > ws.row_count:
                    ws.resize(rows=needed_rows + 50, cols=max(ws.col_count, len(cols)))
                end_cell = rowcol_to_a1(needed_rows, len(cols))
                ws.update(values=rows, range_name=f"A{start_row}:{end_cell}", value_input_option="USER_ENTERED")
                self._apply_sheet_formatting_sync(sh, ws, cols, data_row_count=needed_rows - 1)
            return {"appended": len(missing), "updated": 0}

        try:
            res = await run_with_retry_and_timeout(
                lambda: asyncio.to_thread(_sync),
                timeout_seconds=max(30.0, self.settings.http_timeout_seconds),
                max_attempts=self.settings.retry_max_attempts,
                operation_name="sheets.sync_all_from_db",
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets")
            logger.info("DB->Sheet sync finished: %s", res)
            return res
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets", error=exc)
            raise

    async def poll_sheet_decisions(self) -> dict[str, Any]:
        """Inspect Google Sheet rows for Confirmed, Skipped, Manual Status, edited fields, and manually added rows."""
        if not self.is_configured:
            return {
                "confirmed": [],
                "skipped": [],
                "edited_drafts": {},
                "manual_statuses": {},
                "row_updates": {},
                "new_rows": [],
            }

        def _sync() -> dict[str, Any]:
            _, ws, cols = self._get_or_create_worksheet_sync()
            keys = [c["key"] for c in cols]
            all_rows = ws.get_all_values()
            confirmed: list[str] = []
            skipped: list[str] = []
            edited_drafts: dict[str, str] = {}
            manual_statuses: dict[str, str] = {}
            row_updates: dict[str, dict[str, Any]] = {}
            new_rows: list[dict[str, Any]] = []

            def _cell(row: list[str], key: str) -> str:
                if key not in keys:
                    return ""
                idx = keys.index(key)
                return row[idx].strip() if idx < len(row) else ""

            for row_idx, row in enumerate(all_rows[1:], start=2):
                job_id = _cell(row, "job_id")
                company = _cell(row, "company")
                title = _cell(row, "title")
                url = _cell(row, "url")
                location = _cell(row, "location")
                recruiter_contact = _cell(row, "recruiter_contact")
                draft_text = _cell(row, "draft_payload")
                confirmed_cell = _cell(row, "confirmed").lower()
                status_cell = _cell(row, "status")
                manual_cell = _cell(row, "manual_status")
                notes_cell = _cell(row, "result_notes")

                if not job_id:
                    if company and title and url:
                        gen_id = compute_job_id(company, title, url)
                        new_rows.append(
                            {
                                "row_index": row_idx,
                                "job_id": gen_id,
                                "company": company,
                                "title": title,
                                "url": url,
                                "location": location or "Unspecified",
                                "job_type": _cell(row, "job_type"),
                                "platform": _cell(row, "platform") or "google_sheet_manual",
                                "compensation": _cell(row, "compensation"),
                                "posted_time": _cell(row, "posted_time") or "Manual Entry",
                                "recruiter_contact": recruiter_contact,
                                "manual_status": manual_cell,
                                "result_notes": notes_cell,
                                "confirmed": confirmed_cell in TRUTHY_VALUES,
                                "status": status_cell,
                                "draft_payload": draft_text,
                            }
                        )
                    continue

                row_updates[job_id] = {
                    "company": company,
                    "title": title,
                    "url": url,
                    "location": location,
                    "recruiter_contact": recruiter_contact if recruiter_contact != "-" else "",
                    "manual_status": manual_cell,
                    "result_notes": notes_cell,
                    "status": status_cell,
                    "confirmed": confirmed_cell in TRUTHY_VALUES,
                    "draft_payload": draft_text,
                }

                if manual_cell:
                    manual_statuses[job_id] = manual_cell

                if status_cell in (
                    ApplicationStatus.APPLIED.value,
                    ApplicationStatus.SKIPPED.value,
                    ApplicationStatus.APPLYING.value,
                ):
                    continue

                if status_cell.lower() == "skipped" or manual_cell.lower() == "not interested":
                    skipped.append(job_id)
                elif confirmed_cell in TRUTHY_VALUES or status_cell.lower() == "confirmed":
                    confirmed.append(job_id)
                    if draft_text:
                        edited_drafts[job_id] = draft_text

            return {
                "confirmed": confirmed,
                "skipped": skipped,
                "edited_drafts": edited_drafts,
                "manual_statuses": manual_statuses,
                "row_updates": row_updates,
                "new_rows": new_rows,
            }

        try:
            res = await run_with_retry_and_timeout(
                lambda: asyncio.to_thread(_sync),
                timeout_seconds=self.settings.http_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name="sheets.poll_decisions",
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets")
            return res
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets", error=exc)
            raise

    async def sync_job_row(self, job: JobRecord) -> None:
        """Update an existing job row in Google Sheet with latest status, confirmation, manual status, and notes."""
        if not self.is_configured:
            return

        def _sync() -> None:
            _, ws, cols = self._get_or_create_worksheet_sync()
            keys = [c["key"] for c in cols]
            id_col_num = (keys.index("job_id") + 1) if "job_id" in keys else 1
            col_ids = ws.col_values(id_col_num)
            row_idx = None
            for idx, val in enumerate(col_ids, start=1):
                if val.strip() == job.job_id:
                    row_idx = idx
                    break
            row_values = self._job_to_row(job, cols)
            if row_idx is None:
                ws.append_row(row_values, value_input_option="USER_ENTERED")
            else:
                end_cell = rowcol_to_a1(row_idx, len(cols))
                ws.update(
                    values=[row_values],
                    range_name=f"A{row_idx}:{end_cell}",
                    value_input_option="USER_ENTERED",
                )

        try:
            await run_with_retry_and_timeout(
                lambda: asyncio.to_thread(_sync),
                timeout_seconds=self.settings.http_timeout_seconds,
                max_attempts=self.settings.retry_max_attempts,
                operation_name=f"sheets.sync_job_row({job.job_id})",
            )
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets")
        except Exception as exc:
            if self.quota_monitor:
                await self.quota_monitor.record_call("sheets", error=exc)
            raise

    async def edit_sheet_by_instruction(
        self,
        instruction: str,
        jobs: list[JobRecord],
        llm: GeminiClient,
    ) -> dict[str, Any]:
        """
        Interpret a natural-language instruction to modify Google Sheet columns/layout,
        update specific job cells, or highlight rows, and persist layout for future syncs.
        """
        current_cols = load_sheet_columns()
        if not llm.is_configured:
            raise RuntimeError("GEMINI_API_KEY is required to interpret natural-language sheet edits.")

        prompts_cfg = load_yaml_config("prompts.yaml")
        tmpl = prompts_cfg.get("sheet_edit_prompt")
        if tmpl:
            prompt = tmpl.format(
                columns_json=json.dumps(current_cols),
                jobs_json=json.dumps(
                    [
                        {
                            "job_id": j.job_id,
                            "company": j.company,
                            "title": j.title,
                            "score": j.skill_gap.match_score,
                            "status": j.status.value,
                            "manual_status": j.manual_status,
                        }
                        for j in jobs[:25]
                    ]
                ),
                instruction=instruction,
            )
        else:
            prompt = (
                "You are a Google Sheet schema & data editor for an AI Job Search Tracker.\n"
                f"Current columns (in order): {json.dumps(current_cols)}\n"
                f"User instruction: {instruction}"
            )
        plan = await llm.generate_structured(prompt, SheetEditPlan)
        cols = [dict(c) for c in current_cols]

        for op in plan.layout_ops:
            act = op.action.lower().strip()
            if act == "add_column" and op.column_header:
                if not any(c["header"].lower() == op.column_header.lower() for c in cols):
                    slug = "custom_" + "".join(ch.lower() if ch.isalnum() else "_" for ch in op.column_header).strip("_")
                    new_col = {"key": slug, "header": op.column_header, "default": op.default_value}
                    if op.after_header:
                        idx = next(
                            (i + 1 for i, c in enumerate(cols) if c["header"].lower() == op.after_header.lower()),
                            len(cols),
                        )
                        cols.insert(idx, new_col)
                    else:
                        cols.append(new_col)
            elif act == "remove_column" and op.column_header:
                # Never remove job_id key so sync keeps working
                cols = [c for c in cols if c["header"].lower() != op.column_header.lower() or c["key"] == "job_id"]
            elif act == "rename_column" and op.column_header and op.new_header:
                for c in cols:
                    if c["header"].lower() == op.column_header.lower():
                        c["header"] = op.new_header
            elif act == "reorder_columns" and op.ordered_headers:
                by_hdr = {c["header"].lower(): c for c in cols}
                reordered = [by_hdr[h.lower()] for h in op.ordered_headers if h.lower() in by_hdr]
                remaining = [c for c in cols if c not in reordered]
                cols = reordered + remaining

        save_sheet_columns(cols)
        sync_res = {"appended": 0, "updated": 0}
        if self.is_configured:
            if plan.layout_ops or plan.resync_all_rows:
                sync_res = await self.sync_all_from_db(jobs, overwrite_all=True)

            if plan.cell_updates or plan.highlight_min_score is not None:
                def _apply_edits_sync() -> int:
                    _, ws, active_cols = self._get_or_create_worksheet_sync()
                    headers = [c["header"] for c in active_cols]
                    keys = [c["key"] for c in active_cols]
                    id_idx = keys.index("job_id") if "job_id" in keys else 0
                    score_idx = keys.index("match_score") if "match_score" in keys else None
                    all_rows = ws.get_all_values()
                    row_by_id = {
                        r[id_idx].strip(): r_i
                        for r_i, r in enumerate(all_rows[1:], start=2)
                        if len(r) > id_idx and r[id_idx].strip()
                    }
                    updated = 0
                    for cu in plan.cell_updates:
                        r_i = row_by_id.get(cu.job_id)
                        c_idx = next((i + 1 for i, h in enumerate(headers) if h.lower() == cu.column_header.lower()), None)
                        if r_i and c_idx:
                            ws.update_cell(r_i, c_idx, cu.value)
                            updated += 1
                    if plan.highlight_min_score is not None and score_idx is not None:
                        end_col = rowcol_to_a1(1, len(active_cols)).rstrip("1")
                        for r_i, r in enumerate(all_rows[1:], start=2):
                            try:
                                sc = int(float(r[score_idx])) if score_idx < len(r) and r[score_idx] else 0
                                if sc >= plan.highlight_min_score:
                                    ws.format(
                                        f"A{r_i}:{end_col}{r_i}",
                                        {"backgroundColor": {"red": 0.85, "green": 0.96, "blue": 0.88}},
                                    )
                            except Exception:
                                continue
                    return updated

                updated_cells = await run_with_retry_and_timeout(
                    lambda: asyncio.to_thread(_apply_edits_sync),
                    timeout_seconds=self.settings.http_timeout_seconds,
                    max_attempts=self.settings.retry_max_attempts,
                    operation_name="sheets.apply_edits",
                )
                sync_res["updated"] = updated_cells

        return {
            "summary": plan.summary or "Updated Google Sheet schema and rows.",
            "columns": [c["header"] for c in cols],
            "sync": sync_res,
        }
