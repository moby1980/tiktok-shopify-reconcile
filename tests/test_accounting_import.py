"""Tests for accounting XLSX import and reg PN diff."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.accounting_import import (
    account_key_from_path,
    compute_reg_pn_diff,
    compute_regiva_evasion,
    filter_accounting_import_errors,
    import_accounting_directory,
    import_accounting_xlsx,
    is_accounting_import_path,
    is_cash_regiva,
    is_excel_lock_filename,
    parse_account_xlsx,
    repair_accounting_rf_links,
    rf_numbers_from_incasso_causale,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


def _sample_xlsx(path: Path) -> None:
    df = pd.DataFrame(
        [
            {
                "Data regis.": "2025-06-30",
                "Numero regis.": 253,
                "Rif. Documento": "RF n. 253 del 30/06/2025",
                "Causale": "RICEVUTA FISC.",
                "Importo Dare": 25.57,
                "Importo Avere": 0,
                "Registro IVA": "1.3.2",
            },
            {
                "Data regis.": "2025-06-30",
                "Numero regis.": 371,
                "Rif. Documento": "PN-CGE",
                "Causale": "Incasso RF 253 del 30/06/25",
                "Importo Dare": 0,
                "Importo Avere": 25.57,
                "Registro IVA": "",
            },
        ]
    )
    df.to_excel(path, index=False)


class TestAccountingImport(unittest.TestCase):
    def test_account_key_from_filename(self):
        self.assertEqual(account_key_from_path(Path("Shoppay_439.XLSX")), ("shoppay", "439"))
        self.assertEqual(account_key_from_path(Path("Stripe.xlsx")), ("stripe", None))

    def test_skip_excel_lock_files(self):
        self.assertTrue(is_excel_lock_filename("~$contanti 495.XLSX"))
        self.assertTrue(is_excel_lock_filename("~$klarna 494.XLSX"))
        self.assertTrue(is_excel_lock_filename("~ 495.XLSX"))
        self.assertFalse(is_accounting_import_path(Path("~$contanti 495.XLSX")))
        self.assertFalse(is_accounting_import_path(Path("~ 495.XLSX")))
        self.assertTrue(is_accounting_import_path(Path("contanti 495.XLSX")))
        self.assertEqual(
            filter_accounting_import_errors(
                ["~$contanti 495.XLSX: Excel file format cannot be determined"]
            ),
            [],
        )

    def test_directory_import_ignores_lock_files(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "Stripe.xlsx"
            _sample_xlsx(path)
            (Path(td) / "~$contanti 495.XLSX").write_bytes(b"lock")
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            summary = import_accounting_directory(conn, Path(td), fiscal_year=2025)
            conn.close()
        self.assertEqual(summary.errors, [])
        self.assertGreaterEqual(summary.skipped, 1)
        self.assertEqual(summary.files_scanned, 1)

    def test_parse_rf_and_pn_incasso(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "Stripe.xlsx"
            _sample_xlsx(path)
            rows = parse_account_xlsx(path)
        self.assertEqual(len(rows), 2)
        rf = next(r for r in rows if r.row_kind == "rf")
        pn = next(r for r in rows if r.row_kind == "pn_incasso")
        self.assertEqual(rf.reg_number, 253)
        self.assertEqual(pn.reg_number, 371)
        self.assertEqual(pn.rf_numbers, [253])

    def test_incasso_causale_multi_rf(self):
        self.assertEqual(
            rf_numbers_from_incasso_causale(
                "Incasso RF 141 del 30/04/25 RF 86 del 30/04/25"
            ),
            [141, 86],
        )

    def test_parse_pn_incasso_multi_rf(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "TikTok_591.xlsx"
            df = pd.DataFrame(
                [
                    {
                        "Data regis.": "2025-04-28",
                        "Numero regis.": 201,
                        "Rif. Documento": "PN-CGE",
                        "Causale": "Incasso RF 141 del 30/04/25 RF 86 del 30/04/25",
                        "Importo Dare": 0,
                        "Importo Avere": 26.8,
                        "Registro IVA": "",
                    },
                ]
            )
            df.to_excel(path, index=False)
            rows = parse_account_xlsx(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].row_kind, "pn_incasso")
        self.assertEqual(rows[0].reg_number, 201)
        self.assertEqual(rows[0].rf_numbers, [141, 86])

    def test_regiva_evasion_multi_rf_on_single_pn(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "TikTok_593.xlsx"
            df = pd.DataFrame(
                [
                    {
                        "Data regis.": "2025-04-30",
                        "Numero regis.": 86,
                        "Rif. Documento": "RF n. 86 del 30/04/2025",
                        "Causale": "RICEVUTA FISC.",
                        "Importo Dare": 26.8,
                        "Importo Avere": 0,
                        "Registro IVA": "1.3.2",
                    },
                    {
                        "Data regis.": "2025-04-28",
                        "Numero regis.": 201,
                        "Rif. Documento": "PN-CGE",
                        "Causale": "Incasso RF 141 del 30/04/25 RF 86 del 30/04/25",
                        "Importo Dare": 0,
                        "Importo Avere": 26.8,
                        "Registro IVA": "",
                    },
                ]
            )
            df.to_excel(path, index=False)
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            import_accounting_xlsx(conn, path, fiscal_year=2025)
            conn.execute(
                """
                INSERT INTO receipt_regiva_index (
                  regiva_year, regiva_number, order_label, shopify_order_id,
                  receipt_date, payment_channel, payment_prefix, imported_at
                ) VALUES (2025, 86, 'VS-1006', 1006, '2025-04-30', 'TIK TOK', 'T', '2025-01-01')
                """
            )
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, credit, debit, description, imported_at, reg_iva
                ) VALUES ('b1', '2025-04-28', 26.8, 0, 'TIKTOK', '2025-01-01', '201')
                """
            )
            conn.commit()
            summary, rows = compute_regiva_evasion(conn, 2025)
            conn.close()
        self.assertEqual(summary.missing_incasso, 0)
        self.assertEqual(rows[0].status, "ok")
        self.assertEqual(rows[0].pn_incasso_reg, 201)

    def test_repair_accounting_rf_links(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO accounting_entries (
                  account_key, fiscal_year, reg_date, reg_number, doc_ref, causale,
                  dare, avere, row_kind, rf_numbers, source_file, row_hash, imported_at
                ) VALUES (
                  'tiktok', 2025, '2025-04-28', 201, 'PN-CGE',
                  'Incasso RF 141 del 30/04/25 RF 87 del 30/04/25',
                  0, 92.7, 'pn_incasso', '141', 't.xlsx', 'h1', '2025-01-01'
                )
                """
            )
            conn.commit()
            fixed = repair_accounting_rf_links(conn)
            row = conn.execute(
                "SELECT rf_numbers FROM accounting_entries WHERE reg_number = 201"
            ).fetchone()
            conn.close()
        self.assertEqual(fixed, 1)
        self.assertEqual(row[0], "141,87")

    def test_diff_pn_on_paypal(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "Stripe.xlsx"
            _sample_xlsx(path)
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            import_accounting_xlsx(conn, path, fiscal_year=2025)
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  paypal_transaction_id, row_hash, booking_date, credit,
                  imported_at, reg_iva, description
                ) VALUES ('pp1', 'h1', '2025-06-25', 25.57, '2025-01-01', '371', 'Order #32')
                """
            )
            conn.commit()
            _summary, diffs = compute_reg_pn_diff(conn)
            conn.close()
        statuses = {d.status for d in diffs}
        self.assertIn("db_pn_on_paypal", statuses)
        hit = next(d for d in diffs if d.status == "db_pn_on_paypal")
        self.assertEqual(hit.suggested_reg, "253")

    def test_import_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "Stripe.xlsx"
            _sample_xlsx(path)
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            s1 = import_accounting_xlsx(conn, path, fiscal_year=2025)
            s2 = import_accounting_xlsx(conn, path, fiscal_year=2025)
            conn.commit()
            n = conn.execute("SELECT COUNT(*) FROM accounting_entries").fetchone()[0]
            conn.close()
        self.assertEqual(s1.inserted, 2)
        self.assertEqual(s2.updated, 2)
        self.assertEqual(n, 2)

    def test_paired_incasso_commission_not_duplicate(self):
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, credit, debit, description, imported_at, reg_iva
            ) VALUES
              ('h1', '2025-05-16', 100.0, 0, 'BONIFICO STRIPE', '2025-01-01', '191'),
              ('h2', '2025-05-16', 0, 1.15, 'COMMISSIONI ACCREDITO BONIFICO', '2025-01-01', '191')
            """
        )
        conn.commit()
        summary, diffs = compute_reg_pn_diff(conn)
        conn.close()
        statuses = {d.status for d in diffs}
        self.assertEqual(summary.ok_paired, 1)
        self.assertEqual(summary.duplicate_db, 0)
        self.assertTrue("ok_paired" in statuses)

    def test_purchase_rows_excluded_from_diff(self):
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, credit, debit, description, imported_at, reg_iva
            ) VALUES
              ('h1', '2025-05-16', 0, 50.8, 'PAGAMENTOFATTURAAUTOSTRADE', '2025-01-01', '162'),
              ('h2', '2025-05-16', 0, 0.76, 'COMMISSIONIVIACARD', '2025-01-01', '162'),
              ('h3', '2025-05-16', 100.0, 0, 'BONIFICO STRIPE', '2025-01-01', '191')
            """
        )
        conn.commit()
        summary, diffs = compute_reg_pn_diff(conn)
        conn.close()
        self.assertEqual(summary.total_db_with_reg, 1)
        self.assertFalse(any(d.db_reg == "162" for d in diffs))

    def test_google_bank_rows_excluded_from_diff(self):
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, credit, debit, description, imported_at, reg_iva
            ) VALUES
              ('g1', '2025-05-22', 94.21, 0,
               'BONIFICO DALL''ESTERO GOOGLE IRELAND LIMITED DA CIT', '2025-01-01', '264'),
              ('g2', '2025-05-16', 100.0, 0, 'BONIFICO STRIPE', '2025-01-01', '191')
            """
        )
        conn.commit()
        summary, diffs = compute_reg_pn_diff(conn)
        conn.close()
        self.assertEqual(summary.total_db_with_reg, 1)
        self.assertFalse(any(d.db_reg == "264" for d in diffs))

    def test_bank_pn_wins_over_rf_same_number(self):
        """RF 354 shoppay e PN 354 tiktok: in banca 354 = PN, non ricevuta."""
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        imported_at = "2025-01-01T00:00:00+00:00"
        conn.executemany(
            """
            INSERT INTO accounting_entries (
              account_key, account_code, fiscal_year, reg_date, reg_number,
              doc_ref, causale, dare, avere, registro_iva, row_kind,
              rf_numbers, source_file, row_hash, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "shoppay", "439", 2025, "2025-11-30", 354,
                    "RF n. 354 del 30/11/2025", "RICEVUTA FISC.", 73.22, 0, "1.3.2",
                    "rf", "354", "t.xlsx", "h_rf354", imported_at,
                ),
                (
                    "tiktok", "591", 2025, "2025-06-30", 354,
                    "PN-CGE", "Incasso RF 244 del 30/06/25", 0, 18.8, "",
                    "pn_incasso", "244", "t.xlsx", "h_pn354", imported_at,
                ),
            ],
        )
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, credit, debit, description, imported_at, reg_iva
            ) VALUES ('b422', '2025-06-27', 22.86, 0, 'BONIFICO STRIPE', '2025-01-01', '354')
            """
        )
        conn.commit()
        summary, diffs = compute_reg_pn_diff(conn)
        conn.close()
        hit = next(d for d in diffs if d.db_tx_id and d.status != "pn_not_in_db")
        self.assertEqual(hit.status, "ok_pn")
        self.assertEqual(hit.accounting_account, "tiktok")
        self.assertEqual(hit.accounting_rf, "244")
        self.assertFalse(any(d.status == "pn_not_in_db" and d.accounting_reg == 354 for d in diffs))


class TestRegivaEvasion(unittest.TestCase):
    def test_account_key_from_filename_with_space(self):
        self.assertEqual(account_key_from_path(Path("stripe 411.XLSX")), ("stripe", "411"))
        self.assertEqual(account_key_from_path(Path("Shoppay_439.XLSX")), ("shoppay", "439"))

    def test_regiva_evasion_ok_when_rf_and_pn_in_scheda(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "stripe 411.xlsx"
            _sample_xlsx(path)
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            import_accounting_xlsx(conn, path, fiscal_year=2025)
            conn.execute(
                """
                INSERT INTO receipt_regiva_index (
                  regiva_year, regiva_number, order_label, shopify_order_id,
                  receipt_date, payment_channel, payment_prefix, imported_at
                ) VALUES (2025, 253, '#1001', 1001, '2025-06-30', 'STRIPE', 'S', '2025-01-01')
                """
            )
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, credit, debit, description, imported_at, reg_iva
                ) VALUES ('b1', '2025-06-30', 25.57, 0, 'STRIPE', '2025-01-01', '371')
                """
            )
            conn.commit()
            summary, rows = compute_regiva_evasion(conn, 2025)
            conn.close()
        self.assertEqual(summary.total_index, 1)
        self.assertEqual(summary.ok, 1)
        self.assertEqual(rows[0].status, "ok")
        self.assertEqual(rows[0].pn_incasso_reg, 371)
        self.assertEqual(rows[0].client_name, "stripe")
        self.assertEqual(rows[0].partitario, "411")
        self.assertEqual(rows[0].source_file, "stripe 411.xlsx")

    def test_regiva_evasion_missing_incasso(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "Stripe.xlsx"
            df = pd.DataFrame(
                [
                    {
                        "Data regis.": "2025-12-23",
                        "Numero regis.": 391,
                        "Rif. Documento": "RF n. 391 del 23/12/2025",
                        "Causale": "RICEVUTA FISC.",
                        "Importo Dare": 73.7,
                        "Importo Avere": 0,
                        "Registro IVA": "1.3.2",
                    },
                ]
            )
            df.to_excel(path, index=False)
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            import_accounting_xlsx(conn, path, fiscal_year=2025)
            conn.execute(
                """
                INSERT INTO receipt_regiva_index (
                  regiva_year, regiva_number, order_label, shopify_order_id,
                  receipt_date, payment_channel, payment_prefix, imported_at
                ) VALUES (2025, 391, '#2000', 2000, '2025-12-23', 'STRIPE', 'S', '2025-01-01')
                """
            )
            conn.commit()
            summary, rows = compute_regiva_evasion(conn, 2025)
            conn.close()
        self.assertEqual(summary.missing_incasso, 1)
        self.assertEqual(rows[0].status, "missing_incasso")

    def test_reg_pn_mismatch_rf_on_bank(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "Stripe.xlsx"
            _sample_xlsx(path)
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            import_accounting_xlsx(conn, path, fiscal_year=2025)
            conn.execute(
                """
                INSERT INTO receipt_regiva_index (
                  regiva_year, regiva_number, order_label, shopify_order_id,
                  receipt_date, payment_channel, payment_prefix, imported_at
                ) VALUES (2025, 253, '#1001', 1001, '2025-06-30', 'STRIPE', 'S', '2025-01-01')
                """
            )
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, credit, debit, description, imported_at, reg_iva
                ) VALUES ('b1', '2025-06-30', 25.57, 0, 'STRIPE', '2025-01-01', '253')
                """
            )
            conn.commit()
            _summary, rows = compute_regiva_evasion(conn, 2025)
            conn.close()
        self.assertEqual(rows[0].status, "reg_pn_mismatch")
        self.assertEqual(rows[0].pn_incasso_reg, 371)

    def test_regiva_evasion_ok_when_pn_reg_on_paypal_extract(self):
        """PayPal con reg PN incasso (221) invece di RF: non è missing_bank."""
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        imported_at = "2025-01-01T00:00:00+00:00"
        conn.executemany(
            """
            INSERT INTO accounting_entries (
              account_key, account_code, fiscal_year, reg_date, reg_number,
              doc_ref, causale, dare, avere, registro_iva, row_kind,
              rf_numbers, source_file, row_hash, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "paypal", "412", 2025, "2025-04-30", 91,
                    "RF n. 91", "RICEVUTA FISC.", 87.37, 0, "1.3.2",
                    "rf", "91", "paypal.xlsx", "h_rf91", imported_at,
                ),
                (
                    "paypal", "412", 2025, "2025-04-30", 221,
                    "PN-CGE", "Incasso RF 91 del 30/04/25", 0, 87.37, "",
                    "pn_incasso", "91", "paypal.xlsx", "h_pn221", imported_at,
                ),
            ],
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              receipt_date, payment_channel, payment_prefix, imported_at
            ) VALUES (2025, 91, '#2036', 2036, '2025-04-30', 'PAYPAL x CLIENTE PRIVATO', 'P', '2025-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO paypal_transactions (
              paypal_transaction_id, row_hash, booking_date, credit,
              description, imported_at, reg_iva
            ) VALUES ('pp91', 'hpp91', '2025-04-04', 87.37, 'Order #2036', '2025-01-01', '221')
            """
        )
        conn.commit()
        summary, rows = compute_regiva_evasion(conn, 2025)
        conn.close()
        self.assertEqual(summary.ok, 1)
        self.assertEqual(summary.missing_bank, 0)
        self.assertEqual(rows[0].status, "ok")
        self.assertEqual(rows[0].pn_incasso_reg, 221)
        self.assertEqual(rows[0].bank_channel, "paypal")
        self.assertEqual(rows[0].bank_reg, "221")

    def test_regiva_evasion_ok_cash_without_bank_extract(self):
        """Contanti evasa in scheda (RF+PN) senza estratto: non è missing_bank."""
        self.assertTrue(is_cash_regiva("C", "CONTANTI X CLIENTE PRIVATO"))
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        imported_at = "2025-01-01T00:00:00+00:00"
        conn.executemany(
            """
            INSERT INTO accounting_entries (
              account_key, account_code, fiscal_year, reg_date, reg_number,
              doc_ref, causale, dare, avere, registro_iva, row_kind,
              rf_numbers, source_file, row_hash, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "contanti", "495", 2025, "2025-05-31", 220,
                    "RF n. 220", "RICEVUTA FISC.", 19.92, 0, "1.3.2",
                    "rf", "220", "contanti 495.xlsx", "h_rf220", imported_at,
                ),
                (
                    "contanti", "495", 2025, "2025-12-31", 658,
                    "PN-CGE", "Incasso RF 220 del 31/05/25", 0, 19.92, "",
                    "pn_incasso", "220", "contanti 495.xlsx", "h_pn658", imported_at,
                ),
            ],
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              receipt_date, payment_channel, payment_prefix, imported_at
            ) VALUES (2025, 220, 'VS-1061', NULL, '2025-05-31', 'CONTANTI X CLIENTE PRIVATO', 'C', '2025-01-01')
            """
        )
        conn.commit()
        summary, rows = compute_regiva_evasion(conn, 2025)
        conn.close()
        self.assertEqual(summary.ok, 1)
        self.assertEqual(summary.ok_bank, 0)
        self.assertEqual(summary.missing_bank, 0)
        self.assertEqual(rows[0].status, "ok")
        self.assertEqual(rows[0].expected_account, "contanti")
        self.assertEqual(rows[0].pn_incasso_reg, 658)
        self.assertIsNone(rows[0].bank_channel)
        self.assertIn("contanti", rows[0].message.lower())

    def test_regiva_evasion_misclassified_contanti_on_banca_scheda(self):
        """Ricevuta contanti ma RF/PN su scheda banca: richiede reg PN in estratto."""
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        imported_at = "2025-01-01T00:00:00+00:00"
        conn.executemany(
            """
            INSERT INTO accounting_entries (
              account_key, account_code, fiscal_year, reg_date, reg_number,
              doc_ref, causale, dare, avere, registro_iva, row_kind,
              rf_numbers, source_file, row_hash, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "banca", "220", 2025, "2025-07-31", 268,
                    "RF n. 268 del 31/07/2025", "RICEVUTA FISC.", 89.7, 0, "1.3.2",
                    "rf", "268", "banca 220.xlsx", "h_rf268", imported_at,
                ),
                (
                    "banca", "220", 2025, "2025-12-31", 659,
                    "PN-CGE", "Incasso RF 268 del 31/07/25 RF 281 del 31/07/25",
                    0, 184.7, "", "pn_incasso", "268,281", "banca 220.xlsx", "h_pn659",
                    imported_at,
                ),
            ],
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              receipt_date, payment_channel, payment_prefix, imported_at
            ) VALUES (2025, 268, 'VS-1082', 1, '2025-07-31', 'CONTANTI X CLIENTE PRIVATO', 'C', '2025-01-01')
            """
        )
        conn.commit()
        self.assertFalse(
            is_cash_regiva("C", "CONTANTI X CLIENTE PRIVATO", scheda_account_key="banca")
        )
        summary, rows = compute_regiva_evasion(conn, 2025)
        conn.close()
        self.assertEqual(summary.missing_bank, 1)
        self.assertEqual(summary.ok, 0)
        self.assertEqual(rows[0].status, "missing_bank")
        self.assertEqual(rows[0].pn_incasso_reg, 659)
        self.assertIsNone(rows[0].reg_pn_estratto)
        self.assertEqual(rows[0].account_in_scheda, "banca")

    def test_regiva_evasion_bonifico_ignores_spurious_rf_on_bank(self):
        """RF 268/281: bonifico con PN condiviso; omonimie RF su banca non contano."""
        db_path = Path(tempfile.mkdtemp()) / "test.db"
        conn = sqlite3.connect(db_path)
        ensure_extended_schema(conn)
        imported_at = "2025-01-01T00:00:00+00:00"
        conn.executemany(
            """
            INSERT INTO accounting_entries (
              account_key, account_code, fiscal_year, reg_date, reg_number,
              doc_ref, causale, dare, avere, registro_iva, row_kind,
              rf_numbers, source_file, row_hash, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "bonifico", "220", 2025, "2025-07-31", 268,
                    "RF n. 268 del 31/07/2025", "RICEVUTA FISC.", 89.7, 0, "1.3.2",
                    "rf", "268", "Bonifico_220.xlsx", "h_rf268", imported_at,
                ),
                (
                    "banca", "220", 2025, "2025-12-31", 659,
                    "PN-CGE", "Incasso RF 268 del 31/07/25 RF 281 del 31/07/25",
                    0, 184.7, "", "pn_incasso", "268,281", "banca 220.xlsx", "h_pn659",
                    imported_at,
                ),
                (
                    "bonifico", "220", 2025, "2025-07-31", 281,
                    "RF n. 281 del 31/07/2025", "RICEVUTA FISC.", 95.0, 0, "1.3.2",
                    "rf", "281", "Bonifico_220.xlsx", "h_rf281", imported_at,
                ),
            ],
        )
        conn.executemany(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              receipt_date, payment_channel, payment_prefix, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (2025, 268, "VS-1082", 1, "2025-07-31", "CONTO CORRENTE x CLIENTE PRIVA", "B", imported_at),
                (2025, 281, "VS-1096", 2, "2025-07-31", "CONTO CORRENTE x CLIENTE PRIVA", "B", imported_at),
            ],
        )
        conn.executemany(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, credit, debit, description, imported_at, reg_iva
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("b268", "2025-05-24", None, 231.8, "PAGAMENTO POS", imported_at, "268"),
                ("b281", "2025-05-30", 86.74, None, "STRIPE", imported_at, "281"),
            ],
        )
        conn.commit()
        summary, rows = compute_regiva_evasion(conn, 2025)
        conn.close()
        by_num = {r.regiva_number: r for r in rows}
        self.assertEqual(by_num[268].status, "missing_bank")
        self.assertEqual(by_num[281].status, "missing_bank")
        self.assertEqual(summary.reg_pn_mismatch, 0)
        self.assertEqual(summary.missing_bank, 2)
        self.assertIsNone(by_num[268].reg_pn_estratto)
        self.assertIsNone(by_num[281].reg_pn_estratto)
        self.assertEqual(by_num[268].pn_incasso_reg, 659)
        self.assertEqual(by_num[281].pn_incasso_reg, 659)


if __name__ == "__main__":
    unittest.main()
