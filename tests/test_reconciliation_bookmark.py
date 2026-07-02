import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.reconciliation_bookmark import (
    SOURCE_BANK,
    SOURCE_CREDIT_CARD,
    SOURCE_PAYPAL,
    bookmark_view,
    find_next_unnumbered,
    find_next_unnumbered_after,
    find_next_unnumbered_forward,
    page_for_tx_in_month,
    resume_browse_url,
    save_bookmark_manual,
    update_bookmark_from_regiva_saves,
    work_month_label,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestReconciliationBookmark(unittest.TestCase):
    def _conn(self, td: str) -> sqlite3.Connection:
        conn = sqlite3.connect(Path(td) / "test.db")
        ensure_extended_schema(conn)
        return conn

    def test_manual_save_and_view(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            save_bookmark_manual(
                conn,
                work_month="2025-03",
                next_source=SOURCE_PAYPAL,
                last_reg_pn="47",
                note="Riprendo domani",
            )
            conn.commit()
            view = bookmark_view(conn)
            self.assertEqual(view["work_month"], "2025-03")
            self.assertEqual(view["next_source"], SOURCE_PAYPAL)
            self.assertEqual(view["last_reg_pn"], "47")
            self.assertEqual(view["note"], "Riprendo domani")
            self.assertEqual(view["work_month_label"], "Marzo 2025")
            self.assertIn("/browse/paypal_transactions", view["resume_url"])
            conn.close()

    def test_update_from_regiva_saves(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, description, debit, imported_at
                ) VALUES ('h1', '2025-03-10', 'Prima riga', 10, '2025-01-01')
                """
            )
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, description, debit, imported_at
                ) VALUES ('h2', '2025-03-14', 'Seconda riga', 20, '2025-01-01')
                """
            )
            conn.commit()
            update_bookmark_from_regiva_saves(
                conn,
                source=SOURCE_BANK,
                saves=[(1, "46"), (2, "47")],
            )
            conn.commit()
            view = bookmark_view(conn)
            self.assertEqual(view["last_reg_pn"], "47")
            self.assertEqual(view["last_tx_id"], 2)
            self.assertEqual(view["last_tx_source"], SOURCE_BANK)
            self.assertEqual(view["work_month"], "2025-03")
            self.assertIn("Seconda riga", view["last_tx_label"])
            conn.close()

    def test_find_next_unnumbered(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  paypal_transaction_id, row_hash, booking_date, description,
                  debit, imported_at, reg_iva
                ) VALUES ('tx1', 'h1', '2025-07-01', 'Con PN', 10, '2025-01-01', '10')
                """
            )
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  paypal_transaction_id, row_hash, booking_date, description,
                  debit, imported_at, reg_iva
                ) VALUES ('tx2', 'h2', '2025-07-04', 'Senza PN', 20, '2025-01-01', NULL)
                """
            )
            conn.commit()
            nxt = find_next_unnumbered(conn, SOURCE_PAYPAL, "2025-07")
            self.assertIsNotNone(nxt)
            assert nxt is not None
            self.assertEqual(nxt["id"], 2)
            self.assertIn("Senza PN", nxt["description"])
            conn.close()

    def test_resume_url_with_month_bounds(self):
        url = resume_browse_url(SOURCE_CREDIT_CARD, "2025-02", resume_id=99, page=2)
        self.assertIn("from_date=2025-02-01", url)
        self.assertIn("to_date=2025-02-28", url)
        self.assertIn("resume_id=99", url)
        self.assertIn("page=2", url)
        self.assertIn("nocookie=1", url)

    def test_resume_advances_to_next_unnumbered_after_save(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            for i, day in enumerate(("2025-03-10", "2025-03-11", "2025-03-12"), start=1):
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, booking_date, description, debit, imported_at, reg_iva
                    ) VALUES (?, ?, ?, 10, '2025-01-01', ?)
                    """,
                    (f"h{i}", day, f"Riga {i}", "46" if i == 1 else None),
                )
            conn.commit()
            update_bookmark_from_regiva_saves(
                conn, source=SOURCE_BANK, saves=[(1, "46")]
            )
            conn.commit()
            view = bookmark_view(conn)
            self.assertEqual(view["suggested_next"]["id"], 2)
            self.assertIn("resume_id=2", view["resume_url"])
            self.assertIn("nocookie=1", view["resume_url"])
            conn.close()

    def test_page_for_tx_in_month(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            for i in range(1, 55):
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, booking_date, description, debit, imported_at
                    ) VALUES (?, '2025-03-01', ?, 1, '2025-01-01')
                    """,
                    (f"h{i}", f"R{i}"),
                )
            conn.commit()
            self.assertEqual(
                page_for_tx_in_month(conn, SOURCE_BANK, 51, "2025-03", page_size=50),
                2,
            )
            conn.close()

    def test_resume_after_last_row_on_page_goes_to_next_page(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            for i in range(1, 52):
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, booking_date, description, debit, imported_at, reg_iva
                    ) VALUES (?, '2025-05-15', ?, 1, '2025-01-01', ?)
                    """,
                    (
                        f"h{i}",
                        f"Riga {i}",
                        "10" if i <= 50 else None,
                    ),
                )
            save_bookmark_manual(
                conn,
                work_month="2025-05",
                next_source=SOURCE_BANK,
                last_reg_pn="10",
            )
            conn.execute(
                """
                UPDATE reconciliation_bookmark
                SET last_tx_id = (
                  SELECT id FROM bank_transactions
                  WHERE description = 'Riga 50' LIMIT 1
                ),
                last_tx_source = 'bank',
                last_tx_date = '2025-05-15'
                WHERE id = 1
                """
            )
            conn.commit()
            last_id = conn.execute(
                "SELECT id FROM bank_transactions WHERE description = 'Riga 50'"
            ).fetchone()[0]
            nxt = find_next_unnumbered_after(conn, SOURCE_BANK, last_id)
            self.assertIsNotNone(nxt)
            assert nxt is not None
            self.assertEqual(nxt["description"], "Riga 51")
            view = bookmark_view(conn)
            self.assertEqual(view["suggested_next"]["id"], nxt["id"])
            self.assertIn("page=2", view["resume_url"])
            self.assertIn(f"resume_id={nxt['id']}", view["resume_url"])
            conn.close()

    def test_resume_advances_to_next_month_when_current_complete(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, description, debit, imported_at, reg_iva
                ) VALUES ('may', '2025-05-30', 'Fine maggio', 10, '2025-01-01', '10')
                """
            )
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, booking_date, description, debit, imported_at, reg_iva
                ) VALUES ('jun', '2025-06-02', 'Inizio giugno', 20, '2025-01-01', NULL)
                """
            )
            save_bookmark_manual(
                conn,
                work_month="2025-05",
                next_source=SOURCE_BANK,
                last_reg_pn="10",
            )
            conn.commit()
            view = bookmark_view(conn)
            self.assertEqual(view["suggested_next"]["id"], 2)
            self.assertEqual(view["resume_work_month"], "2025-06")
            self.assertIn("from_date=2025-06-01", view["resume_url"])
            self.assertIn("resume_id=2", view["resume_url"])
            self.assertIn("page_size=50", view["resume_url"])
            conn.close()

    def test_work_month_label(self):
        self.assertEqual(work_month_label("2025-12"), "Dicembre 2025")


if __name__ == "__main__":
    unittest.main()
