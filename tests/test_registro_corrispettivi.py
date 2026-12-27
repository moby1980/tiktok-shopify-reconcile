"""Tests for registro corrispettivi export module and web routes."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.registro_corrispettivi import (
    HEADERS,
    build_workbook_bytes,
    export_headers,
    export_registro_corrispettivi_bytes,
    fetch_rows,
    load_registro_corrispettivi,
    registro_corrispettivi_filename,
    registro_corrispettivi_summary,
    split_vat_22,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import app


class TestRegistroCorrispettiviModule(unittest.TestCase):
    def _seed_orders(self, conn: sqlite3.Connection) -> None:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        orders = [
            (2001, "#2001", "2026-01-10", "Cliente Gen", 122.0, "paid", "paypal"),
            (2002, "#2002", "2026-02-15", "Cliente Feb", 61.0, "paid", "shopify_payments"),
            (2003, "#2003", "2026-03-01", "Annullato", 75.0, "voided", "paypal"),
            (2004, "#2004", "2026-04-01", "Zero", 0.0, "paid", "manual"),
            (2005, "#2005", "2025-12-20", "Altro anno", 40.0, "paid", "paypal"),
        ]
        for oid, name, dt, cust, tot, fs, pm in orders:
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date,
                  customer_name, total_sales, financial_status, payment_method, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00Z')
                """,
                (oid, name, name, dt, cust, tot, fs, pm),
            )
        for col, typ in (("invoice_year", "INTEGER"), ("invoice_number", "INTEGER")):
            try:
                conn.execute(f"ALTER TABLE receipts ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:
                pass
        conn.execute(
            """
            INSERT INTO receipts (
              shopify_order_id, order_name, regiva_year, regiva_number,
              customer_name, total_gross, invoice_year, invoice_number, created_at
            ) VALUES (2001, '#2001', 2026, 10, 'Cliente Gen', 122.0, 2026, 1, '2026-01-01T00:00:00Z')
            """
        )
        conn.commit()

    def test_split_vat_22(self) -> None:
        imponibile, iva22 = split_vat_22(122.0)
        self.assertEqual(imponibile, 100.0)
        self.assertEqual(iva22, 22.0)
        self.assertAlmostEqual(imponibile + iva22, 122.0)

    def test_fetch_rows_filters_and_summarizes(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self._seed_orders(conn)
        rows, stats = fetch_rows(conn, 2026)
        conn.close()

        self.assertEqual(len(rows), 2)
        self.assertEqual(stats["total_orders"], 4)
        self.assertEqual(stats["excluded_cancelled"], 1)
        self.assertEqual(stats["excluded_zero_virtual"], 1)
        self.assertEqual(stats["excluded_zero"], 0)
        self.assertEqual(stats["with_receipt_regiva"], 1)
        self.assertEqual(stats["with_rank_only"], 1)
        self.assertEqual(stats["with_invoice"], 1)

        summary = registro_corrispettivi_summary(rows, stats)
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["total_eur"], 183.0)
        self.assertEqual(summary["total_imponibile"], 150.0)
        self.assertEqual(summary["total_iva22"], 33.0)
        self.assertEqual(summary["months_with_data"], 2)
        self.assertEqual(summary["invoices_count"], 1)
        self.assertIn("senza_incasso_count", summary)
        self.assertEqual(summary["senza_incasso_count"], 0)
        self.assertEqual(stats.get("senza_incasso"), 0)

        labels = {r["order_label"] for r in rows}
        self.assertEqual(labels, {"#2001", "#2002"})
        self.assertEqual(rows[0]["regiva_number"], 10)
        self.assertEqual(rows[0]["imponibile"], 100.0)
        self.assertEqual(rows[0]["iva22"], 22.0)
        self.assertEqual(rows[0]["totale"], 122.0)
        self.assertEqual(rows[0]["invoice"], "Si")
        self.assertEqual(rows[1]["invoice"], "No")

    def test_build_workbook_bytes_is_valid_xlsx(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self._seed_orders(conn)
        rows, stats = fetch_rows(conn, 2026)
        conn.close()

        body = build_workbook_bytes(rows, stats, 2026)
        self.assertTrue(body.startswith(b"PK"))
        with zipfile.ZipFile(BytesIO(body)) as zf:
            names = set(zf.namelist())
        self.assertIn("xl/workbook.xml", names)

        wb = load_workbook(BytesIO(body))
        self.assertNotIn("Riepilogo", wb.sheetnames)
        self.assertEqual(len(wb.sheetnames), 12)
        self.assertIn("Gen-2026", wb.sheetnames)
        self.assertIn("Feb-2026", wb.sheetnames)
        gen = wb["Gen-2026"]
        expected_headers = export_headers(rows)
        self.assertEqual([c.value for c in gen[1]], expected_headers)
        self.assertNotIn("IVA 10%", expected_headers)
        self.assertNotIn("IVA 5%", expected_headers)
        self.assertNotIn("IVA 4%", expected_headers)
        self.assertNotIn("Esenti/Non imponibili", expected_headers)
        self.assertEqual(expected_headers, HEADERS[:5] + HEADERS[9:])
        self.assertEqual(gen["A2"].value, "10/01/2026")
        self.assertEqual(gen["B2"].value, "#2001")
        self.assertEqual(gen["C2"].value, 10)
        self.assertEqual(gen["D2"].value, "€ 100,00")
        self.assertEqual(gen["E2"].value, "€ 22,00")
        self.assertEqual(gen["F2"].value, "€ 122,00")
        self.assertEqual(gen["G2"].value, "Si")

        footer_label = None
        footer_totale = None
        for row in gen.iter_rows(min_row=2, values_only=True):
            if len(row) >= 3 and row[2] == "Totale mese":
                footer_label = row
                footer_totale = row[5] if len(row) > 5 else None
                break
        self.assertIsNotNone(footer_label)
        self.assertEqual(footer_totale, "€ 122,00")
        self.assertEqual(len(footer_label), len(expected_headers))

    def test_export_registro_corrispettivi_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            self._seed_orders(conn)
            conn.close()

            body = export_registro_corrispettivi_bytes(db, 2026)
            self.assertGreater(len(body), 1000)
            self.assertEqual(registro_corrispettivi_filename(2026), "registro_corrispettivi_2026.xlsx")

    def test_load_registro_corrispettivi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            self._seed_orders(conn)
            conn.close()

            rows, stats = load_registro_corrispettivi(db, 2026)
            self.assertEqual(len(rows), 2)
            self.assertEqual(stats["year"], 2026)

    def test_senza_incasso_flag_for_manual_without_bank(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, order_date,
              customer_name, total_sales, financial_status, payment_method,
              paid_at, imported_at
            ) VALUES (
              4001, '#4001', '#4001', '2026-06-01', 'Cliente Bon',
              50.0, 'paid', 'manual', '2026-06-01', 'x'
            )
            """
        )
        conn.commit()
        rows, stats = fetch_rows(conn, 2026)
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["senza_incasso"])
        self.assertEqual(stats["senza_incasso"], 1)
        summary = registro_corrispettivi_summary(rows, stats)
        self.assertEqual(summary["senza_incasso_count"], 1)

    def test_page_no_longer_filters_senza_incasso(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date,
                  customer_name, total_sales, financial_status, payment_method,
                  paid_at, imported_at
                ) VALUES
                  (5001, '#5001', '#5001', '2026-07-01', 'A', 40.0, 'paid',
                   'manual', '2026-07-01', 'x'),
                  (5002, '#5002', '#5002', '2026-07-02', 'B', 40.0, 'paid',
                   'paypal', '2026-07-02', 'x')
                """
            )
            conn.commit()
            conn.close()
            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            page = client.get("/registro-corrispettivi?year=2026")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn("#5001", page.text)
            self.assertIn("#5002", page.text)
            self.assertNotIn("Solo senza incasso", page.text)
            self.assertNotIn("+ PN", page.text)
            self.assertNotIn("gestisci su Report incassi", page.text)
            self.assertNotIn("Senza incasso (bonifico)", page.text)
            self.assertIn("/report/incassi?canale=mancanti", page.text)

    def test_resolved_pn_note_is_giustificato(self) -> None:
        """Nota aperta resta senza_incasso; risoltala → giustificato non-canale."""
        from tiktok_shopify_reconcile.pn_notes import (
            create_pn_note_from_shopify_order,
            update_pn_note,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date,
                  customer_name, total_sales, financial_status, payment_method,
                  paid_at, imported_at
                ) VALUES
                  (6001, '#6001', '#6001', '2026-08-01', 'A', 50.0, 'paid',
                   'manual', '2026-08-01', 'x')
                """
            )
            note_id, _prog, _created = create_pn_note_from_shopify_order(
                conn, 6001, notes="cliente non ha pagato, anno prossimo"
            )
            rows_open, stats_open = load_registro_corrispettivi(db, 2026)
            self.assertEqual(stats_open.get("senza_incasso"), 1)
            self.assertTrue(rows_open[0]["senza_incasso"])
            update_pn_note(conn, note_id, resolved=True)
            conn.commit()
            conn.close()
            rows, stats = load_registro_corrispettivi(db, 2026)
            self.assertEqual(stats.get("senza_incasso"), 0)
            self.assertFalse(rows[0]["senza_incasso"])
            self.assertTrue(rows[0].get("pn_giustificato"))
            # Export commercialista: registro completo, senza colonne Note PN.
            body = export_registro_corrispettivi_bytes(db, 2026)
            from io import BytesIO

            from openpyxl import load_workbook

            wb = load_workbook(BytesIO(body))
            ws = wb["Ago-2026"]
            headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
            self.assertNotIn("Nota PN", headers)
            labels = [
                str(row[1])
                for row in ws.iter_rows(min_row=2, values_only=True)
                if row and row[1] and str(row[1]).startswith("#")
            ]
            self.assertIn("#6001", labels)

    def test_open_pn_note_stays_senza_incasso(self) -> None:
        """Aprire una nota non toglie l'ordine dai senza incasso."""
        from tiktok_shopify_reconcile.pn_notes import create_pn_note_from_shopify_order

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date,
                  customer_name, total_sales, financial_status, payment_method,
                  paid_at, imported_at
                ) VALUES
                  (2319, '#2319', '#2319', '2026-09-01', 'A', 80.0, 'paid',
                   'manual', '2026-09-01', 'x')
                """
            )
            create_pn_note_from_shopify_order(
                conn, 2319, notes="non evaso, da verificare"
            )
            conn.commit()
            rows, stats = load_registro_corrispettivi(db, 2026)
            self.assertEqual(stats.get("senza_incasso"), 1)
            self.assertTrue(rows[0]["senza_incasso"])
            self.assertFalse(rows[0].get("pn_giustificato"))
            # Chiudi la nota → esce dai senza incasso ma resta giustificato
            note_id = int(
                conn.execute(
                    "SELECT id FROM pn_notes WHERE notes LIKE '%shopify:2319%'"
                ).fetchone()[0]
            )
            from tiktok_shopify_reconcile.pn_notes import update_pn_note

            update_pn_note(conn, note_id, resolved=True)
            conn.commit()
            conn.close()
            rows2, stats2 = load_registro_corrispettivi(db, 2026)
            self.assertEqual(stats2.get("senza_incasso"), 0)
            self.assertFalse(rows2[0]["senza_incasso"])
            self.assertTrue(rows2[0].get("pn_giustificato"))


class TestRegistroCorrispettiviWeb(unittest.TestCase):
    def _seed_db(self, db: Path) -> None:
        conn = sqlite3.connect(db)
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, order_date,
              customer_name, total_sales, financial_status, payment_method, imported_at
            ) VALUES (3001, '#3001', '#3001', '2026-05-12', 'Cliente Web', 122.0, 'paid', 'tiktok_shop', '2026-01-01T00:00:00Z')
            """
        )
        conn.commit()
        conn.close()

    def test_page_and_export_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_db(db)
            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)

            page = client.get("/registro-corrispettivi?year=2026")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn("Registro corrispettivi", page.text)
            self.assertIn("Scarica Excel", page.text)
            self.assertNotIn("Scarica Excel mancanti / note", page.text)
            self.assertNotIn("+ PN", page.text)
            self.assertIn("Corrispettivi inclusi", page.text)
            self.assertIn("Anteprima", page.text)
            self.assertIn("N.Ordine", page.text)
            self.assertIn("IVA 22%", page.text)
            self.assertNotIn("IVA 10%", page.text)
            self.assertNotIn("Esenti", page.text)
            self.assertIn("#3001", page.text)
            self.assertIn('value="2026"', page.text)
            # Resoconto chiuso/aperto spostato su Report incassi
            self.assertNotIn("Senza incasso (bonifico)", page.text)
            self.assertNotIn("gestisci su Report incassi", page.text)
            self.assertNotIn("Solo senza incasso", page.text)
            self.assertIn("Report incassi", page.text)

            export = client.get("/registro-corrispettivi/export?year=2026")
            self.assertEqual(export.status_code, 200)
            self.assertIn(
                "spreadsheetml",
                export.headers.get("content-type", ""),
            )
            self.assertIn(
                'filename="registro_corrispettivi_2026.xlsx"',
                export.headers.get("content-disposition", ""),
            )
            self.assertTrue(export.content.startswith(b"PK"))

    def test_page_defaults_to_work_year_cookie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_db(db)
            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            client.cookies.set("shopify_hub_work_year", "2026")

            page = client.get("/registro-corrispettivi")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn('value="2026"', page.text)
            self.assertIn("Anno di lavoro in header", page.text)

    def test_missing_db_redirects_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.db"
            os.environ["TSR_DB"] = str(missing)
            client = TestClient(app)
            resp = client.get("/registro-corrispettivi", follow_redirects=False)
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers.get("location"), "/")
