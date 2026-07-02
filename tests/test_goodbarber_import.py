import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.goodbarber_import import (
    import_goodbarber_csv,
    match_goodbarber_regiva,
    parse_goodbarber_csv,
    rematch_all_goodbarber_regiva,
)
from tiktok_shopify_reconcile.receipt_archive_import import upsert_receipt_regiva_index
from tiktok_shopify_reconcile.receipt_archive_import import ParsedReceiptArchive
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


_SAMPLE_CSV = """order_id;order_num;date;email;status;currency;subtotal;taxes;shipping;shipping_taxes;total;discount;promo_code;payment_mode;invoice_num;receipt_num;has_invoice;shipping_method;article_quantity;article_title;article_options_variants;article_price;article_sku;last_name;first_name;phone;company;vat_number;shipping_address_last_name;shipping_address_first_name;shipping_address;billing_address;shipping_tracking_num;customer_note;internal_note;origin;tax_amount_at_0.0;tax_amount_at_0.22;taxable_amount_at_0.0;taxable_amount_at_0.22;invoice_url;order_summary_url
2426608;299;2025-12-18;test@example.com;DELIVERED;EUR;20.41;4.49;5.66;1.24;31.80000;;;live;15;;True;GLS;1;Prodotto test;;24.90000;SR-003;Rossi;Mario;;;;;;;IPHONE;;;;;
"""


class TestGoodBarberImport(unittest.TestCase):
    def test_parse_and_match_by_index_label(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "gb.csv"
            csv_path.write_text(_SAMPLE_CSV, encoding="utf-8")
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            upsert_receipt_regiva_index(
                conn,
                regiva_year=2025,
                parsed=ParsedReceiptArchive(
                    regiva_number=392,
                    order_label="#299",
                    receipt_date="2025-12-23",
                    payment_prefix="P",
                ),
                shopify_order_id=None,
                imported_at="2025-01-01T00:00:00Z",
            )
            conn.commit()
            conn.close()

            orders = parse_goodbarber_csv(csv_path)
            self.assertEqual(len(orders), 1)
            self.assertEqual(orders[0].order_num, 299)

            summary = import_goodbarber_csv(db, csv_path, regiva_year=2025)
            self.assertEqual(summary.inserted, 1)
            self.assertEqual(summary.regiva_matched, 1)

            conn = sqlite3.connect(db)
            row = conn.execute(
                "SELECT regiva_display, regiva_match_method FROM goodbarber_orders WHERE order_num = 299"
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], "P392")
            self.assertEqual(row[1], "index_label")

    def test_rematch_updates_rows(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "gb.csv"
            csv_path.write_text(_SAMPLE_CSV, encoding="utf-8")
            db = Path(td) / "test.db"
            import_goodbarber_csv(db, csv_path)
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            upsert_receipt_regiva_index(
                conn,
                regiva_year=2025,
                parsed=ParsedReceiptArchive(
                    regiva_number=400,
                    order_label="#299",
                    receipt_date="2025-12-23",
                ),
                shopify_order_id=None,
                imported_at="2025-01-01T00:00:00Z",
            )
            conn.commit()
            matched, unmatched = rematch_all_goodbarber_regiva(conn, regiva_year=2025)
            conn.commit()
            reg = conn.execute(
                "SELECT regiva_number FROM goodbarber_orders WHERE order_num = 299"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(matched, 1)
            self.assertEqual(unmatched, 0)
            self.assertEqual(reg, 400)

    def test_payment_hint_not_confused_with_reg_pn(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            upsert_receipt_regiva_index(
                conn,
                regiva_year=2025,
                parsed=ParsedReceiptArchive(
                    regiva_number=345,
                    order_label="#2218",
                    receipt_date="2025-11-30",
                    payment_prefix="S",
                ),
                shopify_order_id=None,
                imported_at="2025-01-01T00:00:00Z",
            )
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  id, booking_date, value_date, description, credit, custom_field,
                  paypal_transaction_id, row_hash, imported_at, is_payout_transfer
                ) VALUES (
                  345, '2025-12-07', '2025-12-07', 'Order #268', 131.69, '2411619',
                  'pp-345', 'hash-pp', '2025-01-01T00:00:00Z', 0
                )
                """
            )
            conn.commit()
            conn.close()

            conn2 = sqlite3.connect(db)
            try:
                m = match_goodbarber_regiva(
                    conn2,
                    order_num=268,
                    order_date="2025-12-07",
                    total_eur=131.70,
                    regiva_year=2025,
                    goodbarber_order_id="2411619",
                )
            finally:
                conn2.close()
            self.assertIn("GB #268", m.payment_hint or "")
            self.assertIn("131.69", m.payment_hint or "")
            self.assertIn("mov.345", m.payment_hint or "")
            self.assertNotIn("PayPal #345", m.payment_hint or "")
            self.assertIsNone(m.regiva_number)


if __name__ == "__main__":
    unittest.main()
