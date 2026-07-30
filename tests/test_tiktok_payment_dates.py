import sqlite3
import unittest

from tiktok_shopify_reconcile.database import ensure_tiktok_stub_tables
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.tiktok import parse_tiktok_payment_date, repair_tiktok_payment_dates


class TestTiktokPaymentDates(unittest.TestCase):
    def test_parse_yyyy_slash_mm_dd(self):
        self.assertEqual(parse_tiktok_payment_date("2025/05/31"), "2025-05-31")
        self.assertEqual(parse_tiktok_payment_date("2025/06/03"), "2025-06-03")

    def test_parse_iso_and_eu(self):
        self.assertEqual(parse_tiktok_payment_date("2025-05-31"), "2025-05-31")
        self.assertEqual(parse_tiktok_payment_date("31/05/2025"), "2025-05-31")

    def test_repair_initiation_from_raw(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_tiktok_stub_tables(conn)
        conn.execute(
            "ALTER TABLE tiktok_payments ADD COLUMN recon_payment_initiation_date TEXT"
        )
        conn.execute(
            "ALTER TABLE tiktok_payments ADD COLUMN recon_payment_date TEXT"
        )
        conn.execute(
            "ALTER TABLE tiktok_payments ADD COLUMN payment_initiation_date TEXT"
        )
        conn.execute(
            "ALTER TABLE tiktok_payments ADD COLUMN payment_completion_date TEXT"
        )
        conn.execute(
            """
            INSERT INTO tiktok_payments (
              row_hash, imported_at, payment_initiation_date, payment_completion_date,
              recon_payment_initiation_date, recon_payment_date
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("h1", "2026-01-01", "2025/05/31", "2025/06/03", "2025-05-31", "2025-06-03"),
        )
        conn.execute(
            """
            INSERT INTO tiktok_payments (
              row_hash, imported_at, payment_initiation_date, payment_completion_date,
              recon_payment_initiation_date, recon_payment_date
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("h2", "2026-01-01", "2025/05/31", "2025/06/03", "31/05/2025", "03/06/2025"),
        )
        n = repair_tiktok_payment_dates(conn)
        self.assertEqual(n, 1)
        init, comp = conn.execute(
            "SELECT recon_payment_initiation_date, recon_payment_date FROM tiktok_payments WHERE row_hash = 'h2'"
        ).fetchone()
        self.assertEqual(init, "2025-05-31")
        self.assertEqual(comp, "2025-06-03")
        conn.close()


if __name__ == "__main__":
    unittest.main()
