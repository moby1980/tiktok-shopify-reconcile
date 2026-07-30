import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.bank_match import clear_shopify_match_from_outgoing_bank_rows
from tiktok_shopify_reconcile.bank_sella import is_bank_outgoing_movement
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import _enrich_bank_rows_match_validation


class TestBankOutgoingMovement(unittest.TestCase):
    def test_atm_is_outgoing(self):
        self.assertTrue(
            is_bank_outgoing_movement(
                "PR.CASSA AUTOMATICA ATM 1006 CASH ISP 3041-FROSI",
                70.0,
                None,
            )
        )

    def test_incoming_credit_not_outgoing(self):
        self.assertFalse(
            is_bank_outgoing_movement(
                "BONIFICO DALL'ESTERO STRIPE",
                None,
                164.02,
            )
        )


class TestClearOutgoingShopifyMatch(unittest.TestCase):
    def test_clears_auto_sh_ref_on_atm_debit(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, imported_at, booking_date, description,
                  debit, credit, reconcile_ref, shopify_order_labels, order_label
                ) VALUES (
                  'atm1', 'x', '2025-06-13',
                  'PR.CASSA AUTOMATICA ATM 1006 CASH ISP 3041-FROSI',
                  70.0, NULL,
                  'SH:7043197796688|SH:7044064739664',
                  '#2104|#2105', '#2104|#2105'
                )
                """
            )
            conn.commit()
            n = clear_shopify_match_from_outgoing_bank_rows(conn)
            conn.commit()
            row = conn.execute(
                """
                SELECT reconcile_ref, shopify_order_labels, order_label
                FROM bank_transactions
                """
            ).fetchone()
            conn.close()
            self.assertEqual(n, 1)
            self.assertIsNone(row[0])
            self.assertIsNone(row[1])
            self.assertIsNone(row[2])


class TestMatchValidationOutgoing(unittest.TestCase):
    def test_debit_with_orders_does_not_set_match_warning(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        row: dict[str, object] = {
            "description": "PR.CASSA AUTOMATICA ATM 1006",
            "debit": 70.0,
            "credit": None,
            "shopify_order_links": [(1, "#2104"), (2, "#2105")],
        }
        _enrich_bank_rows_match_validation(conn, [row], archive_dir=Path("."))
        conn.close()
        self.assertFalse(str(row.get("match_warning") or "").strip())
        self.assertFalse(str(row.get("amount_delta") or "").strip())


if __name__ == "__main__":
    unittest.main()
