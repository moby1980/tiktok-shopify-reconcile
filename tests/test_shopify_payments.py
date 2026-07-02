from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.bank_match import run_bank_payment_match
from tiktok_shopify_reconcile.database import (
    ensure_tiktok_stub_tables,
    import_shopify_payments_upsert,
    import_shopify_payout_transactions_upsert,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shopify_payments import balance_node_to_row, payout_node_to_row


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


def test_import_balance_transaction_with_source_order_tx_id(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    conn = sqlite3.connect(db)
    imported_at = datetime.now(timezone.utc).isoformat()
    row = balance_node_to_row(
        {
            "id": "gid://shopify/ShopifyPaymentsBalanceTransaction/555001",
            "type": "CHARGE",
            "transactionDate": "2026-05-20T10:00:00Z",
            "sourceType": "charge",
            "sourceId": "999",
            "sourceOrderTransactionId": "777888999",
            "associatedOrder": {
                "id": "gid://shopify/Order/8312692834640",
                "name": "#2490",
            },
            "associatedPayout": {"id": "gid://shopify/ShopifyPaymentsPayout/140742984016"},
            "amount": {"amount": "59.28", "currencyCode": "EUR"},
            "fee": {"amount": "1.72", "currencyCode": "EUR"},
            "net": {"amount": "57.56", "currencyCode": "EUR"},
        },
        export_source=None,
    )
    s1 = import_shopify_payout_transactions_upsert(conn, [row], imported_at)
    assert s1.inserted == 1

    s2 = import_shopify_payout_transactions_upsert(conn, [row], imported_at)
    assert s2.skipped == 1

    rec = conn.execute(
        """
        SELECT source_order_transaction_id, order_name, shopify_payout_id, shopify_order_id
        FROM shopify_payout_transactions WHERE balance_transaction_id = '555001'
        """
    ).fetchone()
    assert rec[0] == "777888999"
    assert rec[1] == "#2490"
    assert rec[2] == "140742984016"
    assert rec[3] == "8312692834640"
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
    import_shopify_payout_transactions_upsert(
        conn,
        [
            balance_node_to_row(
                {
                    "id": "gid://shopify/ShopifyPaymentsBalanceTransaction/555001",
                    "type": "CHARGE",
                    "transactionDate": "2026-05-20T10:00:00Z",
                    "sourceOrderTransactionId": "777888999",
                    "associatedOrder": {
                        "id": "gid://shopify/Order/8312692834640",
                        "name": "#2490",
                    },
                    "associatedPayout": {"id": "gid://shopify/ShopifyPaymentsPayout/999"},
                    "amount": {"amount": "59.28", "currencyCode": "EUR"},
                    "fee": {"amount": "1.72", "currencyCode": "EUR"},
                    "net": {"amount": "57.56", "currencyCode": "EUR"},
                },
                export_source=None,
                payout_id="999",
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


def test_bank_match_dedupes_payout_on_two_stripe_credits(tmp_path: Path) -> None:
    """Stesso payout non deve comparire su due righe banca (55,13 esatto vs 54,36 vicino)."""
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
                    "legacyResourceId": "127731663184",
                    "issuedAt": "2025-05-29T00:00:00Z",
                    "status": "PAID",
                    "transactionType": "DEPOSIT",
                    "net": {"amount": "55.13", "currencyCode": "EUR"},
                    "gross": {"amount": "55.13", "currencyCode": "EUR"},
                },
                export_source=None,
            )
        ],
        imported_at,
    )
    import_shopify_payout_transactions_upsert(
        conn,
        [
            balance_node_to_row(
                {
                    "id": "gid://shopify/ShopifyPaymentsBalanceTransaction/1",
                    "type": "CHARGE",
                    "transactionDate": "2025-05-26T11:59:09Z",
                    "sourceOrderTransactionId": "8505904005456",
                    "associatedOrder": {
                        "id": "gid://shopify/Order/7062486843728",
                        "name": "#2107",
                    },
                    "associatedPayout": {
                        "id": "gid://shopify/ShopifyPaymentsPayout/127731663184"
                    },
                    "amount": {"amount": "24.9", "currencyCode": "EUR"},
                    "fee": {"amount": "0.72", "currencyCode": "EUR"},
                    "net": {"amount": "24.18", "currencyCode": "EUR"},
                },
                export_source=None,
                payout_id="127731663184",
            ),
            balance_node_to_row(
                {
                    "id": "gid://shopify/ShopifyPaymentsBalanceTransaction/2",
                    "type": "CHARGE",
                    "transactionDate": "2025-05-26T14:11:47Z",
                    "sourceOrderTransactionId": "8506908901712",
                    "associatedOrder": {
                        "id": "gid://shopify/Order/7063373775184",
                        "name": "#2108",
                    },
                    "associatedPayout": {
                        "id": "gid://shopify/ShopifyPaymentsPayout/127731663184"
                    },
                    "amount": {"amount": "31.8", "currencyCode": "EUR"},
                    "fee": {"amount": "0.85", "currencyCode": "EUR"},
                    "net": {"amount": "30.95", "currencyCode": "EUR"},
                },
                export_source=None,
                payout_id="127731663184",
            ),
        ],
        imported_at,
    )
    conn.execute(
        """
        INSERT INTO tiktok_payments (
          row_hash, imported_at, tiktok_payment_id, recon_payment_date, recon_payment_amount
        ) VALUES ('tt1', ?, '3460129552110688782', '2025-05-29', 54.36)
        """,
        (imported_at,),
    )
    conn.execute(
        """
        INSERT INTO tiktok_order_details (
          row_hash, imported_at, tiktok_order_id, payment_id, fees
        ) VALUES ('d1', ?, '576746219383068987', '3460129552110688782', -1.0)
        """,
        (imported_at,),
    )
    conn.execute(
        """
        INSERT INTO tiktok_order_details (
          row_hash, imported_at, tiktok_order_id, payment_id, fees
        ) VALUES ('d2', ?, '576746832430340514', '3460129552110688782', -1.34)
        """,
        (imported_at,),
    )
    conn.execute(
        """
        INSERT INTO shopify_orders (
          shopify_order_id, order_name, order_label, tiktok_order_id, imported_at
        ) VALUES
          (6666049913173, 'VS-1019', 'VS-1019', '576746219383068987', ?),
          (6671469347157, 'VS-1022', 'VS-1022', '576746832430340514', ?)
        """,
        (imported_at,),
    )
    conn.executemany(
        """
        INSERT INTO bank_transactions (row_hash, booking_date, credit, imported_at)
        VALUES (?, '2025-05-29', ?, ?)
        """,
        [("b316", 55.13, imported_at), ("b318", 54.36, imported_at)],
    )
    conn.commit()
    conn.close()

    run_bank_payment_match(db)

    conn = sqlite3.connect(db)
    rows = {
        r[0]: r[1:]
        for r in conn.execute(
            """
            SELECT row_hash, reconcile_ref, shopify_payout_ids, shopify_order_labels
            FROM bank_transactions ORDER BY credit DESC
            """
        ).fetchall()
    }
    conn.close()
    assert rows["b316"][0] == "SP:127731663184"
    assert rows["b316"][1] == "127731663184"
    assert "#2107" in (rows["b316"][2] or "")
    assert rows["b318"][0].startswith("SH:")
    assert rows["b318"][1] in (None, "")
    assert "VS-1019" in (rows["b318"][2] or "")
    assert "#2107" not in (rows["b318"][2] or "")
