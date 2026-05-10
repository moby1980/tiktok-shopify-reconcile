from __future__ import annotations

import hashlib
import json
from typing import Any

import pandas as pd


def stable_row_hash(row: pd.Series, *, exclude: frozenset[str] | None = None) -> str:
    """Deterministic hash of row values for deduplication (cross-run stable if data equal)."""
    exclude = exclude or frozenset()
    d: dict[str, Any] = {}
    for k in sorted(row.index):
        if k in exclude:
            continue
        v = row[k]
        if pd.isna(v):
            d[k] = None
        elif hasattr(v, "item"):
            try:
                d[k] = v.item()
            except (ValueError, AttributeError):
                d[k] = str(v)
        else:
            d[k] = v
    blob = json.dumps(d, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
