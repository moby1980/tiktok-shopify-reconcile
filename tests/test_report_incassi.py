"""Tests for report incassi enrichment helpers."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.database import ensure_shopify_payout_transactions_table
from tiktok_shopify_reconcile.report_incassi import (
    apply_report_incassi_fields,
    fee_eur_bank,
    fee_eur_card,
    fee_eur_paypal,
    generate_missing_receipts_for_orders,
    infer_payment_provider,
    join_plain_regiva_display,
    missing_receipt_hint_text,
    missing_receipt_order_ids_from_report_rows,
    normalize_report_channel,
    note_for_report_row,
    ordini_senza_ricevuta_text,
    report_incassi_csv,
    regiva_for_report_row,
    save_report_note,
    truncate_note_preview,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import _report_incassi_enrich_rows, app


class TestReportIncassiHelpers(unittest.TestCase):
    def test_join_plain_regiva_display(self) -> None:
        self.assertEqual(join_plain_regiva_display("S10|T20"), "10+20")
        self.assertEqual(join_plain_regiva_display("P7", "S7|227"), "7+227")
        self.assertEqual(join_plain_regiva_display(""), "")

    def test_regiva_ignores_stored_reg_pn(self) -> None:
        """reg_iva su estratto è reg PN; report mostra solo REGIVA ricevute da suggest."""
        self.assertEqual(
            regiva_for_report_row(reg_iva="469", reg_iva_suggested="S220"),
            "220",
        )
        self.assertEqual(
            regiva_for_report_row(reg_iva="S10", reg_iva_suggested="S99"),
            "99",
        )
        self.assertEqual(regiva_for_report_row(reg_iva="469", reg_iva_suggested=""), "")
        self.assertEqual(
            regiva_for_report_row(reg_iva="", reg_iva_suggested="T186|S227"),
            "186+227",
        )

    def test_apply_report_incassi_regiva_from_suggest_not_reg_pn(self) -> None:
        row: dict[str, object] = {
            "reconcile_ref": "SH:123",
            "description": "BONIFICO DA MARTINA DI CLEMENTE",
            "reg_iva": "469",
            "reg_iva_suggested": "S220",
            "shopify_order_links": [(123, "#220")],
        }
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / "t.db")
            try:
                apply_report_incassi_fields(conn, row, channel="bank")
            finally:
                conn.close()
        self.assertEqual(row["regiva_suggest"], "220")
        self.assertEqual(row["provider"], "Bonifico")

    def test_ordini_senza_ricevuta_when_no_regiva_suggest(self) -> None:
        row: dict[str, object] = {
            "reconcile_ref": "SP:135469138256",
            "description": "Shopify payout",
            "reg_iva": "",
            "reg_iva_suggested": "",
            "shopify_order_links": [(7760497017168, "#2259"), (7784353005904, "#2265")],
        }
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / "t.db")
            try:
                apply_report_incassi_fields(conn, row, channel="bank")
            finally:
                conn.close()
        self.assertEqual(row["regiva_suggest"], "")
        self.assertEqual(row["ordini_senza_ricevuta"], "#2259|#2265")
        self.assertEqual(row["missing_receipt_hint"], "Ricevuta mancante: #2259|#2265")
        self.assertEqual(row["note"], "Ricevuta mancante: #2259|#2265")

    def test_ordini_senza_ricevuta_empty_when_regiva_present(self) -> None:
        row: dict[str, object] = {
            "reconcile_ref": "SH:123",
            "reg_iva_suggested": "S220",
            "shopify_order_links": [(123, "#220")],
        }
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / "t.db")
            try:
                apply_report_incassi_fields(conn, row, channel="bank")
            finally:
                conn.close()
        self.assertEqual(row["regiva_suggest"], "220")
        self.assertEqual(row["ordini_senza_ricevuta"], "")

    def test_missing_receipt_hint_helpers(self) -> None:
        self.assertEqual(missing_receipt_hint_text(""), "")
        self.assertEqual(
            missing_receipt_hint_text("#2259|#2265"),
            "Ricevuta mancante: #2259|#2265",
        )
        row = {"shopify_order_links": [(1, "#2259")]}
        self.assertEqual(
            ordini_senza_ricevuta_text(row, regiva_suggest=""),
            "#2259",
        )
        self.assertEqual(
            ordini_senza_ricevuta_text(row, regiva_suggest="393"),
            "",
        )

    def test_infer_payment_provider(self) -> None:
        self.assertEqual(
            infer_payment_provider(reconcile_ref="TT:123", description="accredito"),
            "TikTok",
        )
        self.assertEqual(
            infer_payment_provider(reconcile_ref="SP:999", description=""),
            "Shopify Payments",
        )
        self.assertEqual(
            infer_payment_provider(reconcile_ref="", description="BONIFICO STRIPE TECH"),
            "Stripe",
        )
        self.assertEqual(infer_payment_provider(channel="paypal"), "PayPal")
        self.assertEqual(infer_payment_provider(channel="card"), "Carta")

    def test_fee_eur_sources(self) -> None:
        self.assertEqual(fee_eur_paypal(-1.23), 1.23)
        self.assertEqual(fee_eur_card(0.45), 0.45)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_payout_transactions_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_payout_transactions (
                      balance_transaction_id, row_hash, imported_at,
                      shopify_payout_id, fee_amount, net_amount
                    ) VALUES ('bt1', 'h', 'x', 'p1', -2.5, 97.5)
                    """
                )
                conn.commit()
                self.assertEqual(
                    fee_eur_bank(
                        conn,
                        tiktok_fee_amount=None,
                        reconcile_ref="SP:p1",
                        shopify_payout_ids=None,
                    ),
                    2.5,
                )
                self.assertEqual(
                    fee_eur_bank(
                        conn,
                        tiktok_fee_amount=3.14,
                        reconcile_ref="TT:1",
                        shopify_payout_ids=None,
                    ),
                    3.14,
                )
            finally:
                conn.close()

    def test_note_for_report_row(self) -> None:
        self.assertEqual(note_for_report_row(match_warning="importo diverso"), "importo diverso")
        self.assertEqual(note_for_report_row(report_note="per commercialista"), "per commercialista")
        self.assertEqual(
            note_for_report_row(match_warning="importo diverso", report_note="verificato"),
            "importo diverso; verificato",
        )
        self.assertEqual(
            note_for_report_row(missing_receipt_hint="Ricevuta mancante: #2259"),
            "Ricevuta mancante: #2259",
        )
        self.assertEqual(
            note_for_report_row(
                missing_receipt_hint="Ricevuta mancante: #2259",
                report_note="verificato",
            ),
            "Ricevuta mancante: #2259; verificato",
        )
        self.assertEqual(truncate_note_preview("short"), "short")
        self.assertTrue(truncate_note_preview("x" * 50).endswith("…"))

    def test_apply_report_incassi_fields(self) -> None:
        row: dict[str, object] = {
            "reconcile_ref": "TT:1",
            "description": "TikTok payout",
            "reg_iva": "",
            "reg_iva_suggested": "T42",
            "match_warning": "importo diverso",
            "tiktok_fee_amount": 1.5,
            "shopify_order_links": [(1, "#100")],
        }
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / "t.db")
            try:
                apply_report_incassi_fields(conn, row, channel="bank")
            finally:
                conn.close()
        self.assertEqual(row["provider"], "TikTok")
        self.assertEqual(row["regiva_suggest"], "42")
        self.assertEqual(row["fee_eur"], 1.5)
        self.assertEqual(row["note"], "importo diverso")
        self.assertEqual(row["ordini"], "#100")

    def test_apply_report_incassi_fields_with_report_note(self) -> None:
        row: dict[str, object] = {
            "reconcile_ref": "TT:1",
            "description": "TikTok payout",
            "reg_iva": "",
            "reg_iva_suggested": "T42",
            "match_warning": "importo diverso",
            "report_note": "ok commercialista",
            "tiktok_fee_amount": 1.5,
            "shopify_order_links": [(1, "#100")],
        }
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / "t.db")
            try:
                apply_report_incassi_fields(conn, row, channel="bank")
            finally:
                conn.close()
        self.assertEqual(row["note"], "importo diverso; ok commercialista")
        self.assertEqual(row["report_note"], "ok commercialista")

    def test_csv_export(self) -> None:
        csv_text = report_incassi_csv(
            [
                {
                    "progressivo": 1,
                    "provider": "TikTok",
                    "regiva_suggest": "10+20",
                    "ordini_senza_ricevuta": "#2259",
                    "fee_eur": 1.0,
                    "note": "",
                }
            ],
            "bank",
        )
        self.assertIn("REGIVA suggest", csv_text)
        self.assertIn("Fee prevista", csv_text)
        self.assertIn("ordini senza ricevuta", csv_text)
        self.assertIn("10+20", csv_text)
        self.assertIn("#2259", csv_text)

    def test_normalize_report_channel(self) -> None:
        self.assertEqual(normalize_report_channel("paypal"), "paypal")
        self.assertEqual(normalize_report_channel("invalid"), "bank")

    def test_missing_receipt_order_ids_from_report_rows(self) -> None:
        rows: list[dict[str, object]] = [
            {
                "ordini_senza_ricevuta": "#2259|#2265",
                "shopify_order_links": [(7760497017168, "#2259"), (7784353005904, "#2265")],
            },
            {
                "ordini_senza_ricevuta": "#2265",
                "shopify_order_links": [(7784353005904, "#2265")],
            },
            {
                "ordini_senza_ricevuta": "",
                "shopify_order_links": [(999, "#999")],
            },
        ]
        self.assertEqual(
            missing_receipt_order_ids_from_report_rows(rows),
            [7760497017168, 7784353005904],
        )


