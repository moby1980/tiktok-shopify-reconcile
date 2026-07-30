import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.receipt_purge import (
    plan_purge_regiva_year,
    purge_regiva_year,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestPurgeRegivaYear(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.data_dir = self.tmp / "data"
        self.db = self.tmp / "test.db"
        self.year_dir = self.data_dir / "ricevute" / "2025"
        self.year_dir.mkdir(parents=True)

    def _seed(self, conn: sqlite3.Connection) -> None:
        ensure_extended_schema(conn)
        conn.execute(
            "INSERT INTO regiva_sequence (year, last_number) VALUES (2025, 468)"
        )
        for n in (1, 398, 399, 400, 468):
            pdf = self.year_dir / f"REGIVA-{n}-ord{n}.pdf"
            pdf.write_bytes(b"%PDF")
            conn.execute(
                """
                INSERT INTO receipts (
                  shopify_order_id, order_name, regiva_year, regiva_number,
                  vat_rate, pdf_relpath, created_at
                ) VALUES (?, ?, 2025, ?, 22, ?, '2025-01-01')
                """,
                (n, f"#{n}", n, f"ricevute/2025/REGIVA-{n}-ord{n}.pdf"),
            )
            conn.execute(
                """
                INSERT INTO receipt_regiva_index (
                  regiva_year, regiva_number, order_label, imported_at
                ) VALUES (2025, ?, ?, '2025-01-01')
                """,
                (n, f"#{n}"),
            )
        conn.execute(
            """
            INSERT INTO reconciliation_matches (shopify_order_id, receipt_id, updated_at)
            SELECT shopify_order_id, id, '2025-01-01' FROM receipts WHERE regiva_number = 399
            """
        )
        conn.execute(
            """
            INSERT INTO goodbarber_orders (
              goodbarber_order_id, order_num, order_date, total_eur,
              imported_at, row_hash, regiva_year, regiva_number, regiva_display
            ) VALUES ('gb1', 1, '2025-06-01', 10.0, '2025-01-01', 'h1', 2025, 399, '399/2025')
            """
        )
        conn.commit()

    def test_dry_run_partial_from_399(self):
        conn = sqlite3.connect(self.db)
        self._seed(conn)
        plan = plan_purge_regiva_year(
            conn, 2025, data_dir=self.data_dir, from_number=399
        )
        self.assertEqual(plan.receipts_count, 3)
        self.assertEqual(plan.index_count, 3)
        self.assertEqual(plan.matches_to_clear, 1)
        self.assertEqual(plan.goodbarber_to_clear, 1)
        self.assertEqual(len(plan.pdf_paths), 3)

    def test_purge_partial_keeps_low_numbers(self):
        conn = sqlite3.connect(self.db)
        self._seed(conn)
        purge_regiva_year(
            conn,
            2025,
            data_dir=self.data_dir,
            from_number=399,
            dry_run=False,
            confirm=True,
        )
        remaining = conn.execute(
            "SELECT regiva_number FROM receipts WHERE regiva_year = 2025 ORDER BY regiva_number"
        ).fetchall()
        self.assertEqual([r[0] for r in remaining], [1, 398])
        self.assertTrue((self.year_dir / "REGIVA-1-ord1.pdf").is_file())
        self.assertFalse((self.year_dir / "REGIVA-399-ord399.pdf").is_file())
        seq = conn.execute(
            "SELECT last_number FROM regiva_sequence WHERE year = 2025"
        ).fetchone()
        self.assertEqual(seq[0], 398)
        match = conn.execute(
            "SELECT receipt_id FROM reconciliation_matches WHERE shopify_order_id = 399"
        ).fetchone()
        self.assertIsNone(match[0])

    def test_purge_partial_resets_sequence_flag(self):
        conn = sqlite3.connect(self.db)
        self._seed(conn)
        result = purge_regiva_year(
            conn,
            2025,
            data_dir=self.data_dir,
            from_number=399,
            dry_run=False,
            confirm=True,
        )
        self.assertTrue(result.sequence_reset)

    def test_purge_all_clears_year(self):
        conn = sqlite3.connect(self.db)
        self._seed(conn)
        purge_regiva_year(
            conn,
            2025,
            data_dir=self.data_dir,
            all_numbers=True,
            dry_run=False,
            confirm=True,
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM receipts WHERE regiva_year = 2025").fetchone()[0],
            0,
        )
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM receipt_regiva_index WHERE regiva_year = 2025"
            ).fetchone()[0],
            0,
        )
        self.assertIsNone(
            conn.execute("SELECT 1 FROM regiva_sequence WHERE year = 2025").fetchone()
        )
        self.assertEqual(list(self.year_dir.glob("*.pdf")), [])


if __name__ == "__main__":
    unittest.main()
