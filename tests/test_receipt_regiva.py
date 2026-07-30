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

    def test_create_receipt_uses_sequence(self):
        db, data = self._workdir()
        with sqlite3.connect(db) as conn:
            self._seed_orders(conn)

        res = create_receipt_for_shopify_order(
            db_path=db,
            shopify_order_id=1001,
            data_dir=data,
        )
        self.assertEqual(res.regiva_number, 1)
        self.assertTrue(res.pdf_path.name.startswith("REGIVA-1-"))

        res2 = create_receipt_for_shopify_order(
            db_path=db,
            shopify_order_id=1003,
            data_dir=data,
        )
        self.assertEqual(res2.regiva_number, 2)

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

    def test_create_receipt_syncs_regiva_index(self):
        from tiktok_shopify_reconcile.receipt_archive_import import (
            backfill_regiva_index_from_receipts,
        )

        db, data = self._workdir()
        with sqlite3.connect(db) as conn:
            self._seed_orders(conn)

        create_receipt_for_shopify_order(
            db_path=db,
            shopify_order_id=1001,
            data_dir=data,
        )
        with sqlite3.connect(db) as conn:
            ensure_extended_schema(conn)
            row = conn.execute(
                """
                SELECT regiva_year, regiva_number, order_label, shopify_order_id
                FROM receipt_regiva_index WHERE shopify_order_id = ?
                """,
                (1001,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 2025)
            self.assertEqual(row[1], 1)
            self.assertEqual(row[2], "#1001")

            n = backfill_regiva_index_from_receipts(conn, regiva_year=2025)
            self.assertEqual(n, 1)

    def test_set_regiva_sequence_next_399(self):
        conn = sqlite3.connect(":memory:")
        self._seed_orders(conn)
        from tiktok_shopify_reconcile.receipt_regiva import (
            allocate_regiva_number,
            inspect_regiva_sequence,
            set_regiva_sequence,
        )

        warnings = set_regiva_sequence(conn, 2025, 399)
        self.assertEqual(warnings, [])
        self.assertEqual(inspect_regiva_sequence(conn, 2025).next_number, 399)
        self.assertEqual(allocate_regiva_number(conn, 2025), 399)
        self.assertEqual(allocate_regiva_number(conn, 2025), 400)

    def test_set_regiva_sequence_warns_on_existing(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO receipts (
              shopify_order_id, order_name, regiva_year, regiva_number,
              vat_rate, created_at
            ) VALUES (1, '#1', 2025, 468, 22, '2025-01-01'),
                     (2, '#2', 2025, 399, 22, '2025-01-02')
            """
        )
        conn.execute(
            "INSERT INTO regiva_sequence (year, last_number) VALUES (2025, 468)"
        )
        conn.commit()
        from tiktok_shopify_reconcile.receipt_regiva import set_regiva_sequence

        warnings = set_regiva_sequence(conn, 2025, 399)
        self.assertEqual(len(warnings), 1)
        self.assertIn("468", warnings[0])

    def test_generate_missing_after_stale_sequence_continues_from_399(self):
        db, data = self._workdir()
        with sqlite3.connect(db) as conn:
            self._seed_orders(conn)
            conn.execute(
                """
                INSERT INTO receipts (
                  shopify_order_id, order_name, regiva_year, regiva_number,
                  vat_rate, created_at
                ) VALUES (1002, '#1002', 2025, 398, 22, '2025-01-01')
                """
            )
            conn.execute(
                "INSERT INTO regiva_sequence (year, last_number) VALUES (2025, 468)"
            )
            conn.commit()

        ok, err = generate_missing_receipts_for_year(
            db_path=db,
            year=2025,
            data_dir=data,
        )
        self.assertEqual(err, [])
        self.assertEqual(len(ok), 2)
        numbers = sorted(r.regiva_number for r in ok)
        self.assertEqual(numbers, [399, 400])

        with sqlite3.connect(db) as conn:
            ensure_extended_schema(conn)
            from tiktok_shopify_reconcile.receipt_regiva import inspect_regiva_sequence

            self.assertEqual(inspect_regiva_sequence(conn, 2025).next_number, 401)

    def test_generate_missing_skips_cancelled_and_zero(self):
        db, data = self._workdir()
        with sqlite3.connect(db) as conn:
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            orders = [
                (1001, "#1001", "2025-03-15", "Cliente A", 50.0, "paid"),
                (1002, "#1002", "2025-01-10", "Cliente B", 0.0, "paid"),
                (1003, "#1003", "2025-01-05", "Cliente C", 20.0, "cancelled"),
                (1004, "#1004", "2025-02-01", "Cliente D", 30.0, "voided"),
                (1005, "#1005", "2025-02-15", "Cliente E", None, "paid"),
            ]
            for oid, name, dt, cust, tot, fs in orders:
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                      shopify_order_id, order_name, order_label, order_date,
                      customer_name, total_sales, financial_status, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '2025-01-01T00:00:00Z')
                    """,
                    (oid, name, name, dt, cust, tot, fs),
                )
            conn.commit()

        ok, err = generate_missing_receipts_for_year(
            db_path=db,
            year=2025,
            data_dir=data,
        )
        self.assertEqual(err, [])
        self.assertEqual(len(ok), 1)
        self.assertEqual(ok[0].regiva_number, 1)

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT shopify_order_id FROM receipts ORDER BY regiva_number"
            ).fetchone()
            self.assertEqual(int(row[0]), 1001)

    def test_list_orders_ranked_excludes_cancelled_and_zero(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        orders = [
            (1001, "#1001", "2025-03-15", 50.0, "paid"),
            (1002, "#1002", "2025-01-10", 0.0, "paid"),
            (1003, "#1003", "2025-01-05", 20.0, "cancelled"),
        ]
        for oid, name, dt, tot, fs in orders:
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date,
                  total_sales, financial_status, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, '2025-01-01T00:00:00Z')
                """,
                (oid, name, name, dt, tot, fs),
            )
        conn.commit()
        ranked = list_orders_ranked_for_year(conn, 2025)
        self.assertEqual([o for o, _, _ in ranked], [1001])


if __name__ == "__main__":
    unittest.main()
