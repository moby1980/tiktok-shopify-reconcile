import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from tiktok_shopify_reconcile.td17 import estrazione as E  # noqa: E402

FORNITORI = [
    {"id": 1, "denominazione": "Example Registrar Inc", "id_codice": "", "paese": "US"},
    {"id": 2, "denominazione": "Example Bank Ltd", "id_codice": "IE1234567X", "paese": "IE"},
]

TESTO_US = """Example Registrar Inc
2155 E Main Way, Tempe AZ 85284, USA
INVOICE
Invoice Number: 2026-118842
Invoice Date: November 20, 2026
Due Date: December 20, 2026
Bill to: Esempio SRL, Via Roma 1, 20100 Milano, Italy  VAT IT01234567890
Description                     Qty   Amount
.com domain renewal              1    $21.99
Professional email (5 users)     5    $30.00
Subtotal                               $51.99
Tax                                     $0.00
Total Due (USD)                        $51.99
"""

TESTO_IE = """Example Bank Ltd - 1 Dock Road, Dublin 2, Ireland
VAT No: IE 1234567X
Statement of charges / Invoice No. FEE-2026-11
Date: 03/12/2026
International transfer fees              15,00 EUR
Total                                    15,00 EUR
"""


class TestLocale(unittest.TestCase):
    def test_importi(self):
        self.assertEqual(str(E.parse_importo("1.234,56")), "1234.56")
        self.assertEqual(str(E.parse_importo("1,234.56")), "1234.56")
        self.assertEqual(str(E.parse_importo("15,00")), "15.00")

    def test_fattura_usa(self):
        r = E.estrai_locale(TESTO_US, FORNITORI, "01234567890")
        self.assertEqual(r["fornitore_id"], 1)
        self.assertEqual(r["numero"], "2026-118842")
        self.assertEqual(r["data"], "2026-11-20")
        self.assertEqual(r["valuta"], "USD")
        self.assertEqual(r["totale"], "51.99")
        self.assertEqual(r["mancanti"], [])

    def test_fattura_ue_per_partita_iva(self):
        r = E.estrai_locale(TESTO_IE, FORNITORI, "01234567890")
        self.assertEqual(r["fornitore_id"], 2)
        self.assertEqual(r["numero"], "FEE-2026-11")
        self.assertEqual(r["data"], "2026-12-03")
        self.assertEqual(r["valuta"], "EUR")
        self.assertEqual(r["totale"], "15.00")

    def test_fornitore_sconosciuto(self):
        r = E.estrai_locale(TESTO_IE, [], "01234567890")
        self.assertIsNone(r["fornitore_id"])
        self.assertEqual(r["fornitore"]["paese"], "IE")
        self.assertEqual(r["fornitore"]["id_codice"], "IE1234567X")
        self.assertEqual(r["fornitore"]["denominazione"], "Example Bank Ltd")
        self.assertTrue(any("dedotta" in a for a in r["avvisi"]))

    def test_partita_iva_non_attraversa_righe(self):
        r = E.estrai_locale("Acme Ltd\nVAT No: IE 9876543W\n1 Harbour Square\nInvoice No. A-1\nTotal 5.00 EUR", [])
        self.assertEqual(r["fornitore"]["id_codice"], "IE9876543W")
        self.assertEqual(r["fornitore"]["denominazione"], "Acme Ltd")

    def test_pdf_reale(self):
        try:
            from reportlab.pdfgen import canvas
        except ImportError:
            self.skipTest("reportlab non installato")
        path = os.path.join(tempfile.mkdtemp(), "f.pdf")
        c = canvas.Canvas(path)
        y = 800
        for riga in TESTO_US.splitlines():
            c.drawString(40, y, riga)
            y -= 16
        c.save()
        with open(path, "rb") as fh:
            testo = E.testo_pdf(fh.read())
        r = E.estrai_locale(testo, FORNITORI, "01234567890")
        self.assertEqual((r["numero"], r["data"], r["totale"]), ("2026-118842", "2026-11-20", "51.99"))


TESTO_SHOPIFY = """Account fatturato
Cliente Prova srl
IVA IT01234567890
Via Roma, 1
Rome, 00143
Italy
Fattura #473973194
Jan 15, 2026
Shopify International Limited
2nd Floor, 1-2 Victoria Buildings
Haddington Road
Dublin 4, D04 XN32, Ireland
IVA IE3347697KH
Subtotale 28,00 € EUR
Totale 28,00 € EUR
"""


