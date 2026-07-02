import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_tiktok_stub_tables
from tiktok_shopify_reconcile.pipeline import table_counts_for_year


class TestTableCountsForYear(unittest.TestCase):
    def test_tiktok_stub_tables_without_legacy_date_columns(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_tiktok_stub_tables(conn)
            conn.commit()
            conn.close()
            counts = table_counts_for_year(db, 2025)
            self.assertIn("tiktok_order_details", counts)
            self.assertIn("tiktok_payments", counts)
            self.assertEqual(counts["tiktok_order_details"], 0)
            self.assertEqual(counts["tiktok_payments"], 0)

    def test_tiktok_order_details_uses_available_date_column(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_tiktok_stub_tables(conn)
            conn.execute(
                "ALTER TABLE tiktok_order_details ADD COLUMN order_date TEXT"
            )
            conn.execute(
                """
                INSERT INTO tiktok_order_details (row_hash, imported_at, order_date)
                VALUES ('h1', '2025-01-01', '2025-03-15')
                """
            )
            conn.execute(
                """
                INSERT INTO tiktok_order_details (row_hash, imported_at, order_date)
                VALUES ('h2', '2025-01-01', '2024-12-31')
                """
            )
            conn.commit()
            conn.close()
            counts = table_counts_for_year(db, 2025)
            self.assertEqual(counts["tiktok_order_details"], 1)


if __name__ == "__main__":
    unittest.main()
