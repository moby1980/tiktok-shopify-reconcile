import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.paypal_match import (
    _order_refs_from_paypal_row,
    run_paypal_order_match,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestPayPalOrderRefs(unittest.TestCase):
    def test_extracts_hash_from_t0011_description(self):
        refs = _order_refs_from_paypal_row(
            None,
            None,
            "T0011 · saldo ordine modifica #2069",
        )
        self.assertEqual(refs, ["#2069"])


class TestPayPalMatchManualOrder(unittest.TestCase):
    def test_matches_t0011_balance_for_manual_shopify_order(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, total_sales,
                  payment_method, order_date, paid_at, imported_at
                ) VALUES (6947092726096, '#2069', '#2069', 100.0,
                  'manual', '2025-04-16', '2025-04-16T11:30:52Z',
                  '2026-01-01T00:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  paypal_transaction_id, row_hash, booking_date, description,
                  credit, fee_amount, transaction_event_code, is_payout_transfer,
                  imported_at
                ) VALUES (
                  'TX2069', 'hash2069', '2025-04-16',
                  'T0011 · saldo ordine modifica #2069',
                  100.0, -3.75, 'T0011', 0, '2026-01-01T00:00:00Z'
                )
                """
            )
            conn.commit()
            conn.close()

            summary = run_paypal_order_match(db)
            self.assertEqual(summary.matched, 1)

            conn = sqlite3.connect(db)
            row = conn.execute(
                "SELECT reconcile_ref, shopify_order_labels FROM paypal_transactions"
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], "SH:6947092726096")
            self.assertEqual(row[1], "#2069")


if __name__ == "__main__":
    unittest.main()
