"""Test abbinamento PayPal→banca (importo esatto + data)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.paypal_bank_match import (
    is_paypal_bank_credit_description,
    run_paypal_bank_match,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestPaypalBankMatch(unittest.TestCase):
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        return conn

    def _insert_paypal(
        self,
        conn: sqlite3.Connection,
        *,
        pp_id: int,
        booking_date: str,
        debit: float,
        event: str = "T0400",
    ) -> None:
        conn.execute(
            """
            INSERT INTO paypal_transactions (
              id, paypal_transaction_id, row_hash, booking_date, description,
              debit, credit, transaction_event_code, is_payout_transfer, imported_at
            ) VALUES (?, ?, ?, ?, '', ?, NULL, ?, 1, 'x')
            """,
            (pp_id, f"TX{pp_id}", f"hash{pp_id}", booking_date, debit, event),
        )

    def _insert_bank(
        self,
        conn: sqlite3.Connection,
        *,
        bank_id: int,
        booking_date: str,
        credit: float,
        description: str = "BONIFICO DALL'ESTERO PAYPAL EUROPE S.A.R.L. ET CIE S.C.A DA PPL",
        reconcile_ref: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO bank_transactions (
              id, booking_date, value_date, description, credit, debit,
              reconcile_ref, imported_at, row_hash
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, 'x', ?)
            """,
            (
                bank_id,
                booking_date,
                booking_date,
                description,
                credit,
                reconcile_ref,
                f"bhash{bank_id}",
            ),
        )

    def test_description_detection(self) -> None:
        self.assertTrue(
            is_paypal_bank_credit_description(
                "BONIFICO DALL'ESTERO PAYPAL EUROPE S.A.R.L. ET CIE S.C.A DA PPL"
            )
        )
        self.assertFalse(
            is_paypal_bank_credit_description("BONIFICO DA CLAUDIA CUZZI DA BPM")
        )

    def test_same_day_exact_amount(self) -> None:
        conn = self._conn()
        self._insert_paypal(conn, pp_id=10, booking_date="2026-04-01", debit=132.85)
        self._insert_bank(conn, bank_id=100, booking_date="2026-04-01", credit=132.85)
        conn.commit()
        s = run_paypal_bank_match(conn, day_slack=0)
        self.assertEqual(s.matched, 1)
        self.assertEqual(s.pn_notes_created, 1)
        bank_ref = conn.execute(
            "SELECT reconcile_ref FROM bank_transactions WHERE id=100"
        ).fetchone()[0]
        pp_ref = conn.execute(
            "SELECT reconcile_ref FROM paypal_transactions WHERE id=10"
        ).fetchone()[0]
        self.assertEqual(bank_ref, "PP:10")
        self.assertEqual(pp_ref, "BK:100")
        bank_reg, bank_note = conn.execute(
            "SELECT reg_iva, report_note FROM bank_transactions WHERE id=100"
        ).fetchone()
        pp_reg, pp_note = conn.execute(
            "SELECT reg_iva, report_note FROM paypal_transactions WHERE id=10"
        ).fetchone()
        self.assertEqual(bank_reg, pp_reg)
        self.assertTrue(str(bank_reg).isdigit())
        self.assertEqual(bank_note, f"Nota PN {bank_reg}")
        self.assertEqual(pp_note, f"Nota PN {pp_reg}")
        note = conn.execute(
            "SELECT note_date, amount, reg_pn, notes FROM pn_notes WHERE TRIM(reg_pn) = ?",
            (str(bank_reg),),
        ).fetchone()
        self.assertIsNotNone(note)
        self.assertEqual(note[0], "2026-04-01")
        self.assertEqual(float(note[1]), 132.85)
        self.assertEqual(note[2], bank_reg)
        self.assertIn("PayPal→banca", note[3])
        conn.close()

    def test_backfill_reg_pn_on_already_linked_pair(self) -> None:
        """Coppie già PP:/BK: senza Reg PN: al re-run scrive il progressivo."""
        conn = self._conn()
        self._insert_paypal(conn, pp_id=10, booking_date="2026-04-01", debit=132.85)
        self._insert_bank(conn, bank_id=100, booking_date="2026-04-01", credit=132.85)
        conn.execute(
            "UPDATE bank_transactions SET reconcile_ref = 'PP:10' WHERE id = 100"
        )
        conn.execute(
            "UPDATE paypal_transactions SET reconcile_ref = 'BK:100' WHERE id = 10"
        )
        conn.commit()
        s = run_paypal_bank_match(conn, day_slack=0)
        self.assertEqual(s.matched, 0)  # già collegati
        self.assertEqual(s.pn_notes_created, 1)
        bank_reg = conn.execute(
            "SELECT reg_iva FROM bank_transactions WHERE id=100"
        ).fetchone()[0]
        pp_reg = conn.execute(
            "SELECT reg_iva FROM paypal_transactions WHERE id=10"
        ).fetchone()[0]
        self.assertEqual(bank_reg, pp_reg)
        self.assertTrue(str(bank_reg).isdigit())
        conn.close()

    def test_does_not_overwrite_existing_reg_iva(self) -> None:
        conn = self._conn()
        self._insert_paypal(conn, pp_id=10, booking_date="2026-04-01", debit=50.0)
        self._insert_bank(conn, bank_id=100, booking_date="2026-04-01", credit=50.0)
        conn.execute("UPDATE bank_transactions SET reg_iva = '613' WHERE id = 100")
        conn.commit()
        s = run_paypal_bank_match(conn, day_slack=0)
        self.assertEqual(s.matched, 1)
        self.assertEqual(
            conn.execute(
                "SELECT reg_iva FROM bank_transactions WHERE id=100"
            ).fetchone()[0],
            "613",
        )
        # PayPal riceve comunque il progressivo della nota.
        pp_reg = conn.execute(
            "SELECT reg_iva FROM paypal_transactions WHERE id=10"
        ).fetchone()[0]
        self.assertTrue(str(pp_reg).isdigit())
        conn.close()

    def test_next_day_within_slack(self) -> None:
        conn = self._conn()
        self._insert_paypal(conn, pp_id=1, booking_date="2026-01-01", debit=477.16)
        self._insert_bank(conn, bank_id=638, booking_date="2026-01-02", credit=477.16)
        conn.commit()
        s = run_paypal_bank_match(conn, day_slack=3)
        self.assertEqual(s.matched, 1)
        self.assertEqual(
            conn.execute(
                "SELECT reconcile_ref FROM bank_transactions WHERE id=638"
            ).fetchone()[0],
            "PP:1",
        )
        conn.close()

    def test_amount_mismatch_rejected(self) -> None:
        conn = self._conn()
        self._insert_paypal(conn, pp_id=1, booking_date="2026-01-01", debit=100.00)
        self._insert_bank(conn, bank_id=2, booking_date="2026-01-01", credit=100.50)
        conn.commit()
        s = run_paypal_bank_match(conn, day_slack=3)
        self.assertEqual(s.matched, 0)
        self.assertEqual(s.unmatched_paypal, 1)
        conn.close()

    def test_does_not_overwrite_manual_bank_ref(self) -> None:
        conn = self._conn()
        self._insert_paypal(conn, pp_id=1, booking_date="2026-01-01", debit=50.0)
        self._insert_bank(
            conn,
            bank_id=2,
            booking_date="2026-01-01",
            credit=50.0,
            reconcile_ref="MANUAL",
        )
        conn.commit()
        s = run_paypal_bank_match(conn)
        self.assertEqual(s.matched, 0)
        self.assertEqual(
            conn.execute(
                "SELECT reconcile_ref FROM bank_transactions WHERE id=2"
            ).fetchone()[0],
            "MANUAL",
        )
        conn.close()

    def test_ambiguous_same_day_same_amount_skipped(self) -> None:
        conn = self._conn()
        self._insert_paypal(conn, pp_id=1, booking_date="2026-01-01", debit=50.0)
        self._insert_bank(conn, bank_id=2, booking_date="2026-01-01", credit=50.0)
        self._insert_bank(conn, bank_id=3, booking_date="2026-01-01", credit=50.0)
        conn.commit()
        s = run_paypal_bank_match(conn, day_slack=0)
        self.assertEqual(s.matched, 0)
        self.assertEqual(s.ambiguous, 1)
        conn.close()

    def test_file_path_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            self._insert_paypal(conn, pp_id=5, booking_date="2025-12-01", debit=778.44)
            self._insert_bank(conn, bank_id=602, booking_date="2025-12-01", credit=778.44)
            conn.commit()
            conn.close()
            s = run_paypal_bank_match(db)
            self.assertEqual(s.matched, 1)


if __name__ == "__main__":
    unittest.main()
