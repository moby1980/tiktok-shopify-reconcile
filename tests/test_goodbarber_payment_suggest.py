"""Suggerimenti reg PN GoodBarber su browse PayPal/banca."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import app


class TestGoodBarberPaymentSuggestBrowse(unittest.TestCase):
    def test_paypal_browse_shows_goodbarber_regiva_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                conn.execute(
                    """
                    INSERT INTO goodbarber_orders (
                      goodbarber_order_id, order_num, order_date, total_eur,
                      customer_first_name, customer_last_name, source_file,
                      imported_at, row_hash, regiva_number, regiva_year,
                      regiva_display, regiva_match_method
                    ) VALUES (
                      'gb-251', 251, '2025-10-06', 150.70,
                      'Giovanna', 'De pascalis', 'test.csv',
                      '2025-01-01T00:00:00Z', 'hash251', 337, 2025,
                      'P337', 'index_label'
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO paypal_transactions (
                      id, booking_date, value_date, description, credit,
                      paypal_transaction_id, row_hash, imported_at, is_payout_transfer
                    ) VALUES (
                      316, '2025-10-06', '2025-10-06', 'PayPal payment', 150.69,
                      'pp-316', 'hash-pp-316', '2025-01-01T00:00:00Z', 0
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/browse/paypal_transactions?page=1&page_size=50")
            self.assertEqual(resp.status_code, 200, resp.text[:800])
            self.assertIn("GoodBarber", resp.text)
            self.assertIn("GB #251", resp.text)
            self.assertIn('data-regiva-suggest="P337"', resp.text)

    def test_paypal_browse_shows_hint_without_regiva(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                conn.execute(
                    """
                    INSERT INTO goodbarber_orders (
                      goodbarber_order_id, order_num, order_date, total_eur,
                      source_file, imported_at, row_hash, regiva_match_method
                    ) VALUES (
                      'gb-268', 268, '2025-12-07', 131.70,
                      'test.csv', '2025-01-01T00:00:00Z', 'hash268', 'none'
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO paypal_transactions (
                      id, booking_date, value_date, description, credit,
                      paypal_transaction_id, row_hash, imported_at, is_payout_transfer
                    ) VALUES (
                      345, '2025-12-07', '2025-12-07', 'PayPal payment', 131.69,
                      'pp-345', 'hash-pp-345', '2025-01-01T00:00:00Z', 0
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/browse/paypal_transactions?page=1&page_size=50")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("GB #268", resp.text)
            self.assertNotIn("data-regiva-suggest=", resp.text)


if __name__ == "__main__":
    unittest.main()
