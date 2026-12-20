"""Initial schema: jobs, scrape_failures, capability_gaps, api_usage_daily.

This revision captures the pre-Alembic ``create_all`` schema, including the
``jobs.manual_status`` column that used to be added by an inline
``ALTER TABLE`` in ``JobDatabase.init()``. The upgrade is safe to run on a
database created by the old ``create_all`` path: existing tables are left in
place and only a missing ``manual_status`` column is added.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _create_jobs() -> None:
    op.create_table(
        "jobs",
        sa.Column("job_id", sa.String(length=32), nullable=False),
        sa.Column("company", sa.String(length=255), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("platform", sa.String(length=64), nullable=False),
        sa.Column("location", sa.String(length=255), nullable=False),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column("compensation_json", sa.JSON(), nullable=False),
        sa.Column("posted_time", sa.String(length=128), nullable=False),
        sa.Column("discovered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("recruiter_contact", sa.String(length=255), nullable=False),
        sa.Column("recruiter_email", sa.String(length=255), nullable=False),
        sa.Column("skill_gap_json", sa.JSON(), nullable=False),
        sa.Column("draft_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=48), nullable=False),
        sa.Column("manual_status", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("confirmed", sa.Boolean(), nullable=False),
        sa.Column("confirmed_via", sa.String(length=32), nullable=False),
        sa.Column("telegram_message_id", sa.Integer(), nullable=True),
        sa.Column("sheet_row_index", sa.Integer(), nullable=True),
        sa.Column("result_notes", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index("ix_jobs_platform", "jobs", ["platform"])
    op.create_index("ix_jobs_discovered_at", "jobs", ["discovered_at"])
    op.create_index("ix_jobs_status", "jobs", ["status"])
    op.create_index("ix_jobs_confirmed", "jobs", ["confirmed"])


def _create_scrape_failures() -> None:
    op.create_table(
        "scrape_failures",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("platform", sa.String(length=64), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=False),
        sa.Column("context_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_scrape_failures_platform", "scrape_failures", ["platform"])
    op.create_index("ix_scrape_failures_created_at", "scrape_failures", ["created_at"])


def _create_capability_gaps() -> None:
    op.create_table(
        "capability_gaps",
        sa.Column("gap_id", sa.String(length=32), nullable=False),
        sa.Column("source_platform", sa.String(length=64), nullable=False),
        sa.Column("failure_reason", sa.Text(), nullable=False),
        sa.Column("proposed_tool_name", sa.String(length=128), nullable=False),
        sa.Column("proposed_capability", sa.Text(), nullable=False),
        sa.Column("implementation_outline", sa.Text(), nullable=False),
        sa.Column("priority", sa.String(length=16), nullable=False),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("gap_id"),
    )


def _create_api_usage_daily() -> None:
    op.create_table(
        "api_usage_daily",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("calls_count", sa.Integer(), nullable=False),
        sa.Column("rate_limit_hits", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=False),
        sa.Column("last_reminded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("alert_acknowledged", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_api_usage_daily_provider", "api_usage_daily", ["provider"])
    op.create_index("ix_api_usage_daily_usage_date", "api_usage_daily", ["usage_date"])


_CREATORS = {
    "jobs": _create_jobs,
    "scrape_failures": _create_scrape_failures,
    "capability_gaps": _create_capability_gaps,
    "api_usage_daily": _create_api_usage_daily,
}


def _add_manual_status_if_missing() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    column_names = {col["name"] for col in inspector.get_columns("jobs")}
    if "manual_status" not in column_names:
        with op.batch_alter_table("jobs") as batch_op:
            batch_op.add_column(
                sa.Column("manual_status", sa.String(length=64), nullable=False, server_default="")
            )


def upgrade() -> None:
    if context.is_offline_mode():
        for creator in _CREATORS.values():
            creator()
        return

    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())
    for table_name, creator in _CREATORS.items():
        if table_name not in existing_tables:
            creator()
    if "jobs" in existing_tables:
        _add_manual_status_if_missing()


def downgrade() -> None:
    op.drop_table("api_usage_daily")
    op.drop_table("capability_gaps")
    op.drop_table("scrape_failures")
    op.drop_table("jobs")
