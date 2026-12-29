import datetime as dt
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from decimal import Decimal

from tiktok_shopify_reconcile.td17 import documento as T  # noqa: E402

NS = {"p": T.NS}

SETTINGS = {
    "azienda_denominazione": "Esempio SRL", "azienda_piva": "01234567890", "azienda_cf": "01234567890",
    "azienda_indirizzo": "Via Roma", "azienda_numero_civico": "1", "azienda_cap": "20100",
    "azienda_comune": "Milano", "azienda_provincia": "MI", "trasmittente_paese": "IT",
    "trasmittente_codice": "", "codice_destinatario": "ABC1234", "pec_destinatario": "",
    "regime_fiscale_fornitore": "RF18", "idcodice_fallback": "99999999999",
}
FORN_UE = {"denominazione": "Google Ireland Ltd", "paese": "IE", "id_codice": "IE6388047V",
           "indirizzo": "Gordon House, Barrow Street", "comune": "Dublin"}
FORN_US = {"denominazione": "GoDaddy LLC", "paese": "US", "id_codice": "",
           "indirizzo": "2155 E GoDaddy Way", "comune": "Tempe"}


class TestRegole(unittest.TestCase):
    def test_data_documento(self):
        self.assertEqual(T.data_documento("IE", "2026-11-28", "2026-12-02", None), dt.date(2026, 12, 2))
        self.assertEqual(T.data_documento("US", "2026-11-28", "2026-12-02", None), dt.date(2026, 11, 28))
        self.assertEqual(T.data_documento("SM", "2026-11-28", "2026-12-02", "2026-11-20"), dt.date(2026, 11, 20))

    def test_data_td18_td19(self):
        d = ("2026-11-28", "2026-12-02", "2026-11-20")
        ric, eff = dt.date(2026, 12, 2), dt.date(2026, 11, 20)
        for paese, tipo, atteso in (("DE", "TD18", ric), ("DE", "TD19", ric), ("SM", "TD19", ric),
                                    ("VA", "TD19", eff), ("CN", "TD19", eff), ("SM", "TD17", eff)):
            self.assertEqual(T.data_documento(paese, *d, tipo), atteso, (paese, tipo))

    def test_controlli_per_tipo(self):
        riga = {"descrizione": "x", "prezzo": "1", "aliquota": "22"}
        f = {"numero": "1", "data": "2026-12-01", "data_ricezione": "2026-12-02"}

        def err(tipo, forn=FORN_UE, righe=(riga,), **kw):
            return " ".join(T.controlla(SETTINGS, forn, {**f, "tipo": tipo, **kw}, list(righe)))
        self.assertEqual(err("TD18") + err("TD19"), "")
        self.assertIn("Paese UE", err("TD18", FORN_US))
        self.assertIn("partita IVA UE", err("TD18", {**FORN_UE, "id_codice": ""}))
        self.assertIn("dogana", err("DOGANA"))
        self.assertIn("N3.5 non si usa", err("TD17", righe=[{**riga, "natura": "N3.5"}]))
        self.assertEqual(err("TD18", righe=[{**riga, "natura": "N3.5"}]), "")
        self.assertIn("spuntare", err("TD18", righe=[{**riga, "prezzo": "-1"}]))
        self.assertIn("negativo", err("TD18", nota_credito=1))
        self.assertEqual(err("TD18", righe=[{**riga, "prezzo": "-1"}], nota_credito=1), "")

    def test_scadenza(self):
        self.assertEqual(T.scadenza_invio(dt.date(2026, 12, 2)), dt.date(2027, 1, 15))
        self.assertEqual(T.scadenza_invio(dt.date(2026, 1, 31)), dt.date(2026, 2, 15))

    def test_calcolo_valuta_e_natura(self):
        c = T.calcola([
            {"descrizione": "Dominio", "quantita": "1", "prezzo": "21.70", "aliquota": "22"},
            {"descrizione": "Commissione", "quantita": "1", "prezzo": "10.85", "natura": "N4"},
        ], "1.085")
        self.assertEqual(c["righe"][0]["totale_eur"], Decimal("20.00"))
        self.assertEqual(c["riepiloghi"][0]["imposta"], Decimal("4.40"))
        self.assertEqual(c["riepiloghi"][1]["natura"], "N4")
        self.assertEqual(c["riepiloghi"][1]["imposta"], Decimal("0.00"))
        self.assertEqual(c["totale"], Decimal("34.40"))

    def test_controlli(self):
        err = T.controlla({}, {"paese": "IT"}, {}, [])
        self.assertTrue(any("Partita IVA" in e for e in err))
        self.assertTrue(any("prestatori esteri" in e for e in err))
        ok = T.controlla(SETTINGS, FORN_UE, {"numero": "1", "data": "2026-12-01", "data_ricezione": "2026-12-02"},
                         [{"descrizione": "x", "prezzo": "1", "aliquota": "22"}])
        self.assertEqual(ok, [])


