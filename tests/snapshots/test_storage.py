"""Round-trip and atomic swap tests for SnapshotStorage (local backend)."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from channel_app.snapshots import storage as storage_mod
from channel_app.snapshots.schemas import (
    MARKETPLACE_PRODUCTS_SCHEMA,
    SNAPSHOT_MANIFEST_FILES,
    SNAPSHOT_MARKETPLACE,
    SNAPSHOT_PARQUET_FILES,
)


def _sample_marketplace_batch() -> pa.RecordBatch:
    return pa.RecordBatch.from_pydict(
        {
            "sku": ["SKU-001", "SKU-002"],
            "price": [Decimal("99.90"), Decimal("49.50")],
            "stock": [10, 5],
            "approved": [True, False],
            "onsale": [True, True],
            "modified_date": [
                datetime(2026, 5, 11, 7, 0, tzinfo=timezone.utc),
                datetime(2026, 5, 11, 7, 0, tzinfo=timezone.utc),
            ],
        },
        schema=MARKETPLACE_PRODUCTS_SCHEMA,
    )


class SnapshotStorageLocalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(
            os.environ,
            {"USE_LOCAL_STORAGE": "true", "LOCAL_STORAGE_PATH": self._tmp.name},
        )
        self._env.start()
        self.addCleanup(self._env.stop)

        self.storage = storage_mod.SnapshotStorage(prefix="test-report")
        self.root = os.path.join(self._tmp.name, "test-report")

    def test_constructor_requires_prefix(self) -> None:
        with self.assertRaises(ValueError):
            storage_mod.SnapshotStorage(prefix="")

    def test_parquet_round_trip(self) -> None:
        batch = _sample_marketplace_batch()

        written = self.storage.write_parquet_stream(SNAPSHOT_MARKETPLACE, iter([batch]))
        self.assertEqual(written, 2)

        final_path = os.path.join(self.root, SNAPSHOT_PARQUET_FILES[SNAPSHOT_MARKETPLACE])
        self.assertTrue(os.path.exists(final_path))
        self.assertFalse(os.path.exists(final_path + ".tmp"))

        table = pq.read_table(final_path)
        self.assertEqual(table.num_rows, 2)
        self.assertEqual(table.schema, MARKETPLACE_PRODUCTS_SCHEMA)
        self.assertEqual(table.column("sku").to_pylist(), ["SKU-001", "SKU-002"])
        self.assertEqual(table.column("price").to_pylist(), [Decimal("99.90"), Decimal("49.50")])
        self.assertEqual(table.column("stock").to_pylist(), [10, 5])

    def test_parquet_overwrite_replaces_existing(self) -> None:
        self.storage.write_parquet_stream(
            SNAPSHOT_MARKETPLACE, iter([_sample_marketplace_batch()])
        )
        second = pa.RecordBatch.from_pydict(
            {
                "sku": ["SKU-999"],
                "price": [Decimal("1.00")],
                "stock": [0],
                "approved": [True],
                "onsale": [False],
                "modified_date": [datetime(2026, 5, 11, 8, 0, tzinfo=timezone.utc)],
            },
            schema=MARKETPLACE_PRODUCTS_SCHEMA,
        )

        written = self.storage.write_parquet_stream(SNAPSHOT_MARKETPLACE, iter([second]))
        self.assertEqual(written, 1)

        final_path = os.path.join(self.root, SNAPSHOT_PARQUET_FILES[SNAPSHOT_MARKETPLACE])
        table = pq.read_table(final_path)
        self.assertEqual(table.num_rows, 1)
        self.assertEqual(table.column("sku").to_pylist(), ["SKU-999"])

    def test_parquet_failure_leaves_no_final(self) -> None:
        def exploding_iter():
            raise RuntimeError("boom")
            yield  # pragma: no cover

        with self.assertRaises(RuntimeError):
            self.storage.write_parquet_stream(SNAPSHOT_MARKETPLACE, exploding_iter())

        final_path = os.path.join(self.root, SNAPSHOT_PARQUET_FILES[SNAPSHOT_MARKETPLACE])
        self.assertFalse(os.path.exists(final_path), "final file must not be created")

    def test_manifest_round_trip(self) -> None:
        manifest = {
            "last_run_at": datetime(2026, 5, 11, 7, 0, tzinfo=timezone.utc),
            "row_count": 2,
            "status": "success",
            "duration_sec": 1.23,
        }

        self.storage.write_manifest(SNAPSHOT_MARKETPLACE, manifest)

        path = os.path.join(self.root, SNAPSHOT_MANIFEST_FILES[SNAPSHOT_MARKETPLACE])
        self.assertTrue(os.path.exists(path))

        read_back = self.storage.read_manifest(SNAPSHOT_MARKETPLACE)
        self.assertIsNotNone(read_back)
        self.assertEqual(read_back["manifest_version"], "1.0")
        self.assertEqual(read_back["row_count"], 2)
        self.assertEqual(read_back["status"], "success")
        self.assertEqual(read_back["last_run_at"], "2026-05-11T07:00:00+00:00")

    def test_read_manifest_returns_none_when_missing(self) -> None:
        self.assertIsNone(self.storage.read_manifest(SNAPSHOT_MARKETPLACE))

    def test_uri_for_parquet_is_local_path(self) -> None:
        expected = os.path.abspath(
            os.path.join(
                self._tmp.name, "test-report", SNAPSHOT_PARQUET_FILES[SNAPSHOT_MARKETPLACE]
            )
        )
        self.assertEqual(self.storage.uri_for_parquet(SNAPSHOT_MARKETPLACE), expected)


if __name__ == "__main__":
    unittest.main()
