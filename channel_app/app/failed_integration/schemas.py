from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class FailedIntegrationRead(BaseModel):
    id: int
    channel_id: Optional[int] = None
    content_type: Optional[str] = None
    object_id: int
    entity_name: Optional[str] = None
    entity_display: Optional[str] = None
    reason_type: Optional[str] = None
    is_active: bool = True
    retry_count: int = 0
    max_retry_count: int = 0
    remaining_attempts: int = 0
    expiration_date: Optional[datetime] = None
    created_date: datetime
    modified_date: datetime
    integration_action_remote_id: Optional[str] = None
    batch_request_id: Optional[str] = None
    log_id: Optional[str] = None


class FailedIntegrationsResponse(BaseModel):
    total: int
    items: List[FailedIntegrationRead]


class FailedIntegrationConfSection(BaseModel):
    MAX_RETRY_COUNT: int
    EXPIRATION_DATE: int
    RETRY_INTERVAL: int


class FailedIntegrationConf(BaseModel):
    product: Optional[FailedIntegrationConfSection] = None
    order: Optional[FailedIntegrationConfSection] = None
    DEFAULT: Optional[FailedIntegrationConfSection] = None


class FailedIntegrationBulkDeleteRequest(BaseModel):
    ids: List[int] = Field(..., min_length=1, max_length=200)


class FailedIntegrationBulkDeleteFailure(BaseModel):
    id: int
    error: str


class FailedIntegrationBulkDeleteResponse(BaseModel):
    deleted: int
    failed: List[FailedIntegrationBulkDeleteFailure]
