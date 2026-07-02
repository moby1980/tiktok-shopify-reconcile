"""Smoke test: PayPal browse renders reg IVA suggestions."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import app


class TestPayPalRegivaSuggestBrowse(unittest.TestCase):
    def test_paypal_browse_shows_regiva_hint_when_matched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shopify_orders (
                        shopify_order_id INTEGER PRIMARY KEY,
                        order_label TEXT,
                        order_name TEXT
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO shopify_orders VALUES (7798746939728, '#2272', '#2272')"
                )
                conn.execute(
                    """
                    INSERT INTO paypal_transactions (
                        id, booking_date, value_date, description, credit,
                        paypal_transaction_id, row_hash, reconcile_ref,
                        shopify_order_labels, reg_iva, imported_at
                    ) VALUES (
                        1, '2026-06-01', '2026-06-01', 'PayPal', 10.0,
                        'tx-test-1', 'hash-test-1', 'SH:7798746939728', '#2272', NULL, 'x'
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO receipt_regiva_index (
                        regiva_year, regiva_number, order_label, shopify_order_id,
                        payment_prefix, imported_at
                    ) VALUES (2026, 7, '#2272', 7798746939728, 'P', datetime('now'))
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/browse/paypal_transactions?page=1&page_size=50")
            self.assertEqual(resp.status_code, 200, resp.text[:500])
            self.assertIn('data-regiva-suggest="P7"', resp.text)
            self.assertIn("js-regiva-suggest-part", resp.text)


if __name__ == "__main__":
    unittest.main()
