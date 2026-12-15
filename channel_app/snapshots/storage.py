"""Snapshot parquet + manifest storage — framework layer.

A backend (local fs, S3, etc.) is hidden behind the ``_StorageBackend``
dataclass; ``SnapshotStorage`` itself is provider-agnostic. To add a new
provider, write a ``_build_*_backend`` function and add one branch to the
``_build_backend`` factory.

Atomic write pattern: parquet payloads are first written to ``{file}.tmp``
and then moved to the final name once writing succeeds. Each snapshot has
its own manifest file so parallel snapshot tasks do not collide on a single
manifest.

The tenant must pass an explicit ``prefix`` to the constructor. The
framework does not assume a default tenant identifier.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

import pyarrow as pa
import pyarrow.parquet as pq
from pyarrow import fs as pa_fs

from .schemas import (
    MANIFEST_VERSION,
    SNAPSHOT_MANIFEST_FILES,
    SNAPSHOT_PARQUET_FILES,
    SNAPSHOT_SCHEMAS,
)

PARQUET_COMPRESSION = "zstd"
_LOCAL_TRUTHY = ("true", "1", "yes")


def _is_local_storage() -> bool:
    return os.getenv("USE_LOCAL_STORAGE", "").lower() in _LOCAL_TRUTHY


@dataclass(frozen=True)
class _StorageBackend:
    filesystem: pa_fs.FileSystem
    root: str
    _uri_scheme: str | None  # None → local path; "s3" → s3://...

    def fs_path(self, relative: str) -> str:
        return f"{self.root}/{relative}"

    def uri(self, relative: str) -> str:
        path = self.fs_path(relative)
        return f"{self._uri_scheme}://{path}" if self._uri_scheme else path


def _build_backend(prefix: str) -> _StorageBackend:
    prefix = prefix.strip("/")
    if _is_local_storage():
        return _build_local_backend(prefix)
    return _build_s3_backend(prefix)


def _build_local_backend(prefix: str) -> _StorageBackend:
    base = os.getenv("LOCAL_STORAGE_PATH", "./local_storage")
    root = os.path.abspath(os.path.join(base, prefix))
    os.makedirs(root, exist_ok=True)
    return _StorageBackend(
        filesystem=pa_fs.LocalFileSystem(),
        root=root,
        _uri_scheme=None,
    )


def _build_s3_backend(prefix: str) -> _StorageBackend:
    bucket = os.getenv("S3_BUCKET_NAME")
    if not bucket:
        raise RuntimeError(
            "S3_BUCKET_NAME env is empty — set USE_LOCAL_STORAGE=true for dev mode."
        )
    region = os.getenv("S3_REGION_NAME") or None
    return _StorageBackend(
        filesystem=pa_fs.S3FileSystem(region=region),
        root=f"{bucket}/{prefix}",
        _uri_scheme="s3",
    )


class SnapshotStorage:
    """Provider-agnostic storage for snapshot parquet files and manifests."""

    def __init__(self, prefix: str):
        if not prefix:
            raise ValueError("SnapshotStorage prefix must not be empty")
        self._backend = _build_backend(prefix)

    @property
    def _fs(self) -> pa_fs.FileSystem:
        return self._backend.filesystem

    def uri_for_parquet(self, snapshot_name: str) -> str:
        """Return a URI consumable by DuckDB (s3:// or absolute local path)."""
        return self._backend.uri(SNAPSHOT_PARQUET_FILES[snapshot_name])

    def write_parquet_stream(
        self,
        snapshot_name: str,
        batches: Iterable[pa.RecordBatch],
    ) -> int:
        """Stream RecordBatch chunks into a parquet file. Atomic: write to
        ``.tmp`` first, then move to the final name. Returns the total row
        count written.
        """
        schema = SNAPSHOT_SCHEMAS[snapshot_name]
        final_path = self._backend.fs_path(SNAPSHOT_PARQUET_FILES[snapshot_name])
        tmp_path = f"{final_path}.tmp"

        row_count = 0
        with self._fs.open_output_stream(tmp_path) as sink:
            writer = pq.ParquetWriter(sink, schema, compression=PARQUET_COMPRESSION)
            try:
                for batch in batches:
                    if batch.schema != schema:
                        batch = batch.cast(schema)
                    writer.write_batch(batch)
                    row_count += batch.num_rows
            finally:
                writer.close()

        self._delete_if_exists(final_path)
        self._fs.move(tmp_path, final_path)
        return row_count

    def write_manifest(self, snapshot_name: str, manifest: dict[str, Any]) -> None:
        path = self._backend.fs_path(SNAPSHOT_MANIFEST_FILES[snapshot_name])
        payload = {"manifest_version": MANIFEST_VERSION, **manifest}
        data = json.dumps(payload, indent=2, default=_json_default).encode("utf-8")
        with self._fs.open_output_stream(path) as sink:
            sink.write(data)

    def read_manifest(self, snapshot_name: str) -> dict[str, Any] | None:
        path = self._backend.fs_path(SNAPSHOT_MANIFEST_FILES[snapshot_name])
        try:
            with self._fs.open_input_stream(path) as src:
                raw = src.read()
        except (FileNotFoundError, OSError):
            return None
        return json.loads(raw)

    def _delete_if_exists(self, path: str) -> None:
        try:
            info = self._fs.get_file_info(path)
        except (FileNotFoundError, OSError):
            return
        if info.type == pa_fs.FileType.NotFound:
            return
        self._fs.delete_file(path)


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Not serializable: {type(value).__name__}")
