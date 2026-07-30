"""Smoke test: Shopify orders browse hides Reg IVA, keeps Reg PN."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import app


class TestShopifyOrdersBrowseRegPn(unittest.TestCase):
    def test_shopify_orders_browse_hides_reg_iva_keeps_reg_pn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, imported_at
                    ) VALUES (7798746939728, '#2272', '#2272', '2026-06-01', 10.0, 'x')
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
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                        row_hash, booking_date, reg_iva, reconcile_ref,
                        shopify_order_labels, imported_at
                    ) VALUES ('h1', '2026-06-01', '328', 'SH:7798746939728', '#2272', 'x')
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/browse/shopify_orders?page=1&page_size=50")
            self.assertEqual(resp.status_code, 200, resp.text[:500])
            self.assertNotIn("Reg IVA", resp.text)
            self.assertIn("Reg PN", resp.text)
            self.assertIn("Associato", resp.text)
            self.assertNotIn(">P7<", resp.text)
            self.assertIn(">328<", resp.text)
            self.assertIn(">Sì<", resp.text)


if __name__ == "__main__":
    unittest.main()
