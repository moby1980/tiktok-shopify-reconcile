import unittest

from tiktok_shopify_reconcile.web.web_labels import reg_pn_is_anomaly


class TestRegPnAnomaly(unittest.TestCase):
    def test_standard_values_not_anomaly(self) -> None:
        self.assertFalse(reg_pn_is_anomaly(""))
        self.assertFalse(reg_pn_is_anomaly("300"))
        self.assertFalse(reg_pn_is_anomaly("T186"))
        self.assertFalse(reg_pn_is_anomaly("S225"))
        self.assertFalse(reg_pn_is_anomaly("P7"))

    def test_odd_strings_are_anomaly(self) -> None:
        self.assertTrue(reg_pn_is_anomaly("?1"))
        self.assertTrue(reg_pn_is_anomaly("?"))
        self.assertTrue(reg_pn_is_anomaly("foo"))
        self.assertTrue(reg_pn_is_anomaly("T186?"))


if __name__ == "__main__":
    unittest.main()
