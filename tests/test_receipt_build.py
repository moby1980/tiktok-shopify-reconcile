import sqlite3
import unittest

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_pdf import (
    _truncate_item_description,
)
from tiktok_shopify_reconcile.receipt_build import (
    RECEIPT_FORMAT_FROM_YEAR,
    build_receipt_lines,
    clean_product_name,
    dedupe_line_rows_by_index,
    format_payment_channel,
    gross_to_net_and_vat,
    is_eu_country,
    load_receipt_document,
    is_switzerland,
    receipt_language_for_country,
    receipt_text,
    should_use_detailed_receipt,
    summarize_lines,
    uses_detailed_receipt_format,
)


class TestReceiptBuild(unittest.TestCase):
    def test_gross_to_net_22(self):
        net, vat = gross_to_net_and_vat(70.47)
        self.assertEqual(net, 57.76)
        self.assertEqual(vat, 12.71)

    def test_build_lines_with_discount(self):
        lines = build_receipt_lines(
            line_items=[
                ("1", "Prodotto A", "30.38"),
                ("1", "Prodotto B", "32.82"),
            ],
            discount_amount=7.60,
            discount_code="PROMO",
            shipping_amount=0.0,
            shipping_method=None,
        )
        self.assertEqual(len(lines), 3)
        self.assertTrue(any(ln.description.startswith("sconto") for ln in lines))
        self.assertTrue(any(ln.line_net < 0 for ln in lines))

    def test_summarize_lines(self):
        lines = build_receipt_lines(
            line_items=[("1", "X", "12.20")],
            discount_amount=None,
            discount_code=None,
            shipping_amount=None,
            shipping_method=None,
        )
        net, vat, gross = summarize_lines(lines)
        self.assertEqual(gross, 12.20)

    def test_uses_detailed_from_2026(self):
        self.assertFalse(uses_detailed_receipt_format(2025))
        self.assertTrue(uses_detailed_receipt_format(RECEIPT_FORMAT_FROM_YEAR))

    def test_clean_product_name_strips_sku(self):
        self.assertEqual(
            clean_product_name("Maschera Capelli (HC-MCC-1)"),
            "Maschera Capelli",
        )

    def test_dedupe_line_rows(self):
        rows = [
            (0, "1", "Prodotto A", "18.9"),
            (0, "1", "Prodotto A", "18.90"),
            (1, "2", "Prodotto B", "22.0"),
            (1, "2", "Prodotto B", "22.00"),
        ]
        out = dedupe_line_rows_by_index(rows)
        self.assertEqual(len(out), 2)

    def test_truncate_item_description(self):
        long_name = "A" * 50
        out = _truncate_item_description(long_name, max_len=44)
        self.assertTrue(out.endswith("..."))
        self.assertLessEqual(len(out), 44)

    def test_format_payment_channel(self):
        self.assertIn("PayPal", format_payment_channel("PayPal Express Checkout"))
        self.assertIn("Klarna", format_payment_channel("Klarna"))
        self.assertIn("TikTok", format_payment_channel("shopify_payments", tiktok_order_id="123"))
        self.assertIn("Shopify Payments", format_payment_channel("Shopify Payments + PayPal"))
        self.assertEqual(format_payment_channel("manual"), "Shopify")

    def test_detailed_pdf_if_line_items_2025(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date, payment_method
            ) VALUES (2, '#2000', 'Cliente', 50.0, '2025-06-01T00:00:00+00:00', '2025-12-01', 'PayPal')
            """
        )
        conn.execute(
            """
            CREATE TABLE shopify_order_line_items (
              shopify_order_id INTEGER, line_index INTEGER,
              lineitem_quantity TEXT, lineitem_name TEXT, lineitem_price TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO shopify_order_line_items VALUES (2, 0, '2', 'Prodotto', '25.00')"
        )
        self.assertTrue(should_use_detailed_receipt(conn, 2, 2025))
        conn.close()

    def test_receipt_language_for_country(self):
        self.assertEqual(receipt_language_for_country("IT"), "it")
        self.assertEqual(receipt_language_for_country("Italia"), "it")
        self.assertEqual(receipt_language_for_country("italy"), "it")
        self.assertEqual(receipt_language_for_country(None), "it")
        self.assertEqual(receipt_language_for_country(""), "it")
        self.assertEqual(receipt_language_for_country("France"), "en")
        self.assertEqual(receipt_language_for_country("DE"), "en")
        self.assertEqual(receipt_language_for_country("United States"), "en")

    def test_build_lines_english_discount_and_shipping(self):
        lines = build_receipt_lines(
            line_items=[("1", "Product", "30.38")],
            discount_amount=5.0,
            discount_code="PROMO",
            shipping_amount=4.0,
            shipping_method=None,
            lang="en",
        )
        self.assertTrue(any(ln.description.startswith("discount") for ln in lines))
        self.assertTrue(any(ln.description == "Shipment" for ln in lines))
        economy_lines = build_receipt_lines(
            line_items=[("1", "Product", "30.00")],
            discount_amount=None,
            discount_code=None,
            shipping_amount=10.0,
            shipping_method="Economy",
            lang="en",
        )
        self.assertTrue(any(ln.description == "Shipment" for ln in economy_lines))

    def test_is_eu_country(self):
        self.assertTrue(is_eu_country("IT"))
        self.assertTrue(is_eu_country("Italia"))
        self.assertTrue(is_eu_country(None))
        self.assertTrue(is_eu_country(""))
        self.assertTrue(is_eu_country("France"))
        self.assertTrue(is_eu_country("Germany"))
        self.assertFalse(is_eu_country("United States"))
        self.assertFalse(is_eu_country("US"))
        self.assertFalse(is_eu_country("Switzerland"))
        self.assertFalse(is_eu_country("CH"))
        self.assertFalse(is_eu_country("GB"))

    def test_load_document_no_vat_for_extra_eu(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        self._create_line_items_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date, billing_country
            ) VALUES (7, '#7007', 'John Doe', 50.0,
              '2026-03-01T00:00:00+00:00', '2026-03-10', 'United States')
            """
        )
        doc = load_receipt_document(conn, 7, regiva_number=1, regiva_year=2026)
        self.assertEqual(doc.lang, "en")
        self.assertFalse(doc.show_vat)
        conn.close()

    def test_format_customer_block_phone_after_country(self):
        from tiktok_shopify_reconcile.receipt_build import format_customer_block

        lines = format_customer_block(
            customer_name="Hans Muster",
            billing_city="Zurich",
            billing_zip="8000",
            billing_country="Switzerland",
            billing_phone="+41 79 123 45 67",
        )
        self.assertEqual(lines[-2], "Switzerland")
        self.assertEqual(lines[-1], "Tel : +41 79 123 45 67")

    def test_receipt_text_switzerland_uses_invoice(self):
        self.assertTrue(is_switzerland("Switzerland"))
        self.assertTrue(is_switzerland("CH"))
        self.assertEqual(receipt_text("en", country="Switzerland").meta_receipt, "Invoice:")
        self.assertEqual(receipt_text("en", country="France").meta_receipt, "Receipt:")

    def test_load_document_switzerland_invoice_label(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        self._create_line_items_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date, billing_country, billing_phone
            ) VALUES (9, '#9009', 'Hans Muster', 80.0,
              '2026-03-01T00:00:00+00:00', '2026-03-10', 'Switzerland', '+41791234567')
            """
        )
        doc = load_receipt_document(conn, 9, regiva_number=1, regiva_year=2026)
        self.assertEqual(doc.lang, "en")
        self.assertFalse(doc.show_vat)
        self.assertEqual(receipt_text(doc.lang, country=doc.billing_country).meta_receipt, "Invoice:")
        self.assertIn("Tel : +41791234567", doc.customer_lines)
        conn.close()

    def test_load_document_vat_for_eu_non_it(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        self._create_line_items_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date, billing_country
            ) VALUES (8, '#8008', 'Jean Dupont', 50.0,
              '2026-03-01T00:00:00+00:00', '2026-03-10', 'France')
            """
        )
        doc = load_receipt_document(conn, 8, regiva_number=1, regiva_year=2026)
        self.assertEqual(doc.lang, "en")
        self.assertTrue(doc.show_vat)
        conn.close()

    @staticmethod
    def _create_line_items_table(conn):
        conn.execute(
            """
            CREATE TABLE shopify_order_line_items (
              shopify_order_id INTEGER, line_index INTEGER,
              lineitem_quantity TEXT, lineitem_name TEXT, lineitem_price TEXT
            )
            """
        )

    def test_load_document_english_for_foreign_order(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        self._create_line_items_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date, billing_country
            ) VALUES (5, '#5005', 'John Doe', 50.0,
              '2026-02-01T00:00:00+00:00', '2026-02-10', 'France')
            """
        )
        doc = load_receipt_document(conn, 5, regiva_number=1, regiva_year=2026)
        self.assertEqual(doc.lang, "en")
        conn.close()

    def test_load_document_italian_for_it_order(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        self._create_line_items_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date, billing_country
            ) VALUES (6, '#6006', 'Mario Rossi', 50.0,
              '2026-02-01T00:00:00+00:00', '2026-02-10', 'IT')
            """
        )
        doc = load_receipt_document(conn, 6, regiva_number=1, regiva_year=2026)
        self.assertEqual(doc.lang, "it")
        conn.close()

    def test_load_from_sqlite(self):
        conn = sqlite3.connect(":memory:")
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, customer_name, total_sales,
              imported_at, order_date,
              discount_amount, shipping_amount, shipping_method
            ) VALUES (1, '#1001', 'Mario Rossi', 24.40, '2026-01-01T00:00:00+00:00',
              '2026-01-15', 0, 5.00, 'Corriere')
            """
        )
        conn.execute(
            """
            CREATE TABLE shopify_order_line_items (
              shopify_order_id INTEGER,
              line_index INTEGER,
              lineitem_quantity TEXT,
              lineitem_name TEXT,
              lineitem_price TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO shopify_order_line_items VALUES (1, 0, '1', 'Maschera', '19.40')"
        )
        doc = load_receipt_document(conn, 1, regiva_number=1, regiva_year=2026)
        self.assertEqual(doc.regiva_year, 2026)
        self.assertEqual(doc.order_date_display, "15/01/2026")
        self.assertGreaterEqual(len(doc.lines), 2)
        self.assertTrue(any("Maschera" in ln.description for ln in doc.lines))
        conn.close()


if __name__ == "__main__":
    unittest.main()
