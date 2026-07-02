import sqlite3
import unittest

from tiktok_shopify_reconcile.bank_bonifico_suggest import (
    extract_bonifico_payer_name,
    format_bonifico_order_suggestion,
    is_private_incoming_bonifico,
    names_compliant_with_bonifico,
    regiva_suggest_for_bonifico_candidates,
    suggest_shopify_orders_for_bonifico,
)
from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestBonificoParse(unittest.TestCase):
    def test_private_bonifico_detection(self):
        self.assertTrue(
            is_private_incoming_bonifico(
                "BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI"
            )
        )
        self.assertTrue(
            is_private_incoming_bonifico(
                "BONIFICODAORLANDOMARIA DABCITITMMXXX URI"
            )
        )
        self.assertFalse(
            is_private_incoming_bonifico(
                "BONIFICO DALL'ESTERO PAYPAL EUROPE S.A.R.L. ET CIE S.C.A DA PPL"
            )
        )
        self.assertFalse(is_private_incoming_bonifico("PAGAMENTO SHOPIFY"))

    def test_extract_payer_name(self):
        self.assertEqual(
            extract_bonifico_payer_name("BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI"),
            "CLAUDIA CUZZI",
        )
        self.assertEqual(
            extract_bonifico_payer_name("BONIFICODAORLANDOMARIA DABCITITMMXXX URI"),
            "ORLANDOMARIA",
        )

    def test_name_compliance(self):
        self.assertTrue(
            names_compliant_with_bonifico("CLAUDIA CUZZI", "Claudia Cuzzi")
        )
        self.assertTrue(
            names_compliant_with_bonifico("ORLANDO MARIA", "Maria Orlando")
        )
        self.assertTrue(
            names_compliant_with_bonifico("ORLANDOMARIA", "Maria Orlando")
        )
        self.assertFalse(
            names_compliant_with_bonifico("CLAUDIA CUZZI", "Mario Rossi")
        )


class TestBonificoSuggestIntegration(unittest.TestCase):
    def test_suggest_by_amount_and_name(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="2025-05-14",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2097")
        self.assertEqual(
            format_bonifico_order_suggestion(hits),
            "#2097",
        )

    def test_suggest_with_italian_booking_date(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="14/05/2025",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2097")

    def test_regiva_suggest_from_bonifico_order(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (6804020429136, '#2031', '#2031', 'Maria Orlando', 'Maria Orlando',
                      128.52, '2025-04-01', 'manual', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 85, '#2031', 6804020429136, 'B', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=128.52,
            booking_date="03/04/2025",
            description="BONIFICODAORLANDOMARIA DABCITITMMXXX URI",
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            regiva_suggest_for_bonifico_candidates(conn, hits),
            "B85",
        )
        conn.close()

    def test_no_regiva_when_order_not_in_index(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="14/05/2025",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        self.assertEqual(hits[0]["order_label"], "#2097")
        self.assertIsNone(regiva_suggest_for_bonifico_candidates(conn, hits))
        conn.close()

    def test_bonifico_does_not_match_other_claudia_order(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.executemany(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (?, ?, ?, 'Claudia Cuzzi', 'Claudia Cuzzi', ?, '2025-05-12', ?, 'x')
            """,
            [
                (7003752300880, "#2094", "#2094", 23.9, "tiktok_shop"),
                (7016959148368, "#2097", "#2097", 39.9, "manual"),
            ],
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 151, '#2094Claudia', NULL, 'T', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="14/05/2025",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2097")
        self.assertNotEqual(
            regiva_suggest_for_bonifico_candidates(conn, hits),
            "T151",
        )
        conn.close()


if __name__ == "__main__":
    unittest.main()
