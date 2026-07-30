"""Test note PN per accrediti Google Ireland (YouTube ads)."""

from __future__ import annotations

import sqlite3
import unittest

from tiktok_shopify_reconcile.google_bank_pn import run_google_bank_pn_notes
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestGoogleBankPn(unittest.TestCase):
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        return conn

    def _insert_bank(
        self,
        conn: sqlite3.Connection,
        *,
        bank_id: int,
        booking_date: str,
        credit: float,
        description: str = "BONIFICO DALL'ESTERO GOOGLE IRELAND LIMITED DA CIT",
        reg_iva: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO bank_transactions (
              id, booking_date, value_date, description, credit, debit,
              reg_iva, imported_at, row_hash
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, 'x', ?)
            """,
            (
                bank_id,
                booking_date,
                booking_date,
                description,
                credit,
                reg_iva,
                f"bhash{bank_id}",
            ),
        )

    def test_creates_pn_note_and_reg_pn(self) -> None:
        conn = self._conn()
        self._insert_bank(
            conn, bank_id=899, booking_date="2026-06-23", credit=112.25
        )
        conn.commit()
        s = run_google_bank_pn_notes(conn)
        self.assertEqual(s.google_credits_total, 1)
        self.assertEqual(s.pn_notes_created, 1)
        reg, ref, note = conn.execute(
            "SELECT reg_iva, reconcile_ref, report_note FROM bank_transactions WHERE id=899"
        ).fetchone()
        self.assertTrue(str(reg).isdigit())
        self.assertTrue(str(ref).startswith("YT:"))
        note_id = int(str(ref).split(":", 1)[1])
        self.assertEqual(note, f"Nota PN {reg}")
        pn = conn.execute(
            "SELECT note_date, amount, reg_pn, notes FROM pn_notes WHERE id = ?",
            (note_id,),
        ).fetchone()
        self.assertEqual(pn[0], "2026-06-23")
        self.assertEqual(float(pn[1]), 112.25)
        self.assertEqual(pn[2], reg)
        self.assertIn("YouTube", pn[3])
        conn.close()

    def test_skips_when_reg_pn_already_set(self) -> None:
        conn = self._conn()
        self._insert_bank(
            conn,
            bank_id=205,
            booking_date="2025-01-22",
            credit=111.45,
            reg_iva="34",
        )
        conn.commit()
        s = run_google_bank_pn_notes(conn)
        self.assertEqual(s.pn_notes_created, 0)
        self.assertEqual(s.already_had_reg_pn, 1)
        self.assertEqual(
            conn.execute(
                "SELECT reg_iva FROM bank_transactions WHERE id=205"
            ).fetchone()[0],
            "34",
        )
        conn.close()

    def test_ignores_non_google_credits(self) -> None:
        conn = self._conn()
        self._insert_bank(
            conn,
            bank_id=1,
            booking_date="2026-01-01",
            credit=50.0,
            description="BONIFICO DA CLAUDIA CUZZI DA BPM",
        )
        conn.commit()
        s = run_google_bank_pn_notes(conn)
        self.assertEqual(s.google_credits_total, 0)
        self.assertEqual(s.pn_notes_created, 0)
        conn.close()


if __name__ == "__main__":
    unittest.main()
