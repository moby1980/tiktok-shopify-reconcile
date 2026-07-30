import sqlite3
import os
import tempfile
import unittest
import zipfile
from dataclasses import replace
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_build import (
    format_invoice_customer_block,
    format_invoice_regiva_reference,
    receipt_text,
)
from tiktok_shopify_reconcile.receipts import (
    InvoiceCustomerForm,
    accountant_zip_filename,
    allocate_invoice_number,
    build_accountant_zip,
    create_invoice_pdf_for_receipt,
    default_export_months,
    fetch_accountant_zip_entries,
    fetch_invoice_modal_context,
    fetch_receipt_order_rows,
    format_invoice_progressivo,
    invoice_pdf_has_regiva_reference,
    load_invoice_document,
    parse_export_months,
    peek_next_invoice_number,
    refresh_invoice_pdf_if_stale,
    resolve_invoice_pdf_path,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import app


def _seed_order_and_receipt(conn: sqlite3.Connection, *, order_y: str = "2026-03-15") -> int:
    ensure_shopify_table(conn)
    ensure_extended_schema(conn)
    conn.execute(
        """
        INSERT INTO shopify_orders (
          shopify_order_id, order_name, order_label, customer_name, total_sales,
          imported_at, order_date, payment_method,
          billing_company, billing_address1, billing_city, billing_zip, billing_province,
          billing_country
        ) VALUES (
          9001, '#9001', '#9001', 'Mario Rossi', 122.0,
          '2026-03-15T00:00:00+00:00', ?, 'PayPal',
          'Acme Srl', 'Via Roma 10', 'Roma', '00143', 'RM', 'IT'
        )
        """,
        (order_y,),
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shopify_order_line_items (
          shopify_order_id INTEGER, line_index INTEGER,
          lineitem_quantity TEXT, lineitem_name TEXT, lineitem_price TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO shopify_order_line_items VALUES (9001, 0, '1', 'Prodotto', '122.00')"
    )
    conn.execute(
        """
        INSERT INTO receipts (
          shopify_order_id, order_name, regiva_year, regiva_number,
          customer_name, total_net, total_vat, total_gross, pdf_relpath, created_at
        ) VALUES (9001, '#9001', 2026, 42, 'Mario Rossi', 100.0, 22.0, 122.0,
                  'ricevute/2026/REGIVA-42-9001.pdf', '2026-03-15T00:00:00+00:00')
        """
    )
    conn.commit()
    row = conn.execute("SELECT id FROM receipts WHERE shopify_order_id = 9001").fetchone()
    return int(row[0])


def _seed_second_receipt_only(conn: sqlite3.Connection) -> int:
    conn.execute(
        """
        INSERT INTO shopify_orders (
          shopify_order_id, order_name, order_label, customer_name, total_sales,
          imported_at, order_date, payment_method,
          billing_company, billing_address1, billing_city, billing_zip, billing_province,
          billing_country
        ) VALUES (
          9002, '#9002', '#9002', 'Luigi Verdi', 50.0,
          '2026-04-01T00:00:00+00:00', '2026-04-01', 'PayPal',
          NULL, 'Via Milano 2', 'Roma', '00100', 'RM', 'IT'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO receipts (
          shopify_order_id, order_name, regiva_year, regiva_number,
          customer_name, total_net, total_vat, total_gross, pdf_relpath, created_at
        ) VALUES (9002, '#9002', 2026, 43, 'Luigi Verdi', 40.98, 9.02, 50.0,
                  'ricevute/2026/REGIVA-43-9002.pdf', '2026-04-01T00:00:00+00:00')
        """
    )
    conn.commit()
    row = conn.execute("SELECT id FROM receipts WHERE shopify_order_id = 9002").fetchone()
    return int(row[0])


def _write_dummy_pdf(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 dummy\n")


def _pdf_text(path: Path) -> str:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        return "".join(page.extract_text() or "" for page in pdf.pages)


class TestReceiptInvoice(unittest.TestCase):
    def test_format_invoice_customer_block_locality(self):
        lines = format_invoice_customer_block(
            company_name="Acme Srl",
            street="Via Roma 10",
            city="Roma",
            cap="00143",
            province="RM",
        )
        self.assertEqual(lines[0], "Acme Srl")
        self.assertEqual(lines[1], "Via Roma 10")
        self.assertEqual(lines[2], "00143 Roma RM")

    def test_receipt_text_invoice_labels_it(self):
        text = receipt_text("it", document_kind="invoice")
        self.assertEqual(text.meta_receipt, "Fattura :")
        self.assertEqual(text.party_billed_to, "Fattura a:")

    def test_format_invoice_progressivo(self):
        self.assertEqual(format_invoice_progressivo(2026, 1), "2026/0001")
        self.assertEqual(format_invoice_progressivo(2026, 42), "2026/0042")

    def test_fetch_invoice_modal_context(self):
        conn = sqlite3.connect(":memory:")
        rid = _seed_order_and_receipt(conn)
        ctx = fetch_invoice_modal_context(conn, rid)
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(ctx.regiva_number, 42)
        self.assertEqual(ctx.invoice_display, "2026/0001")
        self.assertEqual(ctx.order_date_display, "15/03/2026")
        self.assertEqual(ctx.company_name, "Acme Srl")
        self.assertEqual(ctx.cap, "00143")
        self.assertEqual(ctx.province, "RM")
        self.assertTrue(ctx.uses_detailed_format)
        conn.close()

    def test_invoice_sequence_independent_of_regiva(self):
        conn = sqlite3.connect(":memory:")
        rid = _seed_order_and_receipt(conn)
        self.assertEqual(peek_next_invoice_number(conn, 2026), 1)
        y, n = allocate_invoice_number(conn, rid, 2026)
        self.assertEqual((y, n), (2026, 1))
        y2, n2 = allocate_invoice_number(conn, rid, 2026)
        self.assertEqual((y2, n2), (2026, 1))
        conn.close()

    def test_load_invoice_document_overrides_customer(self):
        conn = sqlite3.connect(":memory:")
        rid = _seed_order_and_receipt(conn)
        form = InvoiceCustomerForm(
            company_name="Beta SpA",
            street="Corso Italia 1",
            city="Milano",
            cap="20100",
            vat_number="IT12345678901",
            province="MI",
            pec="fatture@pec.it",
            codice_univoco="ABCDEFG",
        )
        doc = load_invoice_document(
            conn, rid, form, invoice_year=2026, invoice_number=7
        )
        self.assertEqual(doc.document_kind, "invoice")
        self.assertEqual(doc.document_number_display, "2026/0007")
        self.assertEqual(doc.customer_vat, "IT12345678901")
        self.assertEqual(doc.customer_pec, "fatture@pec.it")
        self.assertEqual(doc.customer_codice_univoco, "ABCDEFG")
        self.assertIn("20100 Milano MI", doc.customer_lines[-1])
        conn.close()

    def test_create_invoice_pdf(self):
        conn = sqlite3.connect(":memory:")
        rid = _seed_order_and_receipt(conn)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            form = InvoiceCustomerForm(
                company_name="Beta SpA",
                street="Corso Italia 1",
                city="Milano",
                cap="20100",
                vat_number="IT12345678901",
                province="MI",
                pec="fatture@pec.it",
                codice_univoco="ABCDEFG",
            )
            result = create_invoice_pdf_for_receipt(
                conn, rid, form, data_dir=data_dir
            )
            self.assertTrue(result.pdf_path.is_file())
            self.assertEqual(result.invoice_display, "2026/0001")
            self.assertIn("FATTURA-2026-0001", result.pdf_path.name)
            raw = result.pdf_path.read_bytes()
            self.assertTrue(raw.startswith(b"%PDF"))
            row = conn.execute(
                "SELECT invoice_year, invoice_number FROM receipts WHERE id = ?",
                (rid,),
            ).fetchone()
            self.assertEqual(tuple(row), (2026, 1))
        conn.close()

    def test_create_invoice_requires_vat(self):
        conn = sqlite3.connect(":memory:")
        rid = _seed_order_and_receipt(conn)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                create_invoice_pdf_for_receipt(
                    conn,
                    rid,
                    InvoiceCustomerForm(
                        company_name="Beta SpA",
                        street="",
                        city="",
                        cap="",
                        vat_number="",
                    ),
                    data_dir=Path(tmp),
                )
        conn.close()

    def test_resolve_invoice_pdf_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            rid = _seed_order_and_receipt(conn)
            form = InvoiceCustomerForm(
                company_name="Beta SpA",
                street="Corso Italia 1",
                city="Milano",
                cap="20100",
                vat_number="IT12345678901",
                province="MI",
            )
            create_invoice_pdf_for_receipt(conn, rid, form, data_dir=Path(tmp))
            conn.close()
            path = resolve_invoice_pdf_path(db, rid, data_dir=Path(tmp))
            self.assertTrue(path.is_file())
            self.assertIn("FATTURA-2026-0001", path.name)

    def test_receipts_page_shows_invoice_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            rid = _seed_order_and_receipt(conn)
            form = InvoiceCustomerForm(
                company_name="Beta SpA",
                street="Corso Italia 1",
                city="Milano",
                cap="20100",
                vat_number="IT12345678901",
                province="MI",
            )
            create_invoice_pdf_for_receipt(conn, rid, form, data_dir=Path(tmp))
            conn.close()
            old = os.environ.get("TSR_DB")
            os.environ["TSR_DB"] = str(db)
            try:
                client = TestClient(app)
                resp = client.get("/receipts?from_date=2026-01-01&to_date=2026-12-31")
                self.assertEqual(resp.status_code, 200)
                self.assertIn("Apri fattura 2026/0001", resp.text)
                self.assertIn(f"/receipts/{rid}/invoice-pdf", resp.text)
            finally:
                if old is None:
                    os.environ.pop("TSR_DB", None)
                else:
                    os.environ["TSR_DB"] = old

    def test_receipts_invoice_pdf_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            rid = _seed_order_and_receipt(conn)
            form = InvoiceCustomerForm(
                company_name="Beta SpA",
                street="Corso Italia 1",
                city="Milano",
                cap="20100",
                vat_number="IT12345678901",
                province="MI",
            )
            create_invoice_pdf_for_receipt(conn, rid, form, data_dir=Path(tmp))
            conn.close()
            old = os.environ.get("TSR_DB")
            os.environ["TSR_DB"] = str(db)
            try:
                client = TestClient(app)
                resp = client.get(f"/receipts/{rid}/invoice-pdf")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.headers.get("content-type"), "application/pdf")
                self.assertTrue(resp.content.startswith(b"%PDF"))
            finally:
                if old is None:
                    os.environ.pop("TSR_DB", None)
                else:
                    os.environ["TSR_DB"] = old


    def test_receipts_invoice_post_redirects_to_pdf(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            rid = _seed_order_and_receipt(conn)
            conn.close()
            old_db = os.environ.get("TSR_DB")
            old_data = os.environ.get("TSR_DATA")
            os.environ["TSR_DB"] = str(db)
            os.environ["TSR_DATA"] = str(tmp)
            try:
                client = TestClient(app)
                resp = client.post(
                    f"/receipts/{rid}/invoice",
                    data={
                        "company_name": "Beta SpA",
                        "street": "Corso Italia 1",
                        "city": "Milano",
                        "cap": "20100",
                        "vat_number": "IT12345678901",
                        "province": "MI",
                        "return_page": "1",
                        "return_page_size": "50",
                    },
                    follow_redirects=False,
                )
                self.assertEqual(resp.status_code, 303)
                self.assertEqual(
                    resp.headers.get("location"), f"/receipts/{rid}/invoice-pdf"
                )
                pdf = client.get(f"/receipts/{rid}/invoice-pdf")
                self.assertEqual(pdf.status_code, 200)
                self.assertEqual(pdf.headers.get("content-type"), "application/pdf")
                self.assertTrue(pdf.content.startswith(b"%PDF"))
            finally:
                if old_db is None:
                    os.environ.pop("TSR_DB", None)
                else:
                    os.environ["TSR_DB"] = old_db
                if old_data is None:
                    os.environ.pop("TSR_DATA", None)
                else:
                    os.environ["TSR_DATA"] = old_data

    def test_fetch_receipt_order_rows_invoice_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            rid = _seed_order_and_receipt(conn)
            form = InvoiceCustomerForm(
                company_name="Beta SpA",
                street="Corso Italia 1",
                city="Milano",
                cap="20100",
                vat_number="IT12345678901",
                province="MI",
            )
            create_invoice_pdf_for_receipt(conn, rid, form, data_dir=Path(tmp))
            conn.close()
            rows, _, _ = fetch_receipt_order_rows(
                db,
                from_date="2026-01-01",
                to_date="2026-12-31",
                order_search=None,
                only_missing=False,
                limit=50,
                offset=0,
            )
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row.receipt_id, rid)
            self.assertIsNotNone(row.invoice_pdf_relpath)
            self.assertEqual(row.invoice_display, "2026/0001")

    def test_invoice_pdf_contains_regiva_reference(self):
        conn = sqlite3.connect(":memory:")
        rid = _seed_order_and_receipt(conn)
        form = InvoiceCustomerForm(
            company_name="Beta SpA",
            street="Corso Italia 1",
            city="Milano",
            cap="20100",
            vat_number="IT12345678901",
            province="MI",
        )
        doc = load_invoice_document(
            conn, rid, form, invoice_year=2026, invoice_number=1
        )
        self.assertEqual(doc.document_kind, "invoice")
        self.assertEqual(doc.regiva_number, 42)
        self.assertEqual(doc.regiva_year, 2026)
        self.assertEqual(format_invoice_regiva_reference(42, 2026), "42/2026")
        with tempfile.TemporaryDirectory() as tmp:
            result = create_invoice_pdf_for_receipt(
                conn, rid, form, data_dir=Path(tmp)
            )
            self.assertTrue(result.pdf_path.is_file())
            self.assertEqual(result.invoice_display, "2026/0001")
            text = _pdf_text(result.pdf_path)
            self.assertTrue(invoice_pdf_has_regiva_reference(result.pdf_path))
            self.assertIn("Rif. ricevuta", text)
            self.assertIn("2026/0001", text)
        conn.close()

    def test_refresh_stale_invoice_pdf_adds_regiva_reference(self):
        conn = sqlite3.connect(":memory:")
        rid = _seed_order_and_receipt(conn)
        form = InvoiceCustomerForm(
            company_name="Beta SpA",
            street="Corso Italia 1",
            city="Milano",
            cap="20100",
            vat_number="IT12345678901",
            province="MI",
            codice_univoco="ABCDEFG",
        )
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            result = create_invoice_pdf_for_receipt(
                conn, rid, form, data_dir=data_dir
            )
            self.assertTrue(invoice_pdf_has_regiva_reference(result.pdf_path))

            stale = load_invoice_document(
                conn, rid, form, invoice_year=2026, invoice_number=1
            )
            stale_doc = replace(stale, document_kind="receipt")
            from tiktok_shopify_reconcile.receipt_pdf import write_receipt_pdf_2026

            write_receipt_pdf_2026(result.pdf_path, stale_doc)
            self.assertFalse(invoice_pdf_has_regiva_reference(result.pdf_path))

            refreshed = refresh_invoice_pdf_if_stale(conn, rid, data_dir)
            self.assertEqual(refreshed, result.pdf_path)
            self.assertTrue(invoice_pdf_has_regiva_reference(refreshed))
            text = _pdf_text(refreshed)
            self.assertIn("Rif. ricevuta", text)
            self.assertIn("2026/0001", text)
        conn.close()

    def test_accountant_zip_filename_uses_filter_year(self):
        self.assertEqual(
            accountant_zip_filename(from_date="2026-01-01", to_date=None),
            "documenti-2026.zip",
        )
        self.assertEqual(
            accountant_zip_filename(from_date=None, to_date=None, export_year=2026),
            "documenti-2026.zip",
        )
        self.assertEqual(accountant_zip_filename(from_date=None, to_date=None), "documenti.zip")

    def test_parse_export_months(self):
        self.assertEqual(parse_export_months("1,3,5"), [1, 3, 5])
        self.assertEqual(parse_export_months("1", "3", "13,0"), [1, 3])
        self.assertEqual(default_export_months(from_date="2026-02-01", to_date="2026-04-30", year=2026), [2, 3, 4])
        self.assertEqual(default_export_months(from_date="2026-02-01", to_date="2026-04-30", year=2025), list(range(1, 13)))

    def test_accountant_zip_filters_selected_months(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db = data_dir / "reconcile.db"
            conn = sqlite3.connect(db)
            _seed_order_and_receipt(conn)
            _seed_second_receipt_only(conn)
            _write_dummy_pdf(data_dir / "ricevute/2026/REGIVA-42-9001.pdf")
            _write_dummy_pdf(data_dir / "ricevute/2026/REGIVA-43-9002.pdf")
            conn.close()

            entries = fetch_accountant_zip_entries(
                db,
                from_date=None,
                to_date=None,
                order_search=None,
                data_dir=data_dir,
                export_year=2026,
                export_months=[3],
            )
            self.assertEqual(len(entries), 1)
            self.assertIn("REGIVA-42", entries[0].arcname)

            zip_bytes, filename, count = build_accountant_zip(
                db,
                from_date=None,
                to_date=None,
                order_search=None,
                data_dir=data_dir,
                export_year=2026,
                export_months=[4],
            )
            self.assertEqual(filename, "documenti-2026.zip")
            self.assertEqual(count, 1)
            with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
                names = zf.namelist()
            self.assertEqual(names, ["REGIVA-43-9002.pdf"])

    def test_accountant_zip_prefers_invoice_over_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db = data_dir / "reconcile.db"
            conn = sqlite3.connect(db)
            rid1 = _seed_order_and_receipt(conn)
            rid2 = _seed_second_receipt_only(conn)
            _write_dummy_pdf(data_dir / "ricevute/2026/REGIVA-42-9001.pdf")
            _write_dummy_pdf(data_dir / "ricevute/2026/REGIVA-43-9002.pdf")
            form = InvoiceCustomerForm(
                company_name="Beta SpA",
                street="Corso Italia 1",
                city="Milano",
                cap="20100",
                vat_number="IT12345678901",
                province="MI",
            )
            inv = create_invoice_pdf_for_receipt(conn, rid1, form, data_dir=data_dir)
            conn.close()

            entries = fetch_accountant_zip_entries(
                db,
                from_date="2026-01-01",
                to_date="2026-12-31",
                order_search=None,
                data_dir=data_dir,
            )
            self.assertEqual(len(entries), 2)
            by_id = {e.receipt_id: e for e in entries}
            self.assertEqual(by_id[rid1].kind, "invoice")
            self.assertEqual(by_id[rid1].arcname, inv.pdf_path.name)
            self.assertEqual(by_id[rid2].kind, "receipt")
            self.assertIn("REGIVA-43", by_id[rid2].arcname)

            zip_bytes, filename, count = build_accountant_zip(
                db,
                from_date="2026-01-01",
                to_date="2026-12-31",
                order_search=None,
                data_dir=data_dir,
            )
            self.assertEqual(filename, "documenti-2026.zip")
            self.assertEqual(count, 2)
            with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
                names = set(zf.namelist())
            self.assertEqual(len(names), 2)
            self.assertIn(inv.pdf_path.name, names)
            self.assertIn("REGIVA-43-9002.pdf", names)
            self.assertTrue(all(n.startswith("FATTURA-") or n.startswith("REGIVA-") for n in names))

    def test_receipts_export_zip_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db = data_dir / "reconcile.db"
            conn = sqlite3.connect(db)
            rid = _seed_order_and_receipt(conn)
            _seed_second_receipt_only(conn)
            _write_dummy_pdf(data_dir / "ricevute/2026/REGIVA-42-9001.pdf")
            _write_dummy_pdf(data_dir / "ricevute/2026/REGIVA-43-9002.pdf")
            conn.close()
            old_db = os.environ.get("TSR_DB")
            old_data = os.environ.get("TSR_DATA")
            os.environ["TSR_DB"] = str(db)
            os.environ["TSR_DATA"] = str(data_dir)
            try:
                client = TestClient(app)
                resp = client.get(
                    "/receipts/export-zip?from_date=2026-01-01&to_date=2026-12-31&nocookie=1"
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.headers.get("content-type"), "application/zip")
                self.assertIn("documenti-2026.zip", resp.headers.get("content-disposition", ""))
                with zipfile.ZipFile(BytesIO(resp.content)) as zf:
                    self.assertIn("REGIVA-42-9001.pdf", zf.namelist())

                resp_months = client.get(
                    "/receipts/export-zip?year=2026&months=4&nocookie=1"
                )
                self.assertEqual(resp_months.status_code, 200)
                with zipfile.ZipFile(BytesIO(resp_months.content)) as zf:
                    names = zf.namelist()
                self.assertEqual(names, ["REGIVA-43-9002.pdf"])
            finally:
                if old_db is None:
                    os.environ.pop("TSR_DB", None)
                else:
                    os.environ["TSR_DB"] = old_db
                if old_data is None:
                    os.environ.pop("TSR_DATA", None)
                else:
                    os.environ["TSR_DATA"] = old_data

    def test_receipts_export_zip_modal_fragment(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            _seed_order_and_receipt(conn)
            conn.close()
            old = os.environ.get("TSR_DB")
            os.environ["TSR_DB"] = str(db)
            try:
                client = TestClient(app)
                resp = client.get(
                    "/receipts/export-zip-modal?from_date=2026-03-01&to_date=2026-03-31"
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("ZIP commercialista", resp.text)
                self.assertIn('name="year"', resp.text)
                self.assertIn('value="3"', resp.text)
                self.assertIn('action="/receipts/export-zip"', resp.text)
            finally:
                if old is None:
                    os.environ.pop("TSR_DB", None)
                else:
                    os.environ["TSR_DB"] = old

    def test_receipts_page_shows_zip_export_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            _seed_order_and_receipt(conn)
            conn.close()
            old = os.environ.get("TSR_DB")
            os.environ["TSR_DB"] = str(db)
            try:
                client = TestClient(app)
                resp = client.get("/receipts?from_date=2026-01-01&to_date=2026-12-31")
                self.assertEqual(resp.status_code, 200)
                self.assertIn("Prepara ZIP commercialista", resp.text)
                self.assertIn("js-receipt-export-zip-modal", resp.text)
                self.assertIn("receipt-export-zip-modal", resp.text)
            finally:
                if old is None:
                    os.environ.pop("TSR_DB", None)
                else:
                    os.environ["TSR_DB"] = old


if __name__ == "__main__":
    unittest.main()
