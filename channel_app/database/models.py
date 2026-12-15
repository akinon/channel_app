from datetime import datetime, timezone
import uuid
from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Enum as SqlEnum, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, relationship

from channel_app.logs.enums import LogFlowAuthor, LogStepStatus


class Base(DeclarativeBase):
    pass


class LogFlowModel(Base):
    __tablename__ = "log_flows"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    transaction_id = Column(UUID(as_uuid=True), unique=True, nullable=False)
    flow_name = Column(String(255), nullable=False)
    flow_author = Column(SqlEnum(LogFlowAuthor), default=LogFlowAuthor.system, nullable=False)

    started_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    ended_at = Column(DateTime(timezone=True), nullable=True)

    status = Column(SqlEnum(LogStepStatus), nullable=True)
    s3_key = Column(Text, nullable=True)

    total_steps = Column(Integer, nullable=False, default=0, server_default="0")
    failed_steps_count = Column(Integer, nullable=False, default=0, server_default="0")
    failed_rows_count = Column(Integer, nullable=False, default=0, server_default="0")
    reasons_summary = Column(JSONB, nullable=True)

    def __repr__(self):
        return f"<FlowLog(transaction_id={self.transaction_id}, flow_name={self.flow_name})>"
    

class LogStepModel(Base):
    __tablename__ = "log_steps"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    flow_id = Column(UUID(as_uuid=True), ForeignKey("log_flows.id", ondelete="CASCADE"), nullable=False)
    step_name = Column(String(255), nullable=False)
    status = Column(SqlEnum(LogStepStatus, native_enum=False), nullable=False)
    start_time = Column(DateTime(timezone=True), nullable=False)
    end_time = Column(DateTime(timezone=True))
    duration_ms = Column(Integer)
    error_message = Column(String)
    step_metadata = Column(JSON)
    remote_io = Column(Boolean, nullable=False, default=False, server_default="false")

    exceptions = relationship("LogStepExceptionModel", back_populates="step", cascade="all, delete-orphan")
    

class LogStepExceptionModel(Base):
    __tablename__ = "log_step_exceptions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    step_id = Column(UUID(as_uuid=True), ForeignKey("log_steps.id", ondelete="CASCADE"), nullable=False)
    type = Column(String(128), nullable=False)
    message = Column(String)
    traceback = Column(String)
    created_at = Column(DateTime(timezone=True), nullable=False)

    step = relationship("LogStepModel", back_populates="exceptions")


class LogEntityEventModel(Base):
    __tablename__ = "log_entity_events"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    flow_id = Column(UUID(as_uuid=True), ForeignKey("log_flows.id", ondelete="CASCADE"), nullable=False)
    entity_type = Column(String(32), nullable=False)
    entity_id = Column(String(128), nullable=False)
    step_name = Column(String(128), nullable=False)
    event_kind = Column(String(16), nullable=False)
    summary = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        Index("ix_entity_events_entity", "entity_id", "created_at"),
        Index("ix_entity_events_flow", "flow_id"),
        Index("ix_entity_events_at", "created_at"),
    )


class LogFlowLastRunModel(Base):
    """Her flow_name için son çalışma özeti (heartbeat).

    No-op koşular log_flows'a yazılmadığından "bu task en son ne zaman
    çalıştı?" bilgisi tek başına log_flows'tan türetilemez. Bu tablo flow_name
    başına tek satır tutar ve her save()'de (no-op dahil) upsert edilir;
    böylece dashboard gürültüsüz bir canlılık/son-çalışma görünümü sunar.
    """

    __tablename__ = "log_flow_last_runs"

    flow_name = Column(String(255), primary_key=True)
    last_run_at = Column(DateTime(timezone=True), nullable=False)
    # Düz string ("SUCCESS"/"FAILURE"/"IN_PROGRESS") — sadece görüntü için;
    # enum read coercion'ından kaçınmak için SqlEnum kullanmıyoruz.
    last_status = Column(String(32), nullable=True)
    last_transaction_id = Column(UUID(as_uuid=True), nullable=True)
    last_failed_rows_count = Column(Integer, nullable=False, default=0, server_default="0")
    last_total_steps = Column(Integer, nullable=False, default=0, server_default="0")
    persisted = Column(Boolean, nullable=False, default=False, server_default="false")
    last_s3_key = Column(Text, nullable=True)

    def __repr__(self):
        return f"<LogFlowLastRun(flow_name={self.flow_name}, last_run_at={self.last_run_at})>"
