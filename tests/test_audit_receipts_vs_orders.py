import sqlite3
import unittest

from tiktok_shopify_reconcile.audit_receipts_vs_orders import run_receipt_audit
from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestAuditReceiptsVsOrders(unittest.TestCase):
    def _seed(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, total_sales,
              order_date, payment_method, imported_at
            ) VALUES
              (1, 'VS-1027', 'VS-1027', 20.80, '2025-03-01', 'shopify_payments', 'x'),
              (2, '#2205', '#2205', 50.00, '2025-06-01', 'paypal', 'x'),
              (3, 'VS-2000', 'VS-2000', 30.00, '2025-07-01', 'shopify_payments', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO receipts (
              shopify_order_id, order_name, regiva_year, regiva_number,
              total_gross, created_at
            ) VALUES
              (1, 'VS-1027', 2025, 1, 20.80, 'x'),
              (2, '#2205', 2025, 2, 50.00, 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              receipt_date, payment_channel, imported_at
            ) VALUES
              (2025, 1, 'VS-1027', 1, '2025-03-01', 'Shopify Payments', 'x'),
              (2025, 2, '#2205', 2, '2025-06-01', 'PayPal', 'x'),
              (2025, 329, '#2205', 2, '2025-06-01', 'PayPal', 'x'),
              (2025, 398, '#2205', 2, '2025-06-01', 'PayPal', 'x')
            """
        )
        conn.commit()
        return conn

    def test_ok_and_dual_regiva(self) -> None:
        conn = self._seed()
        report = run_receipt_audit(conn, year=2025, max_regiva=398)
        conn.close()
        self.assertEqual(report.ok_count, 2)
        self.assertEqual(len(report.dual_regiva), 1)
        self.assertEqual(report.dual_regiva[0].order_label, "#2205")
        self.assertIn("329", report.dual_regiva[0].detail)
        self.assertEqual(len(report.missing_receipt), 1)
        self.assertEqual(report.missing_receipt[0].order_label, "VS-2000")

    def test_amount_mismatch(self) -> None:
        conn = self._seed()
        conn.execute(
            "UPDATE receipts SET total_gross = 99.00 WHERE regiva_number = 1"
        )
        conn.commit()
        report = run_receipt_audit(conn, year=2025, max_regiva=398)
        conn.close()
        self.assertEqual(len(report.amount_mismatch), 1)
        self.assertEqual(report.ok_count, 1)


if __name__ == "__main__":
    unittest.main()
