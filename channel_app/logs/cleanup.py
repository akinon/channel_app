"""Log retention — deletes LogFlow (+ cascade steps/exceptions) older than the
configured window. Designed to be invoked from a Celery beat task in the host
integration (e.g. boyner_channel_app).

S3 objects are dropped alongside the DB rows. If S3 bucket lifecycle rules are
also configured, this is a belt-and-suspenders safety net.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import scoped_session, sessionmaker

from channel_app.database.models import LogFlowModel
from channel_app.database.services import DatabaseService
from channel_app.logs.services import create_storage_client


logger = logging.getLogger(__name__)


DEFAULT_RETENTION_DAYS = 30
DEFAULT_BATCH_SIZE = 500


def delete_old_logs(
    retention_days: Optional[int] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict:
    """
    Deletes LogFlow rows older than the cutoff. Cascade drops associated steps
    and exceptions; the corresponding S3/file object is also removed.

    :param retention_days: Days to keep. Falls back to LOG_RETENTION_DAYS env
        then DEFAULT_RETENTION_DAYS.
    :param batch_size: Number of flows processed per batch (keeps memory flat
        on large cleanups).
    :returns: Summary dict with counts of flows/files removed.
    """
    days = retention_days or int(
        os.getenv("LOG_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))
    )
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    engine = DatabaseService().create_engine()
    session_factory = scoped_session(sessionmaker(bind=engine))
    storage = create_storage_client()

    removed_flows = 0
    removed_files = 0
    failed_files = 0

    while True:
        session = session_factory()
        try:
            batch = (
                session.query(LogFlowModel)
                .filter(LogFlowModel.started_at < cutoff)
                .order_by(LogFlowModel.started_at.asc())
                .limit(batch_size)
                .all()
            )
            if not batch:
                break

            for flow in batch:
                s3_key = flow.s3_key
                session.delete(flow)  # cascade removes steps & exceptions
                removed_flows += 1
                if not s3_key:
                    continue
                try:
                    _delete_storage_object(storage, s3_key)
                    removed_files += 1
                except Exception as exc:  # best-effort; DB delete is the source of truth
                    failed_files += 1
                    logger.warning(
                        "Failed to delete log file %s: %s", s3_key, exc
                    )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    summary = {
        "retention_days": days,
        "cutoff": cutoff.isoformat(),
        "removed_flows": removed_flows,
        "removed_files": removed_files,
        "failed_files": failed_files,
    }
    logger.info("Log retention cleanup complete: %s", summary)
    return summary


def _delete_storage_object(storage, key: str) -> None:
    """Best-effort delete across LocalStorageClient / S3Client."""
    if hasattr(storage, "delete_object"):
        storage.delete_object(key)
        return
    # Fallback for clients without an explicit delete_object method.
    client = getattr(storage, "client", None)
    bucket = getattr(storage, "bucket", None)
    if client is not None and bucket is not None:
        client.delete_object(Bucket=bucket, Key=key)
        return
    base_path = getattr(storage, "base_path", None)
    if base_path is not None:
        path = os.path.join(base_path, key)
        if os.path.exists(path):
            os.remove(path)
