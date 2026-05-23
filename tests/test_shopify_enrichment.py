import unittest

try:
    import pandas as pd
except ImportError:
    pd = None  # type: ignore[assignment]

from tiktok_shopify_reconcile.shopify import _order_enrichment_from_hdr


@unittest.skipIf(pd is None, "pandas non installato in questo ambiente")
class TestShopifyEnrichment(unittest.TestCase):
    def test_billing_from_export_row(self):
        row = pd.Series(
            {
                "Billing Name": "Mario Rossi",
                "Billing Company": "Rossi SRL",
                "Billing Address1": "Via Roma 1",
                "Billing City": "Roma",
                "Billing Zip": "00100",
                "Billing Province": "RM",
                "Billing Country": "IT",
                "Customer ID": "998877",
            }
        )
        d = _order_enrichment_from_hdr(row)
        self.assertEqual(d["billing_city"], "Roma")
        self.assertEqual(d["shopify_customer_id"], "998877")
        self.assertEqual(d["billing_company"], "Rossi SRL")


if __name__ == "__main__":
    unittest.main()
