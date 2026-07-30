#!/usr/bin/env python3
"""Export registro corrispettivi 2026 (monthly sheets) from reconcile.db."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tiktok_shopify_reconcile.registro_corrispettivi import (  # noqa: E402
    export_registro_corrispettivi_to_path,
    registro_corrispettivi_filename,
)

DB_PATH = ROOT / "data" / "reconcile.db"
OUT_PATH = ROOT / "data" / registro_corrispettivi_filename(2026)
YEAR = 2026


def main() -> None:
    summary = export_registro_corrispettivi_to_path(DB_PATH, YEAR, OUT_PATH)
    stats = summary["stats"]
    print(f"Wrote {OUT_PATH}")
    print("STATS:", stats)
    print(f"Included rows: {summary['count']}")
    print(f"Invoices: {summary['invoices_count']}")


if __name__ == "__main__":
    main()
