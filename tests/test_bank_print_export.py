"""Test export stampa/Excel transazioni banca."""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tiktok_shopify_reconcile.pn_notes import STATEMENT_BANK, create_pn_note, update_pn_note
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import (
    _bank_print_export_rows,
    _build_bank_transactions_xlsx,
)


class TestBankPrintExport(unittest.TestCase):
    def test_note_column_from_pn_notes_and_xlsx(self) -> None:
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            note_id = create_pn_note(
                conn,
                note_date="2026-06-23",
                amount=112.25,
                statement_source=STATEMENT_BANK,
                notes="Incasso pubblicità YouTube",
            )
            update_pn_note(conn, note_id, reg_pn=str(note_id))
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  id, booking_date, value_date, description, credit, debit,
                  reg_iva, imported_at, row_hash
                ) VALUES (1, '2026-06-23', '2026-06-23',
                  'BONIFICO DALL''ESTERO GOOGLE IRELAND LIMITED DA CIT',
                  112.25, NULL, ?, 'x', 'h1')
                """,
                (str(note_id),),
            )
            conn.commit()
            conn.close()

            rows = _bank_print_export_rows(
                db, query="", from_date=None, to_date=None
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["reg_iva"], str(note_id))
            self.assertEqual(rows[0]["note_pn"], "Incasso pubblicità YouTube")
            self.assertNotIn("tiktok_payment_ids", rows[0])

            body = _build_bank_transactions_xlsx(
                rows, q="", from_date="", to_date=""
            )
            self.assertGreater(len(body), 100)
            self.assertTrue(body[:2] == b"PK")


if __name__ == "__main__":
    unittest.main()
