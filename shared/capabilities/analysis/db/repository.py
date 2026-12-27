"""Repository for the analysis module."""
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.infra.outbox import SqlAlchemyOutboxRepository

from ..core.domain.report import AnalysisReportKind
from ..core.domain.report_log import (
    AnalysisReportLogId,
    AnalysisReportLogRecord,
)
from ..models.event_outbox import AnalysisEventOutbox
from ..models.report import ReportLog


class ReportLogRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        report_type: str,
        report_date: datetime,
        content: str = "",
    ) -> AnalysisReportLogRecord:
        record = AnalysisReportLogRecord.create(
            report_kind=AnalysisReportKind(str(report_type)),
            report_date=report_date,
            content=content,
        )
        log = ReportLog(**record.to_persistence_kwargs())
        self.session.add(log)
        await self.session.flush()
        return AnalysisReportLogRecord.from_record(log)

    async def mark_pushed(self, log_id: AnalysisReportLogId | int) -> None:
        result = await self.session.execute(select(ReportLog).where(ReportLog.id == int(log_id)))
        log = result.scalar_one_or_none()
        if log:
            record = AnalysisReportLogRecord.from_record(log).mark_pushed(
                pushed_at=datetime.now(UTC)
            )
            update_values = record.to_status_update_values()
            log.status = update_values["status"]
            log.pushed_at = update_values["pushed_at"]
            await self.session.flush()

    async def get_latest(self, report_type: str) -> AnalysisReportLogRecord | None:
        result = await self.session.execute(
            select(ReportLog)
            .where(ReportLog.report_type == AnalysisReportKind(str(report_type)).value)
            .order_by(ReportLog.created_at.desc())
            .limit(1)
        )
        log = result.scalar_one_or_none()
        return AnalysisReportLogRecord.from_record(log) if log else None


class AnalysisEventOutboxRepository(SqlAlchemyOutboxRepository[AnalysisEventOutbox]):
    model = AnalysisEventOutbox
