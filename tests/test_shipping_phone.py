import unittest

from tiktok_shopify_reconcile.shipping import recipient_phone_from_order_fields


class TestRecipientPhone(unittest.TestCase):
    def test_prefers_shipping_over_billing(self):
        self.assertEqual(
            recipient_phone_from_order_fields(
                {"shipping_phone": "+41 79 111", "billing_phone": "+39 02 222"}
            ),
            "+41 79 111",
        )

    def test_falls_back_to_billing(self):
        self.assertEqual(
            recipient_phone_from_order_fields(
                {"shipping_phone": None, "billing_phone": "00491796025367"}
            ),
            "00491796025367",
        )

    def test_empty(self):
        self.assertIsNone(recipient_phone_from_order_fields({}))


if __name__ == "__main__":
    unittest.main()
