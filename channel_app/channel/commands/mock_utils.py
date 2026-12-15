"""Helpers shared by the library's mock channel commands.

The mock commands stand in for a marketplace so a channel app runs end to end
before a real integration exists.
"""
from typing import Any, Iterable, List

from channel_app.omnitron.constants import ResponseStatus


def is_sync(command) -> bool:
    """Whether the service asked for a synchronous send.

    Services pass `is_sync=...`, which the command stores as `param_is_sync`;
    a command class may still set `param_sync` as its own default.
    """
    return bool(getattr(command, "param_is_sync", getattr(command, "param_sync", True)))


def sku_of(obj: Any) -> str:
    """The SKU a marketplace knows the object by.

    Products carry it directly. ProductPrice / ProductStock carry it on their
    `product`, which is only a Product object when the service loads product
    objects; otherwise it is a pk and there is no SKU to send.
    """
    sku = getattr(obj, "sku", None)
    if sku:
        return str(sku)
    product = getattr(obj, "product", None)
    sku = getattr(product, "sku", None)
    if sku:
        return str(sku)
    raise ValueError(
        f"{type(obj).__name__} {getattr(obj, 'pk', '')} has no SKU: a marketplace needs "
        "the product's SKU. Call the service with add_product_objects=True."
    )


def successful_rows(objects: Iterable[Any], prefix: str) -> List[dict]:
    """One successful marketplace answer per sent object."""
    return [
        {
            "sku": sku_of(obj),
            "message": "",
            "remote_id": f"{prefix}_{index}",
            "status": ResponseStatus.success,
        }
        for index, obj in enumerate(objects)
    ]
