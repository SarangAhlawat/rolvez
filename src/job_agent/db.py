"""Async SQLAlchemy 2.0 persistence layer targeting PostgreSQL (with SQLite support for isolated tests).

Schema creation and upgrades are handled by Alembic migrations under
``job_agent/migrations``; ``JobDatabase.init()`` upgrades the database to
head (idempotently) instead of calling ``Base.metadata.create_all``.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, Integer, JSON, String, Text, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from job_agent.models import (
    ApplicationChannel,
    ApplicationStatus,
    CapabilityGapSpec,
    CompensationSummary,
    DraftApplication,
    JobRecord,
    JobType,
    SkillGapAnalysis,
    utc_now,
)


class Base(DeclarativeBase):
    pass


class JobORM(Base):
    __tablename__ = "jobs"

    job_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    company: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    platform: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    location: Mapped[str] = mapped_column(String(255), nullable=False)
    job_type: Mapped[str] = mapped_column(String(32), nullable=False)
    compensation_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    posted_time: Mapped[str] = mapped_column(String(128), nullable=False)
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    recruiter_contact: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    recruiter_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    skill_gap_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    draft_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    manual_status: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    confirmed_via: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    telegram_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sheet_row_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class ScrapeFailureORM(Base):
    __tablename__ = "scrape_failures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    context_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class CapabilityGapORM(Base):
    __tablename__ = "capability_gaps"

    gap_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    source_platform: Mapped[str] = mapped_column(String(64), nullable=False)
    failure_reason: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    proposed_capability: Mapped[str] = mapped_column(Text, nullable=False)
    implementation_outline: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ApiUsageDailyORM(Base):
    __tablename__ = "api_usage_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    usage_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    calls_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rate_limit_hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    alert_acknowledged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class JobDatabase:
    """Async SQLAlchemy repository for PostgreSQL (and SQLite test URLs)."""

    def __init__(self, database_url: str | Path) -> None:
        if isinstance(database_url, Path):
            database_url.parent.mkdir(parents=True, exist_ok=True)
            self.database_url = f"sqlite+aiosqlite:///{database_url}"
        else:
            self.database_url = database_url

        self.engine: AsyncEngine = create_async_engine(self.database_url, pool_pre_ping=True)
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine, expire_on_commit=False
        )

    async def init(self) -> None:
        """Upgrade the schema to the latest Alembic revision (idempotent).

        Runs every pending migration on the existing async connection, so
        fresh databases get the full schema and pre-Alembic databases (created
        by the old ``create_all`` + inline ``ALTER TABLE`` path) are upgraded
        in place without losing data. Calling ``init()`` again is a no-op
        once at head.
        """
        from alembic import command
        from alembic.config import Config

        alembic_config = Config()
        alembic_config.set_main_option(
            "script_location", str(Path(__file__).resolve().parent / "migrations")
        )
        alembic_config.attributes["database_url"] = self.database_url

        def _upgrade(sync_connection) -> None:
            alembic_config.attributes["connection"] = sync_connection
            command.upgrade(alembic_config, "head")

        async with self.engine.begin() as conn:
            await conn.run_sync(_upgrade)

    async def dispose(self) -> None:
        await self.engine.dispose()

    async def job_exists(self, job_id: str) -> bool:
        async with self.session_factory() as session:
            res = await session.execute(select(JobORM.job_id).where(JobORM.job_id == job_id))
            return res.scalar_one_or_none() is not None

    async def get_existing_job_ids(self) -> set[str]:
        async with self.session_factory() as session:
            res = await session.execute(select(JobORM.job_id))
            return set(res.scalars().all())

    async def upsert_job(self, job: JobRecord) -> None:
        async with self.session_factory() as session:
            existing = await session.get(JobORM, job.job_id)
            if existing is None:
                row = JobORM(
                    job_id=job.job_id,
                    company=job.company,
                    title=job.title,
                    url=job.url,
                    platform=job.platform,
                    location=job.location,
                    job_type=job.job_type.value,
                    compensation_json=job.compensation.model_dump(mode="json"),
                    posted_time=job.posted_time,
                    discovered_at=job.discovered_at,
                    description=job.description,
                    recruiter_contact=job.recruiter_contact,
                    recruiter_email=job.recruiter_email,
                    skill_gap_json=job.skill_gap.model_dump(mode="json"),
                    draft_json=job.draft.model_dump(mode="json"),
                    status=job.status.value,
                    manual_status=job.manual_status,
                    confirmed=job.confirmed,
                    confirmed_via=job.confirmed_via,
                    telegram_message_id=job.telegram_message_id,
                    sheet_row_index=job.sheet_row_index,
                    result_notes=job.result_notes,
                )
                session.add(row)
            else:
                existing.company = job.company
                existing.title = job.title
                existing.url = job.url
                existing.location = job.location
                existing.recruiter_contact = job.recruiter_contact
                existing.recruiter_email = job.recruiter_email
                existing.compensation_json = job.compensation.model_dump(mode="json")
                existing.skill_gap_json = job.skill_gap.model_dump(mode="json")
                existing.draft_json = job.draft.model_dump(mode="json")
                existing.status = job.status.value
                existing.manual_status = job.manual_status
                existing.confirmed = job.confirmed
                existing.confirmed_via = job.confirmed_via
                if job.telegram_message_id is not None:
                    existing.telegram_message_id = job.telegram_message_id
                if job.sheet_row_index is not None:
                    existing.sheet_row_index = job.sheet_row_index
                existing.result_notes = job.result_notes
            await session.commit()

    @staticmethod
    def _orm_to_job(row: JobORM) -> JobRecord:
        return JobRecord(
            job_id=row.job_id,
            company=row.company,
            title=row.title,
            url=row.url,
            platform=row.platform,
            location=row.location,
            job_type=JobType(row.job_type),
            compensation=CompensationSummary.model_validate(row.compensation_json),
            posted_time=row.posted_time,
            discovered_at=row.discovered_at,
            description=row.description,
            recruiter_contact=row.recruiter_contact,
            recruiter_email=row.recruiter_email,
            skill_gap=SkillGapAnalysis.model_validate(row.skill_gap_json),
            draft=DraftApplication.model_validate(row.draft_json),
            status=ApplicationStatus(row.status),
            manual_status=getattr(row, "manual_status", "") or "",
            confirmed=row.confirmed,
            confirmed_via=row.confirmed_via,
            telegram_message_id=row.telegram_message_id,
            sheet_row_index=row.sheet_row_index,
            result_notes=row.result_notes,
        )

    async def get_job(self, job_id: str) -> JobRecord | None:
        async with self.session_factory() as session:
            row = await session.get(JobORM, job_id)
            return self._orm_to_job(row) if row else None

    async def list_jobs(self, status: ApplicationStatus | None = None, limit: int = 100) -> list[JobRecord]:
        async with self.session_factory() as session:
            stmt = select(JobORM).order_by(JobORM.discovered_at.desc()).limit(limit)
            if status:
                stmt = stmt.where(JobORM.status == status.value)
            res = await session.execute(stmt)
            return [self._orm_to_job(r) for r in res.scalars().all()]

    async def list_confirmed_unapplied(self, limit: int = 20) -> list[JobRecord]:
        async with self.session_factory() as session:
            stmt = (
                select(JobORM)
                .where(
                    JobORM.confirmed.is_(True),
                    JobORM.status.in_([ApplicationStatus.CONFIRMED.value, ApplicationStatus.PENDING_REVIEW.value]),
                )
                .order_by(JobORM.discovered_at.asc())
                .limit(limit)
            )
            res = await session.execute(stmt)
            return [self._orm_to_job(r) for r in res.scalars().all()]

    async def mark_confirmed(self, job_id: str, via: str) -> JobRecord | None:
        job = await self.get_job(job_id)
        if not job:
            return None
        job.confirmed = True
        job.confirmed_via = via
        if job.status in (ApplicationStatus.PENDING_REVIEW, ApplicationStatus.FAILED):
            job.status = ApplicationStatus.CONFIRMED
        await self.upsert_job(job)
        return job

    async def update_status(
        self,
        job_id: str,
        status: ApplicationStatus,
        notes: str = "",
        channel: ApplicationChannel | None = None,
    ) -> JobRecord | None:
        job = await self.get_job(job_id)
        if not job:
            return None
        job.status = status
        if notes:
            job.result_notes = notes
        if channel:
            job.draft.channel = channel
        await self.upsert_job(job)
        return job

    async def record_scrape_failure(
        self, platform: str, url: str, error_message: str, context: dict | None = None
    ) -> None:
        async with self.session_factory() as session:
            session.add(
                ScrapeFailureORM(
                    platform=platform,
                    url=url,
                    error_message=error_message,
                    context_json=context or {},
                    created_at=utc_now(),
                )
            )
            await session.commit()

    async def get_recent_failures(self, limit: int = 50) -> list[dict]:
        async with self.session_factory() as session:
            stmt = select(ScrapeFailureORM).order_by(ScrapeFailureORM.id.desc()).limit(limit)
            res = await session.execute(stmt)
            return [
                {
                    "id": r.id,
                    "platform": r.platform,
                    "url": r.url,
                    "error_message": r.error_message,
                    "context_json": r.context_json,
                    "created_at": r.created_at.isoformat(),
                }
                for r in res.scalars().all()
            ]

    async def record_api_usage(
        self,
        provider: str,
        usage_date: date,
        calls_delta: int = 1,
        rate_limit_delta: int = 0,
        last_error: str = "",
    ) -> dict[str, Any]:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(
                ApiUsageDailyORM.provider == provider,
                ApiUsageDailyORM.usage_date == usage_date,
            )
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()
            now = utc_now()
            if row is None:
                row = ApiUsageDailyORM(
                    provider=provider,
                    usage_date=usage_date,
                    calls_count=calls_delta,
                    rate_limit_hits=rate_limit_delta,
                    last_error=last_error,
                    alert_acknowledged=False,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.calls_count += calls_delta
                row.rate_limit_hits += rate_limit_delta
                if last_error:
                    row.last_error = last_error
                if rate_limit_delta > 0:
                    row.alert_acknowledged = False
                row.updated_at = now
            await session.commit()
            return {
                "provider": row.provider,
                "usage_date": row.usage_date.isoformat(),
                "calls_count": row.calls_count,
                "rate_limit_hits": row.rate_limit_hits,
                "last_error": row.last_error,
                "last_reminded_at": row.last_reminded_at,
                "alert_acknowledged": row.alert_acknowledged,
            }

    async def mark_quota_reminded(self, provider: str, usage_date: date) -> None:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(
                ApiUsageDailyORM.provider == provider,
                ApiUsageDailyORM.usage_date == usage_date,
            )
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()
            if row:
                row.last_reminded_at = utc_now()
                await session.commit()

    async def acknowledge_quota_alerts(self, usage_date: date) -> None:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(ApiUsageDailyORM.usage_date == usage_date)
            res = await session.execute(stmt)
            for row in res.scalars().all():
                row.alert_acknowledged = True
            await session.commit()

    async def get_daily_api_usage(self, usage_date: date) -> list[dict[str, Any]]:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(ApiUsageDailyORM.usage_date == usage_date)
            res = await session.execute(stmt)
            return [
                {
                    "provider": r.provider,
                    "usage_date": r.usage_date.isoformat(),
                    "calls_count": r.calls_count,
                    "rate_limit_hits": r.rate_limit_hits,
                    "last_error": r.last_error,
                    "last_reminded_at": r.last_reminded_at.isoformat() if r.last_reminded_at else None,
                    "alert_acknowledged": r.alert_acknowledged,
                }
                for r in res.scalars().all()
            ]

    async def upsert_capability_gap(self, spec: CapabilityGapSpec) -> None:
        async with self.session_factory() as session:
            if self.engine.dialect.name == "postgresql":
                stmt = pg_insert(CapabilityGapORM).values(
                    gap_id=spec.gap_id,
                    source_platform=spec.source_platform,
                    failure_reason=spec.failure_reason,
                    proposed_tool_name=spec.proposed_tool_name,
                    proposed_capability=spec.proposed_capability,
                    implementation_outline=spec.implementation_outline,
                    priority=spec.priority,
                    occurrences=spec.occurrences,
                    created_at=spec.created_at,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=[CapabilityGapORM.gap_id],
                    set_={
                        "occurrences": CapabilityGapORM.occurrences + 1,
                        "failure_reason": spec.failure_reason,
                        "implementation_outline": spec.implementation_outline,
                        "priority": spec.priority,
                    },
                )
                await session.execute(stmt)
            else:
                existing = await session.get(CapabilityGapORM, spec.gap_id)
                if existing is None:
                    session.add(
                        CapabilityGapORM(
                            gap_id=spec.gap_id,
                            source_platform=spec.source_platform,
                            failure_reason=spec.failure_reason,
                            proposed_tool_name=spec.proposed_tool_name,
                            proposed_capability=spec.proposed_capability,
                            implementation_outline=spec.implementation_outline,
                            priority=spec.priority,
                            occurrences=spec.occurrences,
                            created_at=spec.created_at,
                        )
                    )
                else:
                    existing.occurrences += 1
                    existing.failure_reason = spec.failure_reason
                    existing.implementation_outline = spec.implementation_outline
                    existing.priority = spec.priority
            await session.commit()

    async def list_capability_gaps(self) -> list[CapabilityGapSpec]:
        async with self.session_factory() as session:
            stmt = select(CapabilityGapORM).order_by(
                CapabilityGapORM.occurrences.desc(), CapabilityGapORM.created_at.desc()
            )
            res = await session.execute(stmt)
            return [
                CapabilityGapSpec(
                    gap_id=r.gap_id,
                    source_platform=r.source_platform,
                    failure_reason=r.failure_reason,
                    proposed_tool_name=r.proposed_tool_name,
                    proposed_capability=r.proposed_capability,
                    implementation_outline=r.implementation_outline,
                    priority=r.priority,
                    occurrences=r.occurrences,
                    created_at=r.created_at,
                )
                for r in res.scalars().all()
            ]

    async def record_api_usage(
        self,
        provider: str,
        usage_date: date,
        calls_delta: int = 1,
        rate_limit_delta: int = 0,
        last_error: str = "",
    ) -> dict[str, Any]:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(
                ApiUsageDailyORM.provider == provider,
                ApiUsageDailyORM.usage_date == usage_date,
            )
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()
            now = utc_now()
            if row is None:
                row = ApiUsageDailyORM(
                    provider=provider,
                    usage_date=usage_date,
                    calls_count=calls_delta,
                    rate_limit_hits=rate_limit_delta,
                    last_error=last_error,
                    alert_acknowledged=False,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.calls_count += calls_delta
                row.rate_limit_hits += rate_limit_delta
                if last_error:
                    row.last_error = last_error
                if rate_limit_delta > 0:
                    row.alert_acknowledged = False
                row.updated_at = now
            await session.commit()
            return {
                "provider": row.provider,
                "usage_date": row.usage_date.isoformat(),
                "calls_count": row.calls_count,
                "rate_limit_hits": row.rate_limit_hits,
                "last_error": row.last_error,
                "last_reminded_at": row.last_reminded_at,
                "alert_acknowledged": row.alert_acknowledged,
            }

    async def mark_quota_reminded(self, provider: str, usage_date: date) -> None:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(
                ApiUsageDailyORM.provider == provider,
                ApiUsageDailyORM.usage_date == usage_date,
            )
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()
            if row:
                row.last_reminded_at = utc_now()
                await session.commit()

    async def acknowledge_quota_alerts(self, usage_date: date) -> None:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(ApiUsageDailyORM.usage_date == usage_date)
            res = await session.execute(stmt)
            for row in res.scalars().all():
                row.alert_acknowledged = True
            await session.commit()

    async def get_daily_api_usage(self, usage_date: date) -> list[dict[str, Any]]:
        async with self.session_factory() as session:
            stmt = select(ApiUsageDailyORM).where(ApiUsageDailyORM.usage_date == usage_date)
            res = await session.execute(stmt)
            return [
                {
                    "provider": r.provider,
                    "usage_date": r.usage_date.isoformat(),
                    "calls_count": r.calls_count,
                    "rate_limit_hits": r.rate_limit_hits,
                    "last_error": r.last_error,
                    "last_reminded_at": r.last_reminded_at.isoformat() if r.last_reminded_at else None,
                    "alert_acknowledged": r.alert_acknowledged,
                }
                for r in res.scalars().all()
            ]