class TestIndirizzo(unittest.TestCase):
    def test_nuovo_fornitore_con_indirizzo(self):
        r = E.estrai_locale(TESTO_SHOPIFY, [], "01234567890")
        f = r["fornitore"]
        self.assertEqual(f["denominazione"], "Shopify International Limited")
        self.assertEqual(f["id_codice"], "IE3347697KH")
        self.assertEqual(f["indirizzo"], "2nd Floor, 1-2 Victoria Buildings, Haddington Road")
        self.assertEqual(f["comune"], "Dublin 4")
        self.assertEqual(f["cap"], "D04 XN32")
        self.assertEqual(f["paese"], "IE")
        self.assertEqual((r["numero"], r["data"], r["totale"]), ("473973194", "2026-01-15", "28.00"))

    def test_fornitore_esistente_senza_indirizzo(self):
        sup = [{"id": 7, "denominazione": "Shopify International Limited", "id_codice": "IE3347697KH",
                "paese": "IE", "indirizzo": ""}]
        r = E.estrai_locale(TESTO_SHOPIFY, sup, "01234567890")
        self.assertEqual(r["fornitore_id"], 7)
        self.assertEqual(r["fornitore"]["comune"], "Dublin 4")
        self.assertTrue(any("verrà aggiunto" in a for a in r["avvisi"]))

    def test_citta_con_cap(self):
        ind = E.indirizzo_dopo("Acme Inc\n1 Main St\nTempe AZ 85284, USA\nEIN 12-345", "Acme Inc")
        self.assertEqual((ind["comune"], ind["cap"], ind["paese"]), ("Tempe", "AZ 85284", "US"))


class FakeClient:
    """Simula il client Anthropic: verifica la richiesta e risponde con JSON fisso."""

    def __init__(self, payload, stop="end_turn"):
        self.payload, self.stop, self.kwargs = payload, stop, None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.kwargs = kw
        return SimpleNamespace(stop_reason=self.stop,
                               content=[SimpleNamespace(type="text", text=json.dumps(self.payload))])


PAYLOAD = {
    "fornitore": {"denominazione": "Nuovo Hosting GmbH", "paese": "DE", "id_fiscale": "DE123456789",
                  "indirizzo": "Hauptstrasse", "numero_civico": "5", "citta": "Berlin", "codice_postale": "10115"},
    "numero": "R-555", "data": "2026-12-01", "data_operazione": "", "valuta": "EUR",
    "righe": [{"descrizione": "VPS hosting", "quantita": 1, "prezzo_unitario": 40.0, "natura": ""},
              {"descrizione": "Payment fee", "quantita": 1, "prezzo_unitario": 1.5, "natura": "N4"}],
    "imponibile": 41.5, "imposta_addebitata": 0, "avvisi": [],
}


class TestAI(unittest.TestCase):
    def test_richiesta_e_mappatura(self):
        fc = FakeClient(PAYLOAD)
        r = E.estrai_ai(b"%PDF-1.4 test", "f.pdf", FORNITORI, client=fc)
        kw = fc.kwargs
        self.assertEqual(kw["model"], E.MODELLO_AI)
        self.assertEqual(kw["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(kw["fallbacks"], "default")
        self.assertEqual(kw["messages"][0]["content"][0]["type"], "document")
        self.assertIsNone(r["fornitore_id"])
        self.assertEqual(r["fornitore"]["comune"], "Berlin")
        self.assertEqual(r["righe"][1]["natura"], "N4")
        self.assertEqual(r["mancanti"], [])

    def test_riconosce_fornitore_esistente(self):
        p = json.loads(json.dumps(PAYLOAD))
        p["fornitore"]["id_fiscale"] = "IE1234567X"
        r = E.estrai_ai(b"x", "f.png", FORNITORI, client=FakeClient(p))
        self.assertEqual(r["fornitore_id"], 2)

    def test_rifiuto(self):
        with self.assertRaises(ValueError):
            E.estrai_ai(b"x", "f.pdf", FORNITORI, client=FakeClient(PAYLOAD, stop="refusal"))


if __name__ == "__main__":
    unittest.main()
