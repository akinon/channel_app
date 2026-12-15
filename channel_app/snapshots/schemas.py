"""Parquet schema definitions for marketplace and Omnitron snapshot tables.

Diffs are computed at query time via DuckDB SQL; no pre-computed diff parquet
is materialized. Decimal columns use a (12, 2) precision/scale suitable for
most currencies; extend if multi-currency or higher precision is required.
"""
from __future__ import annotations

import pyarrow as pa

MANIFEST_VERSION = "1.0"

PRICE_TYPE = pa.decimal128(12, 2)
STOCK_TYPE = pa.int32()
TS_TYPE = pa.timestamp("us", tz="UTC")

MARKETPLACE_PRODUCTS_SCHEMA = pa.schema([
    pa.field("sku", pa.string(), nullable=False),
    pa.field("price", PRICE_TYPE, nullable=True),
    pa.field("stock", STOCK_TYPE, nullable=True),
    pa.field("approved", pa.bool_(), nullable=True),
    pa.field("onsale", pa.bool_(), nullable=True),
    pa.field("modified_date", TS_TYPE, nullable=True),
])

OMNITRON_PRODUCTS_SCHEMA = pa.schema([
    pa.field("pk", pa.int64(), nullable=False),
    pa.field("sku", pa.string(), nullable=False),
    pa.field("name", pa.string(), nullable=True),
    pa.field("price", PRICE_TYPE, nullable=True),
    pa.field("stock", STOCK_TYPE, nullable=True),
    pa.field("price_modified_date", TS_TYPE, nullable=True),
    pa.field("stock_modified_date", TS_TYPE, nullable=True),
    pa.field("modified_date", TS_TYPE, nullable=True),
])

SNAPSHOT_MARKETPLACE = "marketplace"
SNAPSHOT_OMNITRON = "omnitron"

SNAPSHOT_SCHEMAS = {
    SNAPSHOT_MARKETPLACE: MARKETPLACE_PRODUCTS_SCHEMA,
    SNAPSHOT_OMNITRON: OMNITRON_PRODUCTS_SCHEMA,
}

SNAPSHOT_PARQUET_FILES = {
    SNAPSHOT_MARKETPLACE: "marketplace_products.parquet",
    SNAPSHOT_OMNITRON: "omnitron_products.parquet",
}

SNAPSHOT_MANIFEST_FILES = {
    SNAPSHOT_MARKETPLACE: "marketplace_manifest.json",
    SNAPSHOT_OMNITRON: "omnitron_manifest.json",
}