class TestXML(unittest.TestCase):
    def _xml(self, forn, fatt, righe):
        x = T.build_xml(SETTINGS, forn, fatt, righe, "TD17/2026/0001", dt.date(2026, 12, 2), "00001")
        return ET.fromstring(x)

    def test_ue(self):
        r = self._xml(FORN_UE, {"numero": "5123", "data": "2026-11-30", "valuta": "EUR", "cambio": "1"},
                      [{"descrizione": "Google Workspace", "quantita": "1", "prezzo": "100", "aliquota": "22"}])
        g = lambda p: r.find(p, NS).text if r.find(p, NS) is not None else None  # noqa: E731
        self.assertEqual(r.get("versione"), "FPR12")
        self.assertEqual(r.find(".//TipoDocumento").text, "TD17")
        self.assertEqual(r.find(".//CedentePrestatore/DatiAnagrafici/IdFiscaleIVA/IdPaese").text, "IE")
        self.assertEqual(r.find(".//CedentePrestatore/DatiAnagrafici/IdFiscaleIVA/IdCodice").text, "6388047V")
        self.assertEqual(r.find(".//CedentePrestatore/Sede/CAP").text, "00000")
        self.assertEqual(r.find(".//CessionarioCommittente/DatiAnagrafici/IdFiscaleIVA/IdCodice").text, "01234567890")
        self.assertEqual(r.find(".//FatturaElettronicaHeader/SoggettoEmittente").text, "CC")
        header = [c.tag for c in r.find(".//FatturaElettronicaHeader")]
        self.assertEqual(header[-2:], ["CessionarioCommittente", "SoggettoEmittente"])
        self.assertEqual(r.find(".//DatiFattureCollegate/IdDocumento").text, "5123")
        self.assertEqual(r.find(".//DatiFattureCollegate/Data").text, "2026-11-30")
        self.assertEqual(r.find(".//ImportoTotaleDocumento").text, "122.00")
        self.assertEqual(r.find(".//DatiRiepilogo/Imposta").text, "22.00")
        self.assertEqual(r.find(".//DatiRiepilogo/EsigibilitaIVA").text, "I")
        self.assertIn("Integrazione", r.find(".//Causale").text)
        self.assertIsNone(g("x"))

    def test_td18_td19(self):
        riga = [{"descrizione": "Flaconi", "quantita": "2", "prezzo": "-50", "aliquota": "22"}]
        fatt = {"numero": "R7", "data": "2026-11-30", "valuta": "EUR", "cambio": "1"}
        r = self._xml(FORN_UE, {**fatt, "tipo": "TD18", "nota_credito": 1}, riga)
        self.assertEqual(r.find(".//TipoDocumento").text, "TD18")
        self.assertIn("Integrazione art. 46 DL 331/93 - nota di credito n. R7", r.find(".//Causale").text)
        self.assertEqual(r.find(".//ImportoTotaleDocumento").text, "-122.00")
        self.assertEqual(r.find(".//PrezzoUnitario").text, "-50.00")
        self.assertEqual(r.find(".//DatiRiepilogo/Imposta").text, "-22.00")
        r = self._xml(FORN_US, {**fatt, "tipo": "TD19"}, [{**riga[0], "prezzo": "50"}])
        self.assertEqual(r.find(".//TipoDocumento").text, "TD19")
        self.assertIn("Autofattura art. 17 c.2", r.find(".//Causale").text)

    def test_extra_ue_valuta_esente(self):
        r = self._xml(FORN_US, {"numero": "INV-9", "data": "2026-12-01", "valuta": "USD", "cambio": "1.05",
                                "cambio_data": "2026-12-01"},
                      [{"descrizione": "Wire fee", "quantita": "1", "prezzo": "21", "natura": "N4"}])
        self.assertEqual(r.find(".//CedentePrestatore/DatiAnagrafici/IdFiscaleIVA/IdCodice").text, "99999999999")
        self.assertEqual(r.find(".//DettaglioLinee/Natura").text, "N4")
        self.assertEqual(r.find(".//DettaglioLinee/AliquotaIVA").text, "0.00")
        self.assertEqual(r.find(".//DettaglioLinee/PrezzoTotale").text, "20.00")
        self.assertEqual(r.find(".//DatiRiepilogo/RiferimentoNormativo").text, "Esente art. 10 DPR 633/72")
        self.assertIsNone(r.find(".//DatiRiepilogo/EsigibilitaIVA"))
        caus = r.find(".//Causale").text
        self.assertIn("Autofattura", caus)
        self.assertIn("USD 21.00", caus)

    def test_nome_file(self):
        self.assertEqual(T.nome_file(SETTINGS, "00007"), "IT01234567890_00007.xml")


if __name__ == "__main__":
    unittest.main()
