"""Pure alarm rules over log data.

Alarms are stateless: they are evaluated from the heartbeat table and
recent flows on every request and disappear once the condition clears. The
clock is passed in, so the rules are deterministic and testable.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

from channel_app.alarms.config import AlarmConfig
from channel_app.logs.enums import LogStepStatus

CRITICAL = "critical"
WARNING = "warning"
_SEVERITY_RANK = {CRITICAL: 0, WARNING: 1}
TOP_REASONS = 3


@dataclass(frozen=True)
class FlowRun:
    """Last run of a flow (one row of ``log_flow_last_runs``)."""

    flow_name: str
    last_run_at: datetime
    last_status: Optional[str]
    last_transaction_id: Optional[str]


@dataclass(frozen=True)
class RejectedRun:
    """A persisted flow run that had rejected rows (``log_flows``)."""

    flow_name: str
    failed_rows_count: int
    reasons_summary: Optional[Dict[str, int]]
    transaction_id: Optional[str]
    started_at: datetime


@dataclass
class Alarm:
    type: str
    severity: str
    flow_name: str
    message: str
    last_run_at: Optional[datetime] = None
    transaction_id: Optional[str] = None
    details: dict = field(default_factory=dict)


def evaluate(
    heartbeats: Iterable[FlowRun],
    rejected_runs: Iterable[RejectedRun],
    config: AlarmConfig,
    now: datetime,
) -> List[Alarm]:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    last_runs = {run.flow_name: run for run in heartbeats}
    alarms = [
        *_stale_alarms(last_runs, config, now),
        *_failing_alarms(last_runs),
        *_rejected_alarms(last_runs, rejected_runs, config, now),
    ]
    oldest = datetime.min.replace(tzinfo=now.tzinfo)
    alarms.sort(
        key=lambda a: (_SEVERITY_RANK[a.severity], a.last_run_at or oldest, a.flow_name)
    )
    return alarms


def _stale_alarms(last_runs, config, now):
    for flow_name, max_silence in sorted(config.stale_flows.items()):
        run = last_runs.get(flow_name)
        if run is None:
            yield Alarm(
                type="never_ran",
                severity=WARNING,
                flow_name=flow_name,
                message=(
                    f"{flow_name} has never run; it is expected at least every "
                    f"{max_silence} minutes."
                ),
                details={"max_silence_minutes": max_silence},
            )
            continue
        silent_minutes = int((now - run.last_run_at).total_seconds() // 60)
        if now - run.last_run_at > timedelta(minutes=max_silence):
            yield Alarm(
                type="stale",
                severity=CRITICAL,
                flow_name=flow_name,
                message=(
                    f"{flow_name} has not run for {silent_minutes} minutes "
                    f"(expected at least every {max_silence} minutes)."
                ),
                last_run_at=run.last_run_at,
                transaction_id=run.last_transaction_id,
                details={
                    "max_silence_minutes": max_silence,
                    "silent_minutes": silent_minutes,
                },
            )


def _failing_alarms(last_runs):
    for flow_name, run in sorted(last_runs.items()):
        if run.last_status == LogStepStatus.failure.value:
            yield Alarm(
                type="failing",
                severity=CRITICAL,
                flow_name=flow_name,
                message=f"The last run of {flow_name} failed.",
                last_run_at=run.last_run_at,
                transaction_id=run.last_transaction_id,
            )


def _rejected_alarms(last_runs, rejected_runs, config, now):
    since = now - timedelta(minutes=config.rejected_window_minutes)
    by_flow: Dict[str, List[RejectedRun]] = {}
    for run in rejected_runs:
        if run.started_at >= since and run.failed_rows_count > 0:
            by_flow.setdefault(run.flow_name, []).append(run)

    for flow_name, runs in sorted(by_flow.items()):
        total = sum(run.failed_rows_count for run in runs)
        if total < config.rejected_threshold:
            continue
        reasons: Dict[str, int] = {}
        for run in runs:
            for reason, count in (run.reasons_summary or {}).items():
                reasons[reason] = reasons.get(reason, 0) + int(count or 0)
        top = sorted(reasons.items(), key=lambda item: (-item[1], item[0]))
        latest = max(runs, key=lambda run: run.started_at)
        heartbeat = last_runs.get(flow_name)
        yield Alarm(
            type="rejected_rows",
            severity=WARNING,
            flow_name=flow_name,
            message=(
                f"{total} rows of {flow_name} were rejected in the last "
                f"{config.rejected_window_minutes} minutes."
            ),
            last_run_at=heartbeat.last_run_at if heartbeat else latest.started_at,
            transaction_id=latest.transaction_id,
            details={
                "rejected_count": total,
                "window_minutes": config.rejected_window_minutes,
                "threshold": config.rejected_threshold,
                "top_reasons": [
                    {"reason": reason, "count": count}
                    for reason, count in top[:TOP_REASONS]
                ],
            },
        )
