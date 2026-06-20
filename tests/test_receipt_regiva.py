import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_regiva import (
    build_regiva_rank_map,
    list_orders_ranked_for_year,
    regiva_number_for_order,
)
from tiktok_shopify_reconcile.receipts import (
    create_receipt_for_shopify_order,
    generate_missing_receipts_for_year,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestReceiptRegiva(unittest.TestCase):
    def _seed_orders(self, conn: sqlite3.Connection) -> None:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        orders = [
            (1001, "#1001", "2025-03-15", "Cliente A", 50.0),
            (1002, "#1002", "2025-01-10", "Cliente B", 30.0),
            (1003, "#1003", "2025-01-05", "Cliente C", 20.0),
        ]
        for oid, name, dt, cust, tot in orders:
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date,
                  customer_name, total_sales, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, '2025-01-01T00:00:00Z')
                """,
                (oid, name, name, dt, cust, tot),
            )
        conn.commit()

    def test_rank_by_order_date(self):
        conn = sqlite3.connect(":memory:")
        self._seed_orders(conn)
        ranked = list_orders_ranked_for_year(conn, 2025)
        self.assertEqual([o for o, _, _ in ranked], [1003, 1002, 1001])
        rank = build_regiva_rank_map(conn, 2025)
        self.assertEqual(rank[1003], 1)
        self.assertEqual(rank[1002], 2)
        self.assertEqual(rank[1001], 3)
        self.assertEqual(regiva_number_for_order(conn, 1001, 2025), 3)

    def _workdir(self) -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        return tmp / "test.db", tmp / "data"

    def test_create_receipt_uses_date_rank(self):
        db, data = self._workdir()
        with sqlite3.connect(db) as conn:
            self._seed_orders(conn)

        res = create_receipt_for_shopify_order(
            db_path=db,
            shopify_order_id=1001,
            data_dir=data,
        )
        self.assertEqual(res.regiva_number, 3)
        self.assertTrue(res.pdf_path.name.startswith("REGIVA-3-"))

        res2 = create_receipt_for_shopify_order(
            db_path=db,
            shopify_order_id=1003,
            data_dir=data,
        )
        self.assertEqual(res2.regiva_number, 1)

    def test_generate_missing_chronological(self):
        db, data = self._workdir()
        with sqlite3.connect(db) as conn:
            self._seed_orders(conn)

        ok, err = generate_missing_receipts_for_year(
            db_path=db,
            year=2025,
            data_dir=data,
        )
        self.assertEqual(err, [])
        self.assertEqual(len(ok), 3)
        numbers = sorted(r.regiva_number for r in ok)
        self.assertEqual(numbers, [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
