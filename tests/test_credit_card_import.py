import tempfile
import unittest
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.credit_card_import import (
    import_credit_card_file,
    import_credit_card_xlsx,
    parse_credit_card_csv,
    parse_credit_card_file,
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

    def _sample_csv(self, path: Path) -> None:
        rows = [
            '"Data Operazione","Data contabile","Riferimento","Importo in Euro","Descrizione","Divisa originale","Importo originale","Commissione","Cambio Eur","Cambio USD","Maggiorazione cambio"',
            '"11/12/2025","13/12/2025","930117925124","-16,99","APPLE.COM/BILL 800915904","EUR","-16,99","0,00","0","0","0,00"',
            '"04/12/2025","06/12/2025","930117925122","-10,00","SendinBlue Paris","EUR","-10,00","0,00","0","0","0,00"',
        ]
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")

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

    def test_parse_credit_card_csv_italian_dates_and_amounts(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "carta.csv"
            self._sample_csv(path)
            rows = parse_credit_card_csv(path)
        self.assertEqual(len(rows), 2)
        apple = rows[0]
        self.assertEqual(apple.card_reference, "930117925124")
        self.assertEqual(apple.operation_date, "2025-12-11")
        self.assertEqual(apple.booking_date, "2025-12-13")
        self.assertAlmostEqual(apple.amount_eur, -16.99)
        sendinblue = rows[1]
        self.assertEqual(sendinblue.operation_date, "2025-12-04")
        self.assertEqual(sendinblue.amount_eur, -10.0)

    def test_import_skips_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            xlsx = tdir / "carta.xlsx"
            db = tdir / "test.db"
            self._sample_xlsx(xlsx)
            first = import_credit_card_xlsx(db, xlsx)
            second = import_credit_card_xlsx(db, xlsx)
        self.assertEqual(first.inserted, 2)
        self.assertEqual(first.updated, 0)
        self.assertEqual(first.skipped, 0)
        self.assertEqual(second.inserted, 0)
        self.assertEqual(second.updated, 0)
        self.assertEqual(second.skipped, 2)

    def test_import_updates_existing_reference_with_corrected_csv(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            xlsx = tdir / "bad.xlsx"
            csv = tdir / "good.csv"
            db = tdir / "test.db"
            pd.DataFrame(
                [
                    ["Data Operazione", "Data contabile", "Riferimento", "Importo in Euro", "Descrizione"],
                    ["2025-11-12", "2025-12-13", 930117925124, -16, "APPLE.COM/BILL 800915904"],
                ]
            ).to_excel(xlsx, index=False, header=False)
            self._sample_csv(csv)
            first = import_credit_card_file(db, xlsx)
            second = import_credit_card_file(db, csv)
            rows = parse_credit_card_file(csv)
            fixed = next(r for r in rows if r.card_reference == "930117925124")
        self.assertEqual(first.inserted, 1)
        self.assertEqual(second.updated, 1)
        self.assertEqual(second.inserted, 1)
        self.assertEqual(fixed.operation_date, "2025-12-11")
        self.assertAlmostEqual(fixed.amount_eur, -16.99)


if __name__ == "__main__":
    unittest.main()
