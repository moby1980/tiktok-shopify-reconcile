import tempfile
import unittest
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.credit_card_import import (
    import_credit_card_xlsx,
    parse_credit_card_xlsx,
)


class TestCreditCardImport(unittest.TestCase):
    def _sample_xlsx(self, path: Path) -> None:
        rows = [
            [None, "Data Operazione", "Data contabile", "Riferimento", "Importo in Euro", "Descrizione", "Divisa originale", "Importo originale", "Commissione", "Cambio Eur", "Cambio USD", "Maggiorazione cambio"],
            [None, "2025-12-22", "2025-12-24", "930117925129", -61, "Shopify* 463109661 Dublin", "EUR", -61, 0, 0, 0, 0],
            [None, "2025-12-18", "2025-12-20", "930117925127", -1, "APPLE.COM/BILL CORK", "EUR", -1, 0, 0, 0, 0],
        ]
        pd.DataFrame(rows).to_excel(path, index=False, header=False)

    def test_parse_credit_card_xlsx(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "carta.xlsx"
            self._sample_xlsx(path)
            rows = parse_credit_card_xlsx(path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].card_reference, "930117925129")
        self.assertEqual(rows[0].operation_date, "2025-12-22")
        self.assertEqual(rows[0].booking_date, "2025-12-24")
        self.assertEqual(rows[0].amount_eur, -61.0)
        self.assertEqual(rows[0].debit, 61.0)
        self.assertIsNone(rows[0].credit)

    def test_import_skips_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            xlsx = tdir / "carta.xlsx"
            db = tdir / "test.db"
            self._sample_xlsx(xlsx)
            first = import_credit_card_xlsx(db, xlsx)
            second = import_credit_card_xlsx(db, xlsx)
        self.assertEqual(first.inserted, 2)
        self.assertEqual(first.skipped, 0)
        self.assertEqual(second.inserted, 0)
        self.assertEqual(second.skipped, 2)


if __name__ == "__main__":
    unittest.main()
