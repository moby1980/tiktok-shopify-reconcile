import sqlite3
import unittest

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_build import (
    RECEIPT_FORMAT_FROM_YEAR,
    build_receipt_lines,
    gross_to_net_and_vat,
    load_receipt_document,
    summarize_lines,
    uses_detailed_receipt_format,
)


class TestReceiptBuild(unittest.TestCase):
    def test_gross_to_net_22(self):
        net, vat = gross_to_net_and_vat(70.47)
        self.assertEqual(net, 57.76)
        self.assertEqual(vat, 12.71)

    def test_build_lines_with_discount(self):
        lines = build_receipt_lines(
            line_items=[
                ("1", "Prodotto A", "30.38"),
                ("1", "Prodotto B", "32.82"),
            ],
            discount_amount=7.60,
            discount_code="PROMO",
            shipping_amount=0.0,
            shipping_method=None,
        )
        self.assertEqual(len(lines), 3)
        self.assertTrue(any(ln.description.startswith("sconto") for ln in lines))
        self.assertTrue(any(ln.line_net < 0 for ln in lines))

    def test_summarize_lines(self):
        lines = build_receipt_lines(
            line_items=[("1", "X", "12.20")],
            discount_amount=None,
            discount_code=None,
            shipping_amount=None,
            shipping_method=None,
        )
        net, vat, gross = summarize_lines(lines)
        self.assertEqual(gross, 12.20)

    def test_uses_detailed_from_2026(self):
        self.assertFalse(uses_detailed_receipt_format(2025))
        self.assertTrue(uses_detailed_receipt_format(RECEIPT_FORMAT_FROM_YEAR))

    def test_load_from_sqlite(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date,
              discount_amount, shipping_amount, shipping_method
            ) VALUES (1, '#1001', 'Mario Rossi', 24.40, '2026-01-01T00:00:00+00:00',
              '2026-01-15', 0, 5.00, 'Corriere')
            """
        )
        conn.execute(
            """
            CREATE TABLE shopify_order_line_items (
              shopify_order_id INTEGER,
              line_index INTEGER,
              lineitem_quantity TEXT,
              lineitem_name TEXT,
              lineitem_price TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO shopify_order_line_items VALUES (1, 0, '1', 'Maschera', '19.40')"
        )
        doc = load_receipt_document(conn, 1, regiva_number=1, regiva_year=2026)
        self.assertEqual(doc.regiva_year, 2026)
        self.assertEqual(doc.order_date_display, "15/01/2026")
        self.assertGreaterEqual(len(doc.lines), 2)
        conn.close()


if __name__ == "__main__":
    unittest.main()
