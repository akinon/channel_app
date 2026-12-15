"""Entity summary builders for outbound log events.

Each builder takes a domain object (ProductStock, ProductPrice, Product, Order)
and returns a 3-tuple `(entity_type, entity_id, summary_dict_or_None)` used to
populate `LogEntityEventModel` rows in `LogService.save()`.

Builders are registered per step_name. Extensions (per-integration) can register
their own via `register_summary_builder`. Unknown steps produce no summary —
`build_entity_tuple` returns None and no event is emitted for that object.

All builders are invoked through `build_entity_tuple`, which wraps the call in
an exception-safe shell so missing attributes or partial objects never break
logging.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional, Tuple

logger = logging.getLogger(__name__)


EntityTuple = Tuple[str, str, Optional[dict]]
Builder = Callable[[Any], Optional[EntityTuple]]


def _product_identity(obj) -> Optional[Tuple[str, str]]:
    """SKU when the related product is loaded, else the product pk.

    Default stock/price flows send ProductStock/ProductPrice objects whose
    `product` is a pk; only `add_product_objects=True` loads Product objects.
    """
    product = getattr(obj, "product", None)
    sku = getattr(product, "sku", None) if product is not None else getattr(obj, "sku", None)
    if sku:
        return "sku", str(sku)
    if isinstance(product, (int, str)) and not isinstance(product, bool) and str(product):
        return "product", str(product)
    return None


def _sku_stock(obj) -> Optional[EntityTuple]:
    identity = _product_identity(obj)
    if not identity:
        return None
    return (*identity, {"stock": getattr(obj, "stock", None)})


def _sku_price(obj) -> Optional[EntityTuple]:
    identity = _product_identity(obj)
    if not identity:
        return None
    return (
        *identity,
        {
            "price": getattr(obj, "price", None),
            "retail_price": getattr(obj, "retail_price", None),
        },
    )


def _sku_product(obj) -> Optional[EntityTuple]:
    sku = getattr(obj, "sku", None)
    if not sku:
        return None
    return ("sku", str(sku), None)


def _attr(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _deleted_product(obj) -> Optional[EntityTuple]:
    """Delete flows send IntegrationActions (content_object = product)."""
    sku = _attr(obj, "sku")
    if not sku:
        content = _attr(obj, "content_object")
        sku = _attr(content, "sku") if content is not None else None
    if sku:
        return ("sku", str(sku), None)
    remote_id = _attr(obj, "remote_id")
    if remote_id:
        return ("remote_id", str(remote_id), None)
    return None


def _order_number(obj) -> Optional[EntityTuple]:
    number = _attr(obj, "number") or _attr(obj, "order_number")
    if not number:
        return None
    status = _attr(obj, "status")
    return ("order_number", str(number), {"status": status} if status else None)


SUMMARY_BUILDERS: dict[str, Builder] = {
    "send_inserted_stocks": _sku_stock,
    "send_updated_stocks": _sku_stock,
    "send_inserted_prices": _sku_price,
    "send_updated_prices": _sku_price,
    "send_inserted_products": _sku_product,
    "send_updated_products": _sku_product,
    "send_deleted_products": _deleted_product,
    "send_updated_orders": _order_number,
    "create_order": _order_number,
    "process_order": _order_number,
    "partial_cancel": _order_number,
    "create_cancel": _order_number,
    "update_order_items": _order_number,
    "create_cancellation_request": _order_number,
    "update_cancellation_request": _order_number,
}


def register_summary_builder(step_name: str, builder: Builder) -> None:
    """Registers or overrides a builder for the given step_name."""
    SUMMARY_BUILDERS[step_name] = builder


def build_entity_tuple(step_name: str, obj: Any) -> Optional[EntityTuple]:
    """Resolves and invokes a builder for the step, swallowing failures.

    Returns None when no builder is registered, the object lacks the required
    attributes, or the builder raises. Keeps LogService.save() robust against
    partially-loaded domain objects.
    """
    builder = SUMMARY_BUILDERS.get(step_name)
    if builder is None:
        return None
    try:
        return builder(obj)
    except Exception as exc:  # noqa: BLE001 — best-effort telemetry
        logger.debug("summary builder failed for %s: %s", step_name, exc)
        return None
