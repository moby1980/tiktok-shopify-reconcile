import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.database import (
    ensure_shopify_line_items_table,
    ensure_shopify_table,
    replace_shopify_order_line_items,
    update_shopify_orders_from_api,
)
from tiktok_shopify_reconcile.receipts import shopify_order_ids_with_stale_receipts
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shopify_bonifica import (
    _order_total_sales,
    _refunded_quantities_by_line_id,
    api_order_line_rows,
    api_order_to_db_patch,
)


class TestShopifyBonificaRefundSync(unittest.TestCase):
    def test_total_sales_uses_current_after_refund(self):
        order = {
            "legacyResourceId": "100",
            "name": "#1001",
            "createdAt": "2026-01-15T10:00:00Z",
            "processedAt": "2026-01-15T10:00:00Z",
            "displayFinancialStatus": "PARTIALLY_REFUNDED",
            "totalPriceSet": {"shopMoney": {"amount": "100.00"}},
            "currentTotalPriceSet": {"shopMoney": {"amount": "70.00"}},
            "billingAddress": {"name": "Mario Rossi"},
            "shippingAddress": {},
            "customer": {},
            "tags": [],
            "paymentGatewayNames": ["shopify_payments"],
            "discountCodes": [],
            "shippingLines": {"nodes": []},
            "lineItems": {"nodes": []},
            "refunds": {"nodes": []},
        }
        patch = api_order_to_db_patch(order)
        self.assertEqual(patch["total_sales"], 70.0)
        self.assertEqual(patch["financial_status"], "partially_refunded")
        self.assertEqual(_order_total_sales(order), 70.0)

    def test_customer_note_from_api(self):
        order = {
            "legacyResourceId": "101",
            "name": "#1002",
            "createdAt": "2026-01-15T10:00:00Z",
            "processedAt": "2026-01-15T10:00:00Z",
            "note": "Citofono rotto, chiamare al cellulare",
            "billingAddress": {"name": "Mario Rossi"},
            "shippingAddress": {"phone": "3331234567"},
            "customer": {},
            "tags": [],
            "paymentGatewayNames": [],
            "discountCodes": [],
            "shippingLines": {"nodes": []},
            "lineItems": {"nodes": []},
            "refunds": {"nodes": []},
        }
        patch = api_order_to_db_patch(order)
        self.assertEqual(patch["customer_note"], "Citofono rotto, chiamare al cellulare")
        self.assertEqual(patch["shipping_phone"], "3331234567")

    def test_line_rows_subtract_refunded_quantity(self):
        order = {
            "legacyResourceId": "200",
            "lineItems": {
                "nodes": [
                    {
                        "id": "gid://shopify/LineItem/1",
                        "name": "Maschera",
                        "quantity": 2,
                        "sku": "MSK",
                        "originalUnitPriceSet": {"shopMoney": {"amount": "25.00"}},
                    },
                    {
                        "id": "gid://shopify/LineItem/2",
                        "name": "Crema",
                        "quantity": 1,
                        "sku": "CRM",
                        "originalUnitPriceSet": {"shopMoney": {"amount": "30.00"}},
                    },
                ]
            },
            "refunds": [
                {
                    "refundLineItems": {
                        "nodes": [
                            {
                                "quantity": 1,
                                "lineItem": {"id": "gid://shopify/LineItem/1"},
                            },
                            {
                                "quantity": 1,
                                "lineItem": {"id": "gid://shopify/LineItem/2"},
                            },
                        ]
                    }
                }
            ],
        }
        refunded = _refunded_quantities_by_line_id(order)
        self.assertEqual(refunded["gid://shopify/LineItem/1"], 1)
        self.assertEqual(refunded["gid://shopify/LineItem/2"], 1)

        rows = api_order_line_rows(order)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lineitem_name"], "Maschera")
        self.assertEqual(rows[0]["lineitem_quantity"], "1")

    def test_replace_line_items_and_update_order(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "t.db")
            ensure_shopify_table(conn)
            ensure_shopify_line_items_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, total_sales, financial_status, imported_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (999, "#999", 100.0, "paid", "2026-01-01T00:00:00+00:00"),
            )
            replace_shopify_order_line_items(
                conn,
                999,
                [
                    {
                        "shopify_order_id": 999,
                        "line_index": 0,
                        "lineitem_quantity": "2",
                        "lineitem_name": "Old",
                        "lineitem_price": "50.00",
                    }
                ],
                "2026-01-01T00:00:00+00:00",
            )
            conn.commit()

            n = update_shopify_orders_from_api(
                conn,
                [
                    {
                        "shopify_order_id": 999,
                        "total_sales": 50.0,
                        "financial_status": "partially_refunded",
                        "order_name": "#999",
                    }
                ],
            )
            replace_shopify_order_line_items(
                conn,
                999,
                [
                    {
                        "shopify_order_id": 999,
                        "line_index": 0,
                        "lineitem_quantity": "1",
                        "lineitem_name": "New",
                        "lineitem_price": "50.00",
                    }
                ],
                "2026-02-01T00:00:00+00:00",
            )
            conn.commit()

            self.assertEqual(n, 1)
            row = conn.execute(
                "SELECT total_sales, financial_status FROM shopify_orders WHERE shopify_order_id=999"
            ).fetchone()
            self.assertEqual(row, (50.0, "partially_refunded"))
            lines = conn.execute(
                "SELECT lineitem_name, lineitem_quantity FROM shopify_order_line_items "
                "WHERE shopify_order_id=999"
            ).fetchall()
            self.assertEqual(lines, [("New", "1")])
            conn.close()


class TestStaleReceiptDetection(unittest.TestCase):
    def test_detects_total_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "t.db")
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, total_sales, imported_at
                ) VALUES (1, '#1', 70.0, '2026-01-01T00:00:00+00:00')
                """
            )
            conn.execute(
                """
                INSERT INTO receipts (
                  shopify_order_id, order_name, regiva_year, regiva_number,
                  total_gross, created_at
                ) VALUES (1, '#1', 2026, 1, 100.0, '2026-01-01T00:00:00+00:00')
                """
            )
            conn.commit()
            stale = shopify_order_ids_with_stale_receipts(conn, {1})
            self.assertEqual(stale, [1])
            conn.execute("UPDATE shopify_orders SET total_sales = 100.0 WHERE shopify_order_id = 1")
            conn.commit()
            self.assertEqual(shopify_order_ids_with_stale_receipts(conn, {1}), [])
            conn.close()


if __name__ == "__main__":
    unittest.main()
