"""Snapshot foundation for marketplace ↔ Omnitron comparison reports.

This subpackage is an optional feature and requires extra dependencies
(pyarrow, duckdb). Install with:

    pip install channel_app[snapshot]

Importing any module under ``channel_app.snapshots`` without the extras
installed raises an ImportError with the install hint.
"""
from __future__ import annotations

_MISSING = []
try:
    import pyarrow  # noqa: F401
except ImportError:
    _MISSING.append("pyarrow")
try:
    import duckdb  # noqa: F401
except ImportError:
    _MISSING.append("duckdb")

if _MISSING:
    raise ImportError(
        "channel_app.snapshots requires optional dependencies: "
        f"{', '.join(_MISSING)}. "
        "Install them with: pip install channel_app[snapshot]"
    )
