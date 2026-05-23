from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.bank_match import run_bank_payment_match
from tiktok_shopify_reconcile.database import ensure_tiktok_stub_tables, import_shopify_payments_upsert
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shopify_payments import payout_node_to_row


def test_import_shopify_payments_dedupe_and_update(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    conn = sqlite3.connect(db)
    imported_at = datetime.now(timezone.utc).isoformat()
    row = payout_node_to_row(
        {
            "legacyResourceId": "123",
            "issuedAt": "2026-05-22T00:00:00Z",
            "status": "SCHEDULED",
            "transactionType": "DEPOSIT",
            "net": {"amount": "100.00", "currencyCode": "EUR"},
            "gross": {"amount": "100.00", "currencyCode": "EUR"},
        },
        export_source="VC",
    )
    s1 = import_shopify_payments_upsert(conn, [row], imported_at)
    assert s1.inserted == 1
    assert s1.skipped == 0
    assert s1.updated == 0

    s2 = import_shopify_payments_upsert(conn, [row], imported_at)
    assert s2.inserted == 0
    assert s2.skipped == 1
    assert s2.updated == 0

    row_paid = payout_node_to_row(
        {
            "legacyResourceId": "123",
            "issuedAt": "2026-05-22T00:00:00Z",
            "status": "PAID",
            "transactionType": "DEPOSIT",
            "net": {"amount": "100.00", "currencyCode": "EUR"},
            "gross": {"amount": "100.00", "currencyCode": "EUR"},
        },
        export_source="VC",
    )
    s3 = import_shopify_payments_upsert(conn, [row_paid], imported_at)
    assert s3.inserted == 0
    assert s3.skipped == 0
    assert s3.updated == 1

    status = conn.execute(
        "SELECT status FROM shopify_payments WHERE shopify_payout_id = ?",
        ("123",),
    ).fetchone()[0]
    assert status == "PAID"
    conn.close()


def test_bank_match_shopify_payout(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    conn = sqlite3.connect(db)
    ensure_extended_schema(conn)
    ensure_tiktok_stub_tables(conn)
    imported_at = datetime.now(timezone.utc).isoformat()
    import_shopify_payments_upsert(
        conn,
        [
            payout_node_to_row(
                {
                    "legacyResourceId": "999",
                    "issuedAt": "2026-05-22T00:00:00Z",
                    "status": "PAID",
                    "transactionType": "DEPOSIT",
                    "net": {"amount": "729.25", "currencyCode": "EUR"},
                    "gross": {"amount": "729.25", "currencyCode": "EUR"},
                },
                export_source=None,
            )
        ],
        imported_at,
    )
    conn.execute(
        """
        INSERT INTO bank_transactions (
          row_hash, booking_date, credit, imported_at
        ) VALUES ('bank1', '2026-05-22', 729.25, ?)
        """,
        (imported_at,),
    )
    conn.commit()
    conn.close()

    summary = run_bank_payment_match(db)
    assert summary.matched_shopify_payout == 1

    conn = sqlite3.connect(db)
    ref, payout_ids = conn.execute(
        "SELECT reconcile_ref, shopify_payout_ids FROM bank_transactions WHERE row_hash = 'bank1'"
    ).fetchone()
    conn.close()
    assert ref == "SP:999"
    assert payout_ids == "999"
