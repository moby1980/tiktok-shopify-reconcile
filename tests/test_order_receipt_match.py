import sqlite3
import unittest

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.order_receipt_match import (
    bank_credit_matches_order_totals,
    extract_fat_product_lines,
    order_lines_match_receipt_lines,
    product_names_compatible,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_FAT_186 = """
Ricevuta : 186
Ordine S-1027
Collana Astro 22 19,90 1 19,90
RIMBORSO SPESE POSTALI SPEDIZ. 22 1,90
Totale (IVA inclusa) 20,80
"""


class TestOrderReceiptMatch(unittest.TestCase):
    def test_product_names_compatible(self):
        self.assertTrue(
            product_names_compatible("Collana Astro - Argento", "Collana Astro")
        )
        self.assertFalse(
            product_names_compatible("Shampoo Purificante", "Collana Astro")
        )

    def test_extract_fat_product_lines(self):
        lines = extract_fat_product_lines(_FAT_186)
        self.assertEqual(lines, ["Collana Astro"])

    def test_order_lines_match_receipt(self):
        ok, unmatched = order_lines_match_receipt_lines(
            ["Collana Astro - Argento"],
            ["Collana Astro"],
        )
        self.assertTrue(ok)
        self.assertEqual(unmatched, [])

    def test_single_order_strict_amount(self):
        ok, reason = bank_credit_matches_order_totals(24.76, [20.80])
        self.assertFalse(ok)
        self.assertIn("24.76", reason)
        self.assertIn("20.80", reason)

    def test_exact_amount_ok(self):
        ok, reason = bank_credit_matches_order_totals(20.80, [20.80])
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_multi_order_sum_ok(self):
        ok, _ = bank_credit_matches_order_totals(183.19, [51.70, 130.60])
        self.assertTrue(ok)


class TestShopifyLineItems(unittest.TestCase):
    def test_shopify_product_names(self):
        from tiktok_shopify_reconcile.order_receipt_match import shopify_order_product_names

        from tiktok_shopify_reconcile.database import ensure_shopify_line_items_table

        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        ensure_shopify_line_items_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (1, 'VS-1027', 'VS-1027', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO shopify_order_line_items (
              row_hash, shopify_order_id, line_index, lineitem_name, lineitem_quantity,
              lineitem_price, imported_at
            ) VALUES ('h', 1, 0, 'Collana Astro - Argento', '1', '18.9', 'x')
            """
        )
        conn.commit()
        names = shopify_order_product_names(conn, 1)
        conn.close()
        self.assertEqual(names, ["Collana Astro - Argento"])


if __name__ == "__main__":
    unittest.main()
