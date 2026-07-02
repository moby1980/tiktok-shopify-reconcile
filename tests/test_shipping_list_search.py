import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shipping import save_shipping
from tiktok_shopify_reconcile.web.app import app


class TestShippingListSearch(unittest.TestCase):
    def test_shipping_search_finds_in_corso_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                conn.execute(
                    """
                    CREATE TABLE shopify_orders (
                      shopify_order_id INTEGER PRIMARY KEY,
                      order_name TEXT,
                      order_label TEXT,
                      order_date TEXT,
                      shipping_name TEXT,
                      shipping_address1 TEXT,
                      shipping_city TEXT,
                      shipping_province TEXT,
                      shipping_country TEXT,
                      fulfillment_status TEXT,
                      total_sales REAL,
                      customer_name TEXT,
                      customer_email TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO shopify_orders VALUES
                    (8437029929296, '#2741', '#2741', '2026-06-27', 'Cindy', 'Str 1',
                     'pfungstadt', NULL, 'DE', NULL, 50.0, 'Cindy', 'c@test.de')
                    """
                )
                conn.commit()
                save_shipping(
                    conn,
                    8437029929296,
                    {
                        "recipient_name": "Cindy",
                        "address": "Str 1",
                        "city": "pfungstadt",
                        "country": "DE",
                        "colli": 1,
                        "peso_reale_kg": 1,
                        "peso_volume": 1,
                    },
                    order_name="#2741",
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/shipping?q=2741")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("#2741", resp.text)
            self.assertIn("In corso", resp.text)


if __name__ == "__main__":
    unittest.main()
