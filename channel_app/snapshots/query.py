"""DuckDB-backed diff queries over marketplace and Omnitron snapshots.

Diffs are computed on demand from the two snapshot parquet files. No
pre-computed diff artifact is materialized; SQL handles JOIN, filter, and
pagination at query time. CSV export streams via the pyarrow CSV writer.
"""
from __future__ import annotations

import io
import os
from typing import Any, Iterator, Literal

import duckdb

from .schemas import SNAPSHOT_MARKETPLACE, SNAPSHOT_OMNITRON
from .storage import SnapshotStorage

DiffType = Literal["product_only_in_marketplace", "product_only_in_omnitron", "price", "stock"]
DIFF_TYPES: tuple[DiffType, ...] = (
    "product_only_in_marketplace",
    "product_only_in_omnitron",
    "price",
    "stock",
)

_DEFAULT_PAGE_SIZE = 50
_MAX_PAGE_SIZE = 500


class DiffQuery:
    """Run on-the-fly diff queries against snapshot parquet files via DuckDB."""

    def __init__(self, storage: SnapshotStorage):
        self._storage = storage

    def counts(self, sellable_only: bool = False) -> dict[str, int]:
        """Return the total row count for every diff type in a single connection.

        sellable_only=True: price/stock diff'leri yalnızca satılabilir ürünlerle
        (iki tarafta stoklu + pazaryerinde onaylı/satışta) sayar.
        """
        result: dict[str, int] = {}
        with self._duckdb() as con:
            for diff_type in DIFF_TYPES:
                select_sql, where_clause, params = _build_query(
                    diff_type, sku_filter=None, min_diff=None,
                    sellable_only=sellable_only,
                )
                total = con.execute(
                    f"SELECT COUNT(*) FROM ({select_sql}{where_clause}) sub",
                    params,
                ).fetchone()[0]
                result[diff_type] = int(total)
        return result

    def summary(self, sellable_only: bool = False) -> dict[str, int]:
        """Return per-snapshot SKU/stock totals together with diff counts.

        Powers the dashboard widgets in a single round-trip; every value is
        derived from the marketplace and omnitron parquet views via DuckDB.
        sellable_only=True: price/stock diff sayıları yalnızca satılabilir
        ürünleri (iki tarafta stoklu) kapsar.
        """
        result: dict[str, int] = {}
        with self._duckdb() as con:
            for table in ("marketplace", "omnitron"):
                row = con.execute(
                    f"SELECT COUNT(*), COALESCE(SUM(stock), 0) FROM {table}"
                ).fetchone()
                result[f"{table}_sku_count"] = int(row[0])
                result[f"{table}_total_stock"] = int(row[1])

            # "Satılabilir" metrikleri: toplam SKU yanıltıcıdır (katalogda olup
            # gönderilmeyen/stoksuz ürünler dahil). Marketplace'te fiilen satışa
            # açık = onaylı + satışta + stoklu; Omnitron tarafında stoğu olan.
            result["marketplace_sellable_count"] = int(
                con.execute(
                    "SELECT COUNT(*) FROM marketplace "
                    "WHERE approved AND onsale AND stock > 0"
                ).fetchone()[0]
            )
            result["omnitron_in_stock_count"] = int(
                con.execute(
                    "SELECT COUNT(*) FROM omnitron WHERE stock > 0"
                ).fetchone()[0]
            )

            for diff_type in DIFF_TYPES:
                select_sql, where_clause, params = _build_query(
                    diff_type, sku_filter=None, min_diff=None,
                    sellable_only=sellable_only,
                )
                total = con.execute(
                    f"SELECT COUNT(*) FROM ({select_sql}{where_clause}) sub",
                    params,
                ).fetchone()[0]
                result[diff_type] = int(total)
        return result

    def query(
        self,
        diff_type: DiffType,
        page: int = 1,
        size: int = _DEFAULT_PAGE_SIZE,
        sku_filter: str | None = None,
        min_diff: float | None = None,
        sellable_only: bool = False,
    ) -> dict[str, Any]:
        if diff_type not in DIFF_TYPES:
            raise ValueError(f"unknown diff_type: {diff_type}")
        size = max(1, min(size, _MAX_PAGE_SIZE))
        page = max(1, page)
        offset = (page - 1) * size

        select_sql, where_clause, params = _build_query(
            diff_type, sku_filter, min_diff, sellable_only=sellable_only
        )
        with self._duckdb() as con:
            total = con.execute(
                f"SELECT COUNT(*) FROM ({select_sql}{where_clause}) sub",
                params,
            ).fetchone()[0]
            rows = (
                con.execute(
                    f"{select_sql}{where_clause} ORDER BY sku LIMIT ? OFFSET ?",
                    params + [size, offset],
                )
                .fetch_arrow_table()
                .to_pylist()
            )
        return {"total": int(total), "items": rows, "page": page, "size": size}

    def export_csv(
        self,
        diff_type: DiffType,
        sku_filter: str | None = None,
        min_diff: float | None = None,
        sellable_only: bool = False,
    ) -> Iterator[bytes]:
        if diff_type not in DIFF_TYPES:
            raise ValueError(f"unknown diff_type: {diff_type}")
        select_sql, where_clause, params = _build_query(
            diff_type, sku_filter, min_diff, sellable_only=sellable_only
        )
        with self._duckdb() as con:
            arrow = con.execute(
                f"{select_sql}{where_clause} ORDER BY sku",
                params,
            ).fetch_arrow_table()
        try:
            import pyarrow.csv as pa_csv
        except ImportError as exc:
            raise RuntimeError("pyarrow is required for CSV export") from exc
        buffer = io.BytesIO()
        pa_csv.write_csv(arrow, buffer)
        buffer.seek(0)
        while True:
            chunk = buffer.read(65536)
            if not chunk:
                return
            yield chunk

    def _duckdb(self) -> duckdb.DuckDBPyConnection:
        con = duckdb.connect()
        marketplace_uri = self._storage.uri_for_parquet(SNAPSHOT_MARKETPLACE)
        omnitron_uri = self._storage.uri_for_parquet(SNAPSHOT_OMNITRON)
        if marketplace_uri.startswith("s3://") or omnitron_uri.startswith("s3://"):
            _configure_s3(con)
        con.execute(
            f"CREATE OR REPLACE VIEW marketplace AS SELECT * FROM read_parquet('{marketplace_uri}')"
        )
        con.execute(
            f"CREATE OR REPLACE VIEW omnitron AS SELECT * FROM read_parquet('{omnitron_uri}')"
        )
        return con


