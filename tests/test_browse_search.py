import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.browse_search import browse_search_like_patterns
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import _fetch_bank_transactions_page


class TestBrowseSearchPatterns(unittest.TestCase):
    def test_comma_amount_finds_dot_storage(self):
        patterns = browse_search_like_patterns("30,40")
        self.assertIn("%30.4%", patterns)

    def test_dot_amount_variants(self):
        patterns = browse_search_like_patterns("30.4")
        self.assertIn("%30.4%", patterns)
        self.assertIn("%30,40%", patterns)

    def test_plain_text_unchanged(self):
        patterns = browse_search_like_patterns("SHOPIFY")
        self.assertEqual(patterns, ["%SHOPIFY%"])

    def test_italian_date_adds_iso(self):
        patterns = browse_search_like_patterns("07/05/2025")
        self.assertIn("%2025-05-07%", patterns)

    def test_bank_search_finds_order_label_and_reg(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, value_date, credit, description,
                  imported_at, reg_iva, shopify_order_labels, order_label
                ) VALUES ('h1', '2025-05-08', '2025-05-08', 87.8, 'BONIFICO TEST',
                          'x', '240', 'S152', '#2095')
                """
            )
            conn.commit()
            conn.close()
            _, rows = _fetch_bank_transactions_page(
                db, limit=10, offset=0, query="S152"
            )
            self.assertEqual(len(rows), 1)
            _, rows2 = _fetch_bank_transactions_page(
                db, limit=10, offset=0, query="07/05/2025"
            )
            self.assertEqual(len(rows2), 0)
            _, rows3 = _fetch_bank_transactions_page(
                db, limit=10, offset=0, query="08/05/2025"
            )
            self.assertEqual(len(rows3), 1)


if __name__ == "__main__":
    unittest.main()
