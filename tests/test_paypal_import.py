import unittest

from tiktok_shopify_reconcile.paypal_import import (
    _description_from_stored_legacy,
    map_transaction_detail,
)


class TestPayPalImport(unittest.TestCase):
    def test_map_payment_credit(self):
        row = map_transaction_detail(
            {
                "transaction_info": {
                    "transaction_id": "ABC1234567890123",
                    "transaction_event_code": "T0007",
                    "transaction_initiation_date": "2026-01-15T10:00:00Z",
                    "transaction_amount": {"currency_code": "EUR", "value": "50.00"},
                    "transaction_subject": "Order #2490",
                    "invoice_id": "#2490",
                    "transaction_status": "S",
                },
                "payer_info": {"payer_name": {"alternate_full_name": "Mario Rossi"}},
            }
        )
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["credit"], 50.0)
        self.assertEqual(row["description"], "Order #2490")
        self.assertEqual(row["payer_name"], "Mario Rossi")

    def test_map_description_empty_without_subject(self):
        row = map_transaction_detail(
            {
                "transaction_info": {
                    "transaction_id": "ABC1234567890123",
                    "transaction_event_code": "T0006",
                    "transaction_initiation_date": "2026-01-15T10:00:00Z",
                    "transaction_amount": {"currency_code": "EUR", "value": "50.00"},
                },
                "payer_info": {
                    "payer_name": {"alternate_full_name": "Chiara Meani"},
                },
            }
        )
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["description"], "")
        self.assertEqual(row["payer_name"], "Chiara Meani")

    def test_map_includes_cart_item_name(self):
        row = map_transaction_detail(
            {
                "transaction_info": {
                    "transaction_id": "ABC1234567890124",
                    "transaction_event_code": "T0007",
                    "transaction_initiation_date": "2026-01-15T10:00:00Z",
                    "transaction_amount": {"currency_code": "EUR", "value": "50.00"},
                    "transaction_subject": "Order #2490",
                },
                "cart_info": {
                    "item_details": [
                        {"item_name": "Maglietta VR", "item_description": "Maglietta VR"},
                    ]
                },
            }
        )
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["description"], "Order #2490 · Maglietta VR")

    def test_map_payout_transfer_debit(self):
        row = map_transaction_detail(
            {
                "transaction_info": {
                    "transaction_id": "XYZ9876543210987",
                    "transaction_event_code": "T0300",
                    "transaction_initiation_date": "2026-02-01T08:00:00Z",
                    "transaction_amount": {"currency_code": "EUR", "value": "-1200.00"},
                    "transaction_subject": "General Withdrawal",
                },
            }
        )
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["debit"], 1200.0)
        self.assertEqual(row["description"], "General Withdrawal")

    def test_legacy_repair_strips_code_and_payer(self):
        self.assertEqual(
            _description_from_stored_legacy(
                "T0006 · Chiara Meani", "T0006", "Chiara Meani"
            ),
            "",
        )
        self.assertEqual(
            _description_from_stored_legacy(
                "T0011 · saldo ordine modifica #2069", "T0011", None
            ),
            "saldo ordine modifica #2069",
        )


if __name__ == "__main__":
    unittest.main()
