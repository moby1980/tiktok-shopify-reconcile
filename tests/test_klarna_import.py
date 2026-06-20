import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.klarna_import import (
    import_klarna_settlements_csv,
    parse_klarna_settlements_csv,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "klarna_settlements_sample.csv"


class TestKlarnaImport(unittest.TestCase):
    def test_parse_sample(self):
        summary, settlements, orders = parse_klarna_settlements_csv(FIXTURE)
        self.assertIsNotNone(summary)
        self.assertGreater(len(settlements), 5)
        self.assertGreater(len(orders), 5)
        self.assertEqual(settlements[0]["payment_reference"], "141251406")
        self.assertAlmostEqual(settlements[0]["total_settlement_amount"], 66.56, places=2)
        names = {o["shopify_order_name"] for o in orders if o.get("shopify_order_name")}
        self.assertIn("#2250", names)

    def test_import_db(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.close()
            s = import_klarna_settlements_csv(db, FIXTURE)
            self.assertGreater(s.settlements_inserted, 0)
            self.assertGreater(s.orders_inserted, 0)
            conn = sqlite3.connect(db)
            n_st = conn.execute("SELECT COUNT(*) FROM klarna_settlements").fetchone()[0]
            n_ord = conn.execute("SELECT COUNT(*) FROM klarna_orders").fetchone()[0]
            conn.close()
            self.assertGreater(n_st, 0)
            self.assertGreater(n_ord, 0)


if __name__ == "__main__":
    unittest.main()
