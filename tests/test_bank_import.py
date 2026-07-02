import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.bank_import import (
    _movement_key,
    _row_hash,
    dedupe_bank_transactions,
    refresh_bank_row_hashes,
)
from tiktok_shopify_reconcile.bank_sella import BankMovement
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestBankImportDedup(unittest.TestCase):
    def _conn(self, td: str) -> sqlite3.Connection:
        conn = sqlite3.connect(Path(td) / "test.db")
        ensure_extended_schema(conn)
        return conn

    def _insert_row(
        self,
        conn: sqlite3.Connection,
        *,
        row_hash: str,
        booking_date: str = "2025-02-01",
        value_date: str = "2025-02-03",
        description: str = "PR.CASSAAUTOMATICAATM2901BCAFUCINOFROSINONE",
        debit: float = 100.0,
        credit: float | None = None,
        reg_iva: str | None = None,
        period: str = "2025-02",
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, statement_period, booking_date, value_date,
              description, debit, credit, source_pdf, imported_at, reg_iva
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row_hash,
                period,
                booking_date,
                value_date,
                description,
                debit,
                credit,
                "test.pdf",
                "2026-01-01T00:00:00+00:00",
                reg_iva,
            ),
        )
        return int(cur.lastrowid)

    def test_dedupe_keeps_reg_iva(self):
        m = BankMovement(
            booking_date="2025-02-01",
            value_date="2025-02-03",
            description="PR.CASSAAUTOMATICAATM2901BCAFUCINOFROSINONE",
            debit=100.0,
            credit=None,
        )
        good_hash = _row_hash(m)
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            id_old = self._insert_row(
                conn, row_hash="stale-hash-old", reg_iva="36", period="2025-02"
            )
            id_new = self._insert_row(
                conn, row_hash=good_hash, reg_iva=None, period="2025-03"
            )
            removed = dedupe_bank_transactions(conn)
            conn.commit()
            self.assertEqual(removed, 1)
            left = conn.execute(
                "SELECT id, reg_iva FROM bank_transactions"
            ).fetchone()
            gone = conn.execute(
                "SELECT 1 FROM bank_transactions WHERE id = ?", (id_new,)
            ).fetchone()
            conn.close()
            self.assertEqual(left[0], id_old)
            self.assertEqual(left[1], "36")
            self.assertIsNone(gone)

    def test_dedupe_keeps_twin_commissions_same_pdf(self):
        """Due commissioni identiche nello stesso estratto non vanno fuse."""
        m = BankMovement(
            booking_date="2025-03-14",
            value_date="2025-03-14",
            description="COMMISSIONI COMM.BON.ALTRA BANCA",
            debit=1.15,
            credit=None,
        )
        h1 = _row_hash(m, seq=1)
        h2 = _row_hash(m, seq=2)
        self.assertNotEqual(h1, h2)
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            self._insert_row(
                conn,
                row_hash=h1,
                booking_date="2025-03-14",
                value_date="2025-03-14",
                description="COMMISSIONI COMM.BON.ALTRA BANCA",
                debit=1.15,
                period="2025-03",
            )
            self._insert_row(
                conn,
                row_hash=h2,
                booking_date="2025-03-14",
                value_date="2025-03-14",
                description="COMMISSIONI COMM.BON.ALTRA BANCA",
                debit=1.15,
                period="2025-03",
            )
            removed = dedupe_bank_transactions(conn)
            conn.commit()
            n = conn.execute(
                "SELECT COUNT(*) FROM bank_transactions "
                "WHERE booking_date='2025-03-14' AND description LIKE 'COMMISSIONI%'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(removed, 0)
            self.assertEqual(n, 2)

    def test_import_skips_same_business_key_different_hash(self):
        m = BankMovement(
            booking_date="2025-02-01",
            value_date="2025-02-03",
            description="BONIFICO TEST",
            debit=50.0,
            credit=None,
        )
        bk = _movement_key(m)
        self.assertEqual(
            bk,
            (
                "2025-02-01",
                "2025-02-03",
                "BONIFICOTEST",
                50.0,
                None,
            ),
        )


if __name__ == "__main__":
    unittest.main()
