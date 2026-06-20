import unittest

from tiktok_shopify_reconcile.bank_sella import _classify_debit_credit


class TestBankSellaClassify(unittest.TestCase):
    def test_spese_tenuta_compact(self):
        deb, cred = _classify_debit_credit("SPESETENUTADELCONTOCANONEDELCONTO", 38.38)
        self.assertEqual(deb, 38.38)
        self.assertIsNone(cred)

    def test_spese_tenuta_spaced(self):
        deb, cred = _classify_debit_credit("SPESE TENUTA DEL CONTO CANONE DEL CONTO", 38.38)
        self.assertEqual(deb, 38.38)
        self.assertIsNone(cred)

    def test_bonifico_a_compact(self):
        deb, cred = _classify_debit_credit(
            "BONIFICOASISTEMISPA SALDOFT181122/01/25", 917.98
        )
        self.assertEqual(deb, 917.98)
        self.assertIsNone(cred)

    def test_bonifico_da_compact(self):
        deb, cred = _classify_debit_credit("BONIFICODAORLANDOMARIA DABCITITMMXXX URI", 128.52)
        self.assertIsNone(deb)
        self.assertEqual(cred, 128.52)

    def test_atm_prelev_compact(self):
        deb, cred = _classify_debit_credit(
            "PR.CASSAAUTOMATICAATM2901BCAFUCINOFROSINONE", 100.0
        )
        self.assertEqual(deb, 100.0)
        self.assertIsNone(cred)

    def test_atm_prelev_spaced(self):
        deb, cred = _classify_debit_credit(
            "PR.CASSA AUTOMATICA ATM 2804 BCA FUCINO FROSINONE", 50.0
        )
        self.assertEqual(deb, 50.0)
        self.assertIsNone(cred)

    def test_trasferimento_estero_uscita(self):
        deb, cred = _classify_debit_credit(
            "TRASFERIM.ALL'ESTEROPACKARICOMGMBH SALDOORDINE3080547", 201.29
        )
        self.assertEqual(deb, 201.29)
        self.assertIsNone(cred)

    def test_storno_pos_rest_credit(self):
        deb, cred = _classify_debit_credit("STORNO SCRITTURA POS 2409 AMZN MKTP IT", 52.45)
        self.assertIsNone(deb)
        self.assertEqual(cred, 52.45)

    def test_parse_spaced_page_klarna(self):
        from tiktok_shopify_reconcile.bank_sella import parse_sella_statement_text

        text = """
RIEPILOGOMOVIMENTI
Data Data
13 03 25 13 03 25 BONIFICO DALL'ESTERO KLARNA BANK AB DA KLRNSESS URI 204,55 114
27 03 25 27 03 25 BONIFICO DALL'ESTERO KLARNA BANK AB DA KLRNSESS URI 85,82 128
COMUNICAZIONI INFORMATIVE
"""
        moves = parse_sella_statement_text(text)
        credits = {round(m.credit, 2) for m in moves if m.credit}
        self.assertIn(85.82, credits)
        self.assertIn(204.55, credits)


if __name__ == "__main__":
    unittest.main()
