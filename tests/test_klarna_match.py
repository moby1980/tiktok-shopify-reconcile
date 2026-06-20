import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.klarna_match import (
    _suggest_shopify_orders,
    link_klarna_order_manual,
    resolve_shopify_order_ref,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestKlarnaSuggest(unittest.TestCase):
    def test_suggest_by_amount_and_date(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, total_sales,
                  payment_method, paid_at, imported_at
                ) VALUES (9001, '#2023', '#2023', 90.7, 'Klarna', '2025-03-19', 'now')
                """
            )
            conn.execute(
                """
                INSERT INTO klarna_settlements (
                  payment_reference, payout_date, total_settlement_amount,
                  source_file, row_hash, imported_at
                ) VALUES ('124858704', '2025-03-27', 85.82, 't.csv', 's1', 'now')
                """
            )
            sid = conn.execute("SELECT id FROM klarna_settlements").fetchone()[0]
            conn.execute(
                """
                INSERT INTO klarna_orders (
                  settlement_id, klarna_order_id, sale_amount, sale_date,
                  row_hash, imported_at
                ) VALUES (?, 'kid-1', 90.7, '2025-03-19', 'o1', 'now')
                """,
                (sid,),
            )
            conn.commit()
            n = _suggest_shopify_orders(conn)
            row = conn.execute(
                "SELECT shopify_candidate_id, shopify_match_status FROM klarna_orders"
            ).fetchone()
            conn.close()
            self.assertEqual(n, 1)
            self.assertEqual(row[0], 9001)
            self.assertEqual(row[1], "suggested")


    def test_manual_link_by_order_name(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, total_sales, imported_at
                ) VALUES (7001, 'VS-1004', 'VS-1004', 249.84, 'now')
                """
            )
            conn.execute(
                """
                INSERT INTO klarna_settlements (
                  payment_reference, payout_date, total_settlement_amount,
                  source_file, row_hash, imported_at
                ) VALUES ('122839482', '2025-02-13', 237.02, 't.csv', 's1', 'now')
                """
            )
            sid = conn.execute("SELECT id FROM klarna_settlements").fetchone()[0]
            conn.execute(
                """
                INSERT INTO klarna_orders (
                  settlement_id, klarna_order_id, sale_amount, sale_date,
                  row_hash, imported_at
                ) VALUES (?, 'kid-2', 249.84, '2025-01-30', 'o2', 'now')
                """,
                (sid,),
            )
            conn.commit()
            kid = conn.execute("SELECT id FROM klarna_orders").fetchone()[0]
            conn.close()
            c2 = sqlite3.connect(db)
            try:
                self.assertEqual(resolve_shopify_order_ref(c2, "VS-1004"), 7001)
            finally:
                c2.close()
            self.assertTrue(link_klarna_order_manual(db, kid, "VS-1004"))
            c3 = sqlite3.connect(db)
            try:
                row = c3.execute(
                    "SELECT shopify_order_id, shopify_match_status FROM klarna_orders"
                ).fetchone()
            finally:
                c3.close()
            self.assertEqual(row[0], 7001)
            self.assertEqual(row[1], "manual")


if __name__ == "__main__":
    unittest.main()
