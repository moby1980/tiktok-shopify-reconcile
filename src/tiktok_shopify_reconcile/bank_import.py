from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.bank_sella import BankMovement, parse_sella_statement_pdf
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


def _row_hash(m: BankMovement) -> str:
    payload = {
        "booking_date": m.booking_date,
        "value_date": m.value_date,
        "description": m.description,
        "debit": m.debit,
        "credit": m.credit,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class BankImportResult:
    inserted: int
    skipped: int
    movements_seen: int


def import_bank_pdf(
    *,
    pdf_path: Path,
    db_path: Path,
    statement_period: str | None = None,
) -> BankImportResult:
    """statement_period es. 2025-04 (opzionale; default dal nome file o 'unknown')."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    movements = parse_sella_statement_pdf(pdf_path)
    period = statement_period
    if not period:
        stem = pdf_path.stem
        period = stem[:7] if len(stem) >= 7 else "unknown"

    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        imported_at = datetime.now(timezone.utc).isoformat()
        src = str(pdf_path.resolve())
        existing = {
            r[0]
            for r in conn.execute("SELECT row_hash FROM bank_transactions").fetchall()
        }
        ins, skip = 0, 0
        for m in movements:
            rh = _row_hash(m)
            if rh in existing:
                skip += 1
                continue
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, statement_period, booking_date, value_date,
                  description, debit, credit, source_pdf, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rh,
                    period,
                    m.booking_date,
                    m.value_date,
                    m.description,
                    m.debit,
                    m.credit,
                    src,
                    imported_at,
                ),
            )
            existing.add(rh)
            ins += 1
        curv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if curv.fetchone():
            rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()
    return BankImportResult(inserted=ins, skipped=skip, movements_seen=len(movements))
