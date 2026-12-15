from typing import Optional

from fastapi import APIRouter, Query

from channel_app.app.failed_integration.schemas import (
    FailedIntegrationBulkDeleteRequest,
    FailedIntegrationBulkDeleteResponse,
    FailedIntegrationConf,
    FailedIntegrationsResponse,
)
from channel_app.app.failed_integration.service import FailedIntegrationService


router = APIRouter()


def _get_service() -> FailedIntegrationService:
    return FailedIntegrationService()


@router.get("/failed-integrations", response_model=FailedIntegrationsResponse)
def list_failed_integrations(
    content_type: Optional[str] = Query(None, description="'product' or 'order'"),
    reason_type: Optional[str] = Query(
        None, description="'mapping' | 'remote' | 'channel_app'"
    ),
    is_active: Optional[bool] = Query(True),
    q: Optional[str] = Query(None, description="SKU or order number search"),
    limit: int = Query(50, ge=1, le=250),
    offset: int = Query(0, ge=0),
):
    return _get_service().list(
        filters={
            "content_type": content_type,
            "reason_type": reason_type,
            "is_active": is_active,
            "q": q,
        },
        limit=limit,
        offset=offset,
    )


@router.post(
    "/failed-integrations/bulk-delete",
    response_model=FailedIntegrationBulkDeleteResponse,
)
def bulk_delete_failed_integrations(payload: FailedIntegrationBulkDeleteRequest):
    return _get_service().delete_bulk(payload.ids)


@router.get("/failed-integrations/conf", response_model=FailedIntegrationConf)
def get_failed_integration_conf():
    return _get_service().get_conf()


@router.patch("/failed-integrations/conf", response_model=FailedIntegrationConf)
def update_failed_integration_conf(payload: FailedIntegrationConf):
    return _get_service().update_conf(payload.model_dump(exclude_none=True))


@router.delete("/failed-integrations/{pk}")
def delete_failed_integration(pk: int):
    _get_service().delete(pk)
    return {"ok": True}
