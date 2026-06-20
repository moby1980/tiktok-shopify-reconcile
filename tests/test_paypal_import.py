import unittest

from tiktok_shopify_reconcile.paypal_import import map_transaction_detail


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
        self.assertIsNone(row["debit"])
        self.assertEqual(row["booking_date"], "2026-01-15")
        self.assertEqual(row["is_payout_transfer"], 0)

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
        self.assertIsNone(row["credit"])
        self.assertEqual(row["is_payout_transfer"], 1)


if __name__ == "__main__":
    unittest.main()
