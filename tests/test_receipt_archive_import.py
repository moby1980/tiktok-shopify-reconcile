import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_archive_import import (
    clear_auto_written_bank_regiva,
    format_regiva_pn,
    import_receipt_archive_directory,
    parse_receipt_archive_text,
    payment_channel_to_prefix,
    regiva_display_by_shopify_ids,
    resolve_regiva_for_bank_row,
    resolve_shopify_order_id,
    resolve_shopify_order_from_receipt_hints,
    sync_shopify_orders_reg_pn_from_statement,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_SAMPLE_84 = """
Ricevuta : 84
Data : 02/04/2025
Codice cliente : 591
Da: Ricevuta a:
NIXXIS S.r.l TIK TOK
P.IVA: 12197031003 Ordine #2030
Michela Peia
"""

_SAMPLE_VS = """
Ricevuta : 200
Data : 31/05/2025
NIXXIS S.r.l TIK TOK
P.IVA: 12197031003 Ordine VS-1041
"""

_SAMPLE_PAYPAL = """
Ricevuta : 100
NIXXIS S.r.l PAYPAL x CLIENTE PRIVATO
Ordine #2045
"""


class TestReceiptArchiveParse(unittest.TestCase):
    def test_parse_hash_order(self):
        p = parse_receipt_archive_text(_SAMPLE_84, filename="84.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.regiva_number, 84)
        self.assertEqual(p.order_label, "#2030")
        self.assertEqual(p.receipt_date, "2025-04-02")
        self.assertEqual(p.payment_prefix, "T")

    def test_parse_vs_order(self):
        p = parse_receipt_archive_text(_SAMPLE_VS, filename="200.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.regiva_number, 200)
        self.assertEqual(p.order_label, "VS-1041")
        self.assertEqual(p.payment_prefix, "T")

    def test_parse_s_order_normalized_to_vs(self):
        text = (
            "Ricevuta : 186\n"
            "Data : 31/05/2025\n"
            "NIXXIS S.r.l TIK TOK\n"
            "P.IVA: 12197031003 Ordine S-1027\n"
        )
        p = parse_receipt_archive_text(text, filename="186.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.regiva_number, 186)
        self.assertEqual(p.order_label, "VS-1027")
        self.assertEqual(p.payment_prefix, "T")

    def test_parse_customer_name_ordine_line(self):
        text = (
            "Ricevuta : 187\n"
            "Data : 31/05/2025\n"
            "NIXXIS S.r.l TIK TOK\n"
            "P.IVA: 12197031003 Ordine Isabella Gaglioti\n"
            "Vallelunga 9 Catona Appartamento\n"
            "Totale (IVA inclusa) 51,70\n"
        )
        p = parse_receipt_archive_text(text, filename="187.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.regiva_number, 187)
        self.assertEqual(p.order_label, "")
        self.assertEqual(p.customer_name_hint, "Isabella Gaglioti")
        self.assertAlmostEqual(p.total_gross or 0, 51.70)

    def test_payment_channel_prefixes(self):
        self.assertEqual(payment_channel_to_prefix("PAYPAL x CLIENTE PRIVATO"), "P")
        self.assertEqual(payment_channel_to_prefix("CONTO CORRENTE x CLIENTE PRIVA"), "B")
        self.assertEqual(payment_channel_to_prefix("KLARNA"), "K")
        self.assertEqual(payment_channel_to_prefix("SHOPPAY x CLIENTE PRIVATO"), "S")
        self.assertEqual(payment_channel_to_prefix("CONTANTI X CLIENTE PRIVATO"), "C")
        self.assertEqual(format_regiva_pn("T", 84), "T84")

    def test_parse_paypal_prefix(self):
        p = parse_receipt_archive_text(_SAMPLE_PAYPAL, filename="100.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.payment_prefix, "P")

    def test_parse_order_before_customer_name_on_same_line(self):
        text = (
            "Ricevuta : 151\n"
            "NIXXIS S.r.l TIK TOK\n"
            "P.IVA: 12197031003 Ordine #2094Claudia Cuzzi\n"
        )
        p = parse_receipt_archive_text(text, filename="151.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.order_label, "#2094")

    def test_regiva_from_filename_if_missing_in_text(self):
        text = "Data : 01/01/2025\nOrdine #1000\n"
        p = parse_receipt_archive_text(text, filename="55.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.regiva_number, 55)

    def test_parse_goodbarber_order_label(self):
        text = (
            "Ricevuta : 390\n"
            "Data : 23/12/2025\n"
            "NIXXIS S.r.l PAYPAL x CLIENTE PRIVATO\n"
            "P.IVA: 12197031003 Ordine GB #268 Giovanna De pascalis\n"
            "Totale (IVA inclusa) 131,70\n"
        )
        p = parse_receipt_archive_text(text, filename="390.pdf")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.regiva_number, 390)
        self.assertEqual(p.order_label, "#268")
        self.assertEqual(p.payment_prefix, "P")


class TestReceiptArchiveImport(unittest.TestCase):
    def test_import_directory_and_resolve_shopify(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            conn = sqlite3.connect(td_path / "test.db")
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, imported_at
                ) VALUES (6803813466448, '#2030', '#2030', 'x')
                """
            )
            conn.commit()
            sid = resolve_shopify_order_id(conn, "#2030")
            self.assertEqual(sid, 6803813466448)

            pdf_dir = td_path / "pdfs"
            pdf_dir.mkdir()
            # Test import uses text parse path via minimal fake - use parse only in unit;
            # integration: mock pdf with pdfplumber would be heavy; import empty dir ok
            summary = import_receipt_archive_directory(conn, pdf_dir, regiva_year=2025)
            conn.commit()
            self.assertEqual(summary.scanned, 0)
            conn.close()


    def test_resolve_multi_order_labels(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.executemany(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, imported_at
                ) VALUES (?, ?, ?, 'x')
                """,
                [(1, "VS-1076", "VS-1076"), (2, "VS-1077", "VS-1077")],
            )
            conn.executemany(
                """
                INSERT INTO receipt_regiva_index (
                  regiva_year, regiva_number, order_label, shopify_order_id,
                  payment_prefix, imported_at
                ) VALUES (2025, ?, ?, ?, 'T', 'x')
                """,
                [(248, "VS-1076", 1), (249, "VS-1077", 2)],
            )
            conn.commit()
            resolved = resolve_regiva_for_bank_row(
                conn,
                reconcile_ref="SH:1|SH:2",
                shopify_order_labels="VS-1076|VS-1077",
            )
            conn.close()
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved[0], "248|249")
            self.assertEqual(resolved[1], "T248|T249")
            self.assertEqual(resolved[2], "VS-1076|VS-1077")

    def test_resolve_regiva_when_db_labels_missing_second_order(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.executemany(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (?, ?, ?, 'x')
            """,
            [
                (6676432159061, "VS-1028", "VS-1028"),
                (6676566245717, "VS-1029", "VS-1029"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, ?, ?, ?, 'T', 'x')
            """,
            [
                (187, "VS-1028", 6676432159061),
                (188, "VS-1029", 6676566245717),
            ],
        )
        conn.commit()
        resolved = resolve_regiva_for_bank_row(
            conn,
            reconcile_ref="SH:6676432159061|SH:6676566245717",
            shopify_order_labels="VS-1029",
            order_label="VS-1029",
        )
        conn.close()
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual(resolved[1], "T187|T188")

    def test_resolve_shopify_from_customer_and_total(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name,
              total_sales, order_date, imported_at
            ) VALUES (6676432159061, 'VS-1028', 'VS-1028', 'Isabella Gaglioti',
                      51.7, '2025-05-31', 'x')
            """
        )
        conn.commit()
        sid, lbl = resolve_shopify_order_from_receipt_hints(
            conn,
            customer_name="Isabella Gaglioti",
            total_gross=51.70,
            receipt_date="2025-05-31",
        )
        conn.close()
        self.assertEqual(sid, 6676432159061)
        self.assertEqual(lbl, "VS-1028")

    def test_clear_auto_written_bank_regiva_keeps_manual(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (1, 'VS-1010', 'VS-1010', 'x')
            """
        )
        conn.executemany(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, reg_iva, shopify_order_labels, reconcile_ref, imported_at
            ) VALUES (?, ?, ?, ?, ?, 'x')
            """,
            [
                ("h1", "2025-05-10", "T144", "VS-1010", "SH:1"),
                ("h2", "2025-05-10", "300", "VS-1010", "SH:1"),
                ("h3", "2025-04-01", "144", "VS-1010", "SH:1"),
            ],
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 144, 'VS-1010', 1, 'T', 'x')
            """
        )
        conn.commit()
        n, ids = clear_auto_written_bank_regiva(conn, since_date="2025-05-05")
        conn.commit()
        rows = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT id, reg_iva FROM bank_transactions ORDER BY id"
            ).fetchall()
        }
        conn.close()
        self.assertEqual(n, 1)
        self.assertEqual(ids, [1])
        self.assertIsNone(rows[1])
        self.assertEqual(rows[2], "300")
        self.assertEqual(rows[3], "144")

    def test_regiva_display_by_shopify_ids(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.executemany(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (?, ?, ?, 'x')
            """,
            [(1, "VS-1010", "VS-1010"), (2, "#2272", "#2272")],
        )
        conn.executemany(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, ?, ?, ?, ?, 'x')
            """,
            [(144, "VS-1010", 1, "T"), (7, "#2272", 2, "P")],
        )
        conn.commit()
        out = regiva_display_by_shopify_ids(conn, [1, 2, 99])
        conn.close()
        self.assertEqual(out[1], "T144")
        self.assertEqual(out[2], "P7")
        self.assertNotIn(99, out)

    def test_sync_shopify_orders_reg_pn_from_statement(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (1, '#2272', '#2272', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, reg_iva, reconcile_ref, shopify_order_labels, imported_at
            ) VALUES ('h1', '2026-06-01', NULL, 'SH:1', '#2272', 'x')
            """
        )
        conn.commit()
        n = sync_shopify_orders_reg_pn_from_statement(
            conn,
            table="bank_transactions",
            tx_id=1,
            reg_pn="328",
        )
        conn.commit()
        reg = conn.execute(
            "SELECT reg_iva FROM shopify_orders WHERE shopify_order_id = 1"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(n, 1)
        self.assertEqual(reg, "328")

    def test_backfill_reg_pn_from_sp_bank_row(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (6599273185616, '#1923', '#1923', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, reg_iva, reconcile_ref,
              shopify_order_labels, order_label, imported_at
            ) VALUES (
              'h-sp', '2025-01-06', '15', 'SP:120448647504', '#1923', '#1923', 'x'
            )
            """
        )
        conn.commit()
        import tiktok_shopify_reconcile.receipt_archive_import as rai

        rai._shopify_reg_pn_backfilled_dbs.clear()
        n = rai.backfill_shopify_orders_reg_pn_from_statements(conn)
        conn.commit()
        reg = conn.execute(
            "SELECT reg_iva FROM shopify_orders WHERE shopify_order_id = 6599273185616"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(n, 1)
        self.assertEqual(reg, "15")


if __name__ == "__main__":
    unittest.main()