# "Satılabilir" diff filtresi: fark yalnızca gerçekten satılabilir ürünlerde
# anlamlıdır — hem Omnitron'da stoklu (o.stock>0) hem pazaryerinde onaylı+satışta+
# stoklu. Aksi halde katalogda olup satılmayan ürünler diff sayısını şişirir
# (ör. price diff 3689 -> 2). Yalnızca price/stock diff'lerine uygulanır.
_SELLABLE_PREDICATE = (
    "o.stock > 0 AND m.approved AND m.onsale AND m.stock > 0"
)


def _build_query(
    diff_type: DiffType,
    sku_filter: str | None,
    min_diff: float | None,
    sellable_only: bool = False,
) -> tuple[str, str, list[Any]]:
    params: list[Any] = []
    where_parts: list[str] = []

    if diff_type == "product_only_in_marketplace":
        select_sql = (
            "SELECT m.sku AS sku, NULL AS pk, NULL AS name, "
            "'only_in_marketplace' AS side "
            "FROM marketplace m LEFT JOIN omnitron o USING(sku) "
            "WHERE o.pk IS NULL"
        )
    elif diff_type == "product_only_in_omnitron":
        select_sql = (
            "SELECT o.sku AS sku, o.pk AS pk, o.name AS name, "
            "'only_in_omnitron' AS side "
            "FROM omnitron o LEFT JOIN marketplace m USING(sku) "
            "WHERE m.sku IS NULL"
        )
    elif diff_type == "price":
        select_sql = (
            "SELECT o.sku AS sku, o.pk AS pk, "
            "o.price AS omnitron_price, m.price AS marketplace_price, "
            "ABS(o.price - m.price) AS abs_diff, "
            "o.price_modified_date AS omnitron_modified_date "
            "FROM omnitron o JOIN marketplace m USING(sku) "
            "WHERE o.price IS NOT NULL AND m.price IS NOT NULL "
            "AND o.price <> m.price"
        )
        if sellable_only:
            where_parts.append(_SELLABLE_PREDICATE)
        if min_diff is not None:
            where_parts.append("ABS(o.price - m.price) >= ?")
            params.append(min_diff)
    elif diff_type == "stock":
        select_sql = (
            "SELECT o.sku AS sku, o.pk AS pk, "
            "o.stock AS omnitron_stock, m.stock AS marketplace_stock, "
            "ABS(o.stock - m.stock) AS abs_diff, "
            "o.stock_modified_date AS omnitron_modified_date "
            "FROM omnitron o JOIN marketplace m USING(sku) "
            "WHERE o.stock IS NOT NULL AND m.stock IS NOT NULL "
            "AND o.stock <> m.stock"
        )
        if sellable_only:
            where_parts.append(_SELLABLE_PREDICATE)
        if min_diff is not None:
            where_parts.append("ABS(o.stock - m.stock) >= ?")
            params.append(int(min_diff))
    else:  # pragma: no cover
        raise ValueError(f"unknown diff_type: {diff_type}")

    if sku_filter:
        sku_alias = "m.sku" if diff_type == "product_only_in_marketplace" else "o.sku"
        where_parts.append(f"{sku_alias} LIKE ?")
        params.append(f"%{sku_filter}%")

    where_clause = ""
    if where_parts:
        where_clause = " AND " + " AND ".join(where_parts)
    return select_sql, where_clause, params


def _configure_s3(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("INSTALL httpfs")
    con.execute("LOAD httpfs")
    region = os.getenv("S3_REGION_NAME") or os.getenv("AWS_REGION")
    if region:
        con.execute(f"SET s3_region='{region}'")
    access_key = os.getenv("AWS_ACCESS_KEY_ID")
    if access_key:
        con.execute(f"SET s3_access_key_id='{access_key}'")
    secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")
    if secret_key:
        con.execute(f"SET s3_secret_access_key='{secret_key}'")