class TestReportIncassiWeb(unittest.TestCase):
    def _seed_bank_row(
        self,
        db: Path,
        *,
        report_note: str = "",
        booking_date: str = "2026-03-01",
        description: str = "Accredito TikTok",
    ) -> int:
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            cur = conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, value_date, statement_period,
                  description, debit, credit, imported_at, reconcile_ref, report_note
                ) VALUES (
                  ?, ?, ?, '2026-03',
                  ?, NULL, 50.0, 'x', 'TT:999', ?
                )
                """,
                (
                    f"h-{booking_date}-{description}",
                    booking_date,
                    booking_date,
                    description,
                    report_note or None,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    def _seed_bank_row_with_regiva_suggest(self, db: Path) -> int:
        from tiktok_shopify_reconcile.database import (
            ensure_shopify_payout_transactions_table,
            ensure_shopify_table,
        )

        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            ensure_shopify_payout_transactions_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date, imported_at
                ) VALUES (7760497017168, '#2259', '#2259', '2025-12-24', 'x')
                """
            )
            conn.execute(
                """
                INSERT INTO receipt_regiva_index (
                  regiva_year, regiva_number, order_label, shopify_order_id,
                  payment_prefix, imported_at
                ) VALUES (2025, 393, '#2259', 7760497017168, 'S', 'x')
                """
            )
            conn.execute(
                """
                INSERT INTO shopify_payout_transactions (
                  balance_transaction_id, row_hash, imported_at, shopify_payout_id,
                  shopify_order_id, order_name, net_amount
                ) VALUES ('tx2259', 'h', 'x', '135469138256', '7760497017168', '#2259', 50.0)
                """
            )
            cur = conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, credit, reconcile_ref, shopify_payout_ids, imported_at
                ) VALUES ('bh2259', '2026-01-06', 50.0, 'SP:135469138256', '135469138256', 'x')
                """
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    def test_report_incassi_enrich_populates_regiva_suggest(self) -> None:
        """REGIVA suggest must be filled via regiva index (not skipped with match_validation)."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row_with_regiva_suggest(db)
            rows: list[dict[str, object]] = [
                {
                    "progressivo": 1,
                    "id": 1,
                    "credit": 50.0,
                    "reconcile_ref": "SP:135469138256",
                    "shopify_payout_ids": "135469138256",
                    "shopify_order_labels": None,
                    "order_label": None,
                    "reg_iva": "469",
                    "reg_iva_suggested": "",
                    "shopify_order_links": [],
                }
            ]
            _report_incassi_enrich_rows(db, rows, channel="bank", work_year=2026)
            self.assertEqual(rows[0]["reg_iva_suggested"], "S393")
            self.assertEqual(rows[0]["regiva_suggest"], "393")
            self.assertEqual(rows[0]["ordini_senza_ricevuta"], "")

    def test_report_incassi_shows_regiva_suggest_on_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row_with_regiva_suggest(db)
            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get(
                "/report/incassi?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-12-31"
            )
            self.assertEqual(resp.status_code, 200, resp.text[:500])
            self.assertIn("REGIVA suggest", resp.text)
            self.assertIn("393", resp.text)
            # Colonna Reg PN (+ PN) distinta da REGIVA suggest.
            self.assertIn("Reg PN", resp.text)
            self.assertIn("js-pn-note-create-from-statement", resp.text)
            self.assertIn("+ PN", resp.text)

            csv_resp = client.get(
                "/report/incassi/export.csv?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-12-31"
            )
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("REGIVA suggest", csv_resp.text)
            self.assertIn("393", csv_resp.text)
            self.assertIn("Reg PN", csv_resp.text)

    def test_report_incassi_shows_ordini_senza_ricevuta(self) -> None:
        from tiktok_shopify_reconcile.database import (
            ensure_shopify_payout_transactions_table,
            ensure_shopify_table,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                ensure_shopify_payout_transactions_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                      shopify_order_id, order_name, order_label, order_date, imported_at
                    ) VALUES (7784353005904, '#2267', '#2267', '2025-12-31', 'x')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO shopify_payout_transactions (
                      balance_transaction_id, row_hash, imported_at, shopify_payout_id,
                      shopify_order_id, order_name, net_amount
                    ) VALUES ('tx2267', 'h2', 'x', '999888777', '7784353005904', '#2267', 30.0)
                    """
                )
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, booking_date, credit, reconcile_ref, shopify_payout_ids, imported_at
                    ) VALUES ('bh2267', '2026-01-10', 30.0, 'SP:999888777', '999888777', 'x')
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get(
                "/report/incassi?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-12-31"
            )
            self.assertEqual(resp.status_code, 200, resp.text[:500])
            self.assertIn("ordini senza ricevuta", resp.text)
            self.assertIn("#2267", resp.text)
            # Hint «Ricevuta mancante» era nella colonna note (rimossa); resta la colonna dedicata.

    def test_report_incassi_generate_missing_receipts_cross_year(self) -> None:
        """Ordine dic 2025 in incasso gen 2026 → ricevuta in ricevute/2025/."""
        from tiktok_shopify_reconcile.database import (
            ensure_shopify_payout_transactions_table,
            ensure_shopify_table,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                ensure_shopify_payout_transactions_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                      shopify_order_id, order_name, order_label, order_date,
                      customer_name, total_sales, imported_at
                    ) VALUES (7784353005904, '#2267', '#2267', '2025-12-31', 'Cliente X', 30.0, 'x')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO shopify_payout_transactions (
                      balance_transaction_id, row_hash, imported_at, shopify_payout_id,
                      shopify_order_id, order_name, net_amount
                    ) VALUES ('tx2267', 'h2', 'x', '999888777', '7784353005904', '#2267', 30.0)
                    """
                )
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, booking_date, credit, reconcile_ref, shopify_payout_ids, imported_at
                    ) VALUES ('bh2267', '2026-01-10', 30.0, 'SP:999888777', '999888777', 'x')
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)

            page = client.get(
                "/report/incassi?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-12-31"
            )
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn("Genera ricevute mancanti (1)", page.text)

            gen = client.post(
                "/report/incassi/generate-missing-receipts?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-12-31",
                follow_redirects=False,
            )
            self.assertEqual(gen.status_code, 303)
            loc = gen.headers.get("location") or ""
            self.assertIn("gmr=", loc)
            follow = client.get(loc)
            self.assertEqual(follow.status_code, 200)
            self.assertIn("1 ricevute generate", follow.text)

            pdf_dir = db.parent / "ricevute" / "2025"
            self.assertTrue(pdf_dir.is_dir(), f"missing {pdf_dir}")
            pdfs = list(pdf_dir.glob("REGIVA-*.pdf"))
            self.assertEqual(len(pdfs), 1)

            conn = sqlite3.connect(db)
            try:
                row = conn.execute(
                    """
                    SELECT regiva_year, regiva_number
                    FROM receipts WHERE shopify_order_id = 7784353005904
                    """
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row[0], 2025)
                idx = conn.execute(
                    """
                    SELECT regiva_year, regiva_number, order_label
                    FROM receipt_regiva_index WHERE shopify_order_id = 7784353005904
                    """
                ).fetchone()
                self.assertIsNotNone(idx)
                self.assertEqual(idx[0], 2025)
                self.assertEqual(idx[2], "#2267")
            finally:
                conn.close()

            after = client.get(
                "/report/incassi?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-12-31"
            )
            self.assertNotIn("Genera ricevute mancanti (1)", after.text)
            self.assertNotIn("Ricevuta mancante: #2267", after.text)

            gen2 = client.post(
                "/report/incassi/generate-missing-receipts?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-12-31",
                follow_redirects=False,
            )
            follow2 = client.get(gen2.headers.get("location") or "")
            self.assertIn("Nessun ordine senza ricevuta nel filtro corrente", follow2.text)

    def test_generate_missing_receipts_for_orders_helper(self) -> None:
        from tiktok_shopify_reconcile.database import ensure_shopify_table

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            data = Path(tmp) / "data"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                      shopify_order_id, order_name, order_label, order_date,
                      customer_name, total_sales, imported_at
                    ) VALUES (9001, '#9001', '#9001', '2025-12-15', 'A', 50.0, 'x')
                    """
                )
                conn.commit()
            finally:
                conn.close()

            rows = [
                {
                    "ordini_senza_ricevuta": "#9001",
                    "shopify_order_links": [(9001, "#9001")],
                }
            ]
            generated, skipped, errors = generate_missing_receipts_for_orders(
                db_path=db,
                report_rows=rows,
                data_dir=data,
            )
            self.assertEqual(errors, [])
            self.assertEqual(generated, 1)
            self.assertEqual(skipped, 0)
            self.assertTrue((data / "ricevute" / "2025").is_dir())

            generated2, skipped2, errors2 = generate_missing_receipts_for_orders(
                db_path=db,
                report_rows=rows,
                data_dir=data,
            )
            self.assertEqual(errors2, [])
            self.assertEqual(generated2, 0)
            self.assertEqual(skipped2, 1)

    def test_report_incassi_skips_match_validation(self) -> None:
        """Report incassi must not run per-row receipt PDF validation (slow on full year)."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row(db)
            os.environ["TSR_DB"] = str(db)
            with patch(
                "tiktok_shopify_reconcile.web.app._enrich_bank_rows_match_validation"
            ) as mock_mv:
                client = TestClient(app)
                resp = client.get("/report/incassi?canale=bank")
                self.assertEqual(resp.status_code, 200, resp.text[:500])
                mock_mv.assert_not_called()

    def test_report_incassi_page_renders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row(db)

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/report/incassi?canale=bank")
            self.assertEqual(resp.status_code, 200, resp.text[:500])
            self.assertIn("Report incassi", resp.text)
            self.assertIn("TikTok", resp.text)
            self.assertIn("Esporta CSV", resp.text)
            self.assertIn("Reg PN", resp.text)
            self.assertIn("js-pn-note-create-from-statement", resp.text)
            self.assertNotIn("js-report-incassi-note-modal", resp.text)
            self.assertIn("Resoconto corrispettivi", resp.text)
            self.assertIn("Chiusi", resp.text)
            self.assertIn("Senza incasso (aperti)", resp.text)

            csv_resp = client.get("/report/incassi/export.csv?canale=bank")
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("text/csv", csv_resp.headers.get("content-type", ""))
            self.assertIn("provider", csv_resp.text)
            self.assertIn("Reg PN", csv_resp.text)
            self.assertIn("Nota PN", csv_resp.text)
            header = csv_resp.text.split("\n", 1)[0]
            self.assertNotIn(",note", header.replace("Nota PN", ""))

    def test_report_incassi_csv_includes_pn_note_text(self) -> None:
        from tiktok_shopify_reconcile.pn_notes import create_pn_note

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, booking_date, description, credit, reg_iva, imported_at
                    ) VALUES ('h-pn', '2026-04-01', 'Bonifico X', 40.0, '77', 'x')
                    """
                )
                create_pn_note(
                    conn,
                    note_date="2026-04-01",
                    amount=40.0,
                    statement_source="bank",
                    reg_pn="77",
                    notes="cliente pagherà a settembre",
                    auto_reg_pn=False,
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            csv_resp = client.get(
                "/report/incassi/export.csv?canale=bank&apply_filter=1"
                "&from_date=2026-01-01&to_date=2026-12-31"
            )
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("Nota PN", csv_resp.text)
            self.assertIn("77", csv_resp.text)
            self.assertIn("cliente pagherà a settembre", csv_resp.text)

            page = client.get(
                "/report/incassi?canale=bank&apply_filter=1"
                "&from_date=2026-01-01&to_date=2026-12-31"
            )
            self.assertEqual(page.status_code, 200, page.text[:400])
            self.assertIn("cliente pagherà a settembre", page.text)

    def test_report_incassi_mancanti_tab_and_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            from tiktok_shopify_reconcile.database import ensure_shopify_table

            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, order_date,
                  customer_name, total_sales, financial_status, payment_method,
                  paid_at, imported_at
                ) VALUES
                  (7101, '#7101', '#7101', '2026-05-01', 'A', 55.0, 'paid',
                   'manual', '2026-05-01', 'x'),
                  (7102, '#7102', '#7102', '2026-05-02', 'B', 55.0, 'paid',
                   'paypal', '2026-05-02', 'x')
                """
            )
            conn.commit()
            conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            client.cookies.set("shopify_hub_work_year", "2026")
            page = client.get("/report/incassi?canale=mancanti")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn("Senza incasso", page.text)
            self.assertIn("Resoconto corrispettivi 2026", page.text)
            self.assertIn("Senza incasso (aperti)", page.text)
            self.assertIn("#7101", page.text)
            self.assertNotIn("#7102", page.text)
            self.assertIn("js-pn-note-create-from-order", page.text)
            self.assertIn("+ PN", page.text)

            csv_resp = client.get("/report/incassi/export.csv?canale=mancanti")
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("Nota PN", csv_resp.text)
            self.assertIn("#7101", csv_resp.text)
            self.assertNotIn("#7102", csv_resp.text)

    def test_report_incassi_defaults_to_work_year_with_cookie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row(db, booking_date="2026-03-01", description="Incasso 2026")
            self._seed_bank_row(db, booking_date="2025-03-01", description="Incasso 2025")

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            client.cookies.set("shopify_hub_work_year", "2026")

            page = client.get("/report/incassi?canale=bank")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn('value="2026-01-01"', page.text)
            self.assertIn('value="2026-12-31"', page.text)
            self.assertIn("Anno di lavoro dalla home", page.text)
            self.assertIn("Incasso 2026", page.text)
            self.assertNotIn("Incasso 2025", page.text)

            csv_resp = client.get("/report/incassi/export.csv?canale=bank")
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("Incasso 2026", csv_resp.text)
            self.assertNotIn("Incasso 2025", csv_resp.text)

    def test_report_incassi_nocookie_does_not_bypass_work_year(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row(db, booking_date="2026-03-01", description="Incasso 2026")
            self._seed_bank_row(db, booking_date="2025-03-01", description="Incasso 2025")

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            client.cookies.set("shopify_hub_work_year", "2026")

            page = client.get("/report/incassi?canale=bank&nocookie=1")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn('value="2026-01-01"', page.text)
            self.assertIn("Incasso 2026", page.text)
            self.assertNotIn("Incasso 2025", page.text)

    def test_report_incassi_mostra_tutti_shows_all_years(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row(db, booking_date="2026-03-01", description="Incasso 2026")
            self._seed_bank_row(db, booking_date="2025-03-01", description="Incasso 2025")

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            client.cookies.set("shopify_hub_work_year", "2026")

            page = client.get("/report/incassi?canale=bank&mostra_tutti=1")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn("tutti gli anni", page.text)
            self.assertIn("Incasso 2026", page.text)
            self.assertIn("Incasso 2025", page.text)

    def test_report_incassi_after_set_work_year(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            self._seed_bank_row(db)

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            set_resp = client.post(
                "/set-work-year",
                data={"year": "2026", "next_url": "/"},
                follow_redirects=False,
            )
            self.assertEqual(set_resp.status_code, 303)
            loc_home = set_resp.headers.get("location") or ""
            self.assertTrue(loc_home.startswith("/"), loc_home)

            page = client.get("/report/incassi?canale=bank")
            self.assertEqual(page.status_code, 200, page.text[:500])
            self.assertIn("Report incassi", page.text)
            self.assertIn("TikTok", page.text)
            self.assertIn('value="2026-01-01"', page.text)
            self.assertIn('value="2026-12-31"', page.text)

            from_report = client.post(
                "/set-work-year",
                data={
                    "year": "2026",
                    "next_url": "/report/incassi?canale=bank&apply_filter=1&from_date=2026-01-01&to_date=2026-03-31",
                },
                follow_redirects=False,
            )
            self.assertEqual(from_report.status_code, 303)
            loc = from_report.headers.get("location") or ""
            self.assertTrue(loc.startswith("/report/incassi?canale=bank"), loc)
            self.assertNotIn("apply_filter", loc)
            self.assertNotIn("from_date", loc)
            follow = client.get(loc)
            self.assertEqual(follow.status_code, 200)
            self.assertIn("Report incassi", follow.text)

    def test_save_report_note_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, booking_date, description, credit, imported_at
                    ) VALUES ('h', '2026-01-01', 'x', 1.0, 'x')
                    """
                )
                conn.commit()
                row_id = conn.execute("SELECT id FROM bank_transactions").fetchone()[0]
                self.assertTrue(
                    save_report_note(conn, canale="bank", row_id=row_id, report_note="  abc  ")
                )
                val = conn.execute(
                    "SELECT report_note FROM bank_transactions WHERE id = ?",
                    (row_id,),
                ).fetchone()[0]
                self.assertEqual(val, "abc")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
