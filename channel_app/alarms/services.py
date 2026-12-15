"""Reads log data and evaluates alarm rules.

Only the log database is read: no Omnitron or marketplace request.
"""
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy.orm import Session

from channel_app.alarms.config import AlarmConfig, load_alarm_config
from channel_app.alarms.rules import (
    CRITICAL,
    WARNING,
    Alarm,
    FlowRun,
    RejectedRun,
    evaluate,
)
from channel_app.database.models import LogFlowLastRunModel, LogFlowModel


def _str_or_none(value) -> Optional[str]:
    return str(value) if value is not None else None


class AlarmService:
    def __init__(self, config: Optional[AlarmConfig] = None):
        self.config = config or load_alarm_config()

    def get_active_alarms(
        self, session: Session, now: Optional[datetime] = None
    ) -> List[Alarm]:
        now = now or datetime.now(timezone.utc)
        since = now - timedelta(minutes=self.config.rejected_window_minutes)

        heartbeats = [
            FlowRun(
                flow_name=row.flow_name,
                last_run_at=row.last_run_at,
                last_status=row.last_status,
                last_transaction_id=_str_or_none(row.last_transaction_id),
            )
            for row in session.query(LogFlowLastRunModel).all()
        ]
        rejected_runs = [
            RejectedRun(
                flow_name=row.flow_name,
                failed_rows_count=row.failed_rows_count,
                reasons_summary=row.reasons_summary,
                transaction_id=_str_or_none(row.transaction_id),
                started_at=row.started_at,
            )
            for row in session.query(
                LogFlowModel.flow_name,
                LogFlowModel.failed_rows_count,
                LogFlowModel.reasons_summary,
                LogFlowModel.transaction_id,
                LogFlowModel.started_at,
            )
            .filter(
                LogFlowModel.started_at >= since,
                LogFlowModel.failed_rows_count > 0,
            )
            .all()
        ]
        return evaluate(heartbeats, rejected_runs, self.config, now)

    @staticmethod
    def count_by_severity(alarms: List[Alarm]) -> dict:
        counts = {CRITICAL: 0, WARNING: 0}
        for alarm in alarms:
            counts[alarm.severity] = counts.get(alarm.severity, 0) + 1
        return counts
