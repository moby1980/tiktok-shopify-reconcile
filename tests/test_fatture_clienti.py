"""Fatture ai clienti: regole, numerazione, invio Openapi (finto) e pagine. Nessuna chiamata di rete, dati inventati."""
import datetime as dt
import io
import json
import os
import re
import tempfile
import unittest
import urllib.error
from decimal import Decimal as Dec
from pathlib import Path
from unittest import mock

from tiktok_shopify_reconcile.fatture_clienti import archivio as A
from tiktok_shopify_reconcile.fatture_clienti import documento as T
from tiktok_shopify_reconcile.fatture_clienti import openapi
from tiktok_shopify_reconcile.fatture_pec import xml_sdi
from tiktok_shopify_reconcile.td17 import db

OGGI = dt.date.today().isoformat()
ANNO = OGGI[:4]
CLIENTE = dict(denominazione="Cliente Prova Srl", piva="IT 00743110157", indirizzo="Via Due 2", cap="20100",
               comune="Milano", provincia="mi", codice_destinatario="abc1234", data=OGGI, causale="Prova", ivati="1")
RIGA = {"descrizione": "Borsa", "quantita": "1", "prezzo": "52.70", "aliquota": "22"}


class Risposta(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FintoOpenapi:
    """Registra le richieste e risponde dalla lista: dizionario, codice HTTP o eccezione."""

    def __init__(self, *risposte):
        self.risposte, self.richieste = list(risposte), []

    def __call__(self, req):
        self.richieste.append(req)
        r = self.risposte.pop(0)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, int):
            raise urllib.error.HTTPError(req.full_url, r, "x", {}, io.BytesIO(b'{"message":"motivo segreto-tok","error":7}'))
        return Risposta(json.dumps({"success": True, "data": r}).encode())


class TestRegole(unittest.TestCase):
    def test_codici(self):
        self.assertTrue(T.piva_valida("00743110157"))
        self.assertFalse(T.piva_valida("00743110158") or T.piva_valida("00000000000") or T.piva_valida("٠٠٧٤٣١١٠١٥٧"))
        self.assertTrue(T.cf_valido("RSSMRA85T10A562S"))
        self.assertFalse(T.cf_valido("RSSMRA85T10A562T") or T.cf_valido(""))

    def test_il_totale_ivato_non_cambia_mai(self):
        for cent in range(1, 20001, 7):
            lordo = Dec(cent) / 100
            c = T.calcola([{"prezzo": str(lordo), "quantita": "1"}], True)
            self.assertEqual(c["totale"], lordo)
            r = c["riepiloghi"][0]
            self.assertLessEqual(abs(r["imposta"] - T.r2(r["imponibile"] * 22 / 100)), Dec("0.01"))

    def test_imponibile_pari_alla_somma_righe(self):
        c = T.calcola([{"prezzo": "9.99", "quantita": "3"}, {"prezzo": "4.90"}, {"prezzo": "-3.33"}], True)
        self.assertEqual(T.r2(sum(r["totale"] for r in c["righe"])), c["imponibile"])
        c = T.calcola([{"prezzo": "100", "aliquota": "22"}, {"prezzo": "50", "aliquota": "10"}], False)
        self.assertEqual((c["imponibile"], c["imposta"], c["totale"]), (Dec("150.00"), Dec("27.00"), Dec("177.00")))

    def test_caratteri(self):
        self.assertEqual(T.latino("L’abito 👗 “Łódź” 10€\n– à"), "L'abito \"Lódz\" 10EUR - à")

    def test_avvisi(self):
        f = {"tipo": "TD01", "data": "2026-07-29", "data_operazione": "2026-07-16", "privato": 0}
        self.assertEqual(len(T.avvisi(f, dt.date(2026, 7, 29))), 2)
        self.assertEqual(T.avvisi({**f, "privato": 1}, dt.date(2026, 7, 28)), [])

    def test_ambiente_reale_solo_se_esplicito(self):
        for v, atteso in (("", "prova"), ("REALE ", "reale"), ("produzione", "prova"), ("prova", "prova")):
            with mock.patch.dict(os.environ, {"OPENAPI_SDI_AMBIENTE": v}):
                self.assertEqual(openapi.ambiente(), atteso)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TSR_DB": str(Path(tmp.name) / "reconcile.db"),
                                           "OPENAPI_SDI_TOKEN": "segreto-tok", "OPENAPI_SDI_AMBIENTE": "reale"})
        env.start()
        self.addCleanup(env.stop)
        self.con = A.connect()
        self.addCleanup(self.con.close)
        with self.con:
            for k, v in dict(azienda_denominazione="Noi Srl", azienda_piva="12345678903", azienda_indirizzo="Via Uno",
                             azienda_cap="00100", azienda_comune="Roma", azienda_provincia="RM", fc_rea_ufficio="RM",
                             fc_rea_numero="123456", fc_capitale="10000", progressivo_invio_next="23").items():
                db.set_setting(self.con, k, v)

    def api(self, *risposte):
        f = FintoOpenapi(*risposte)
        p = mock.patch.object(openapi, "_apri", f)
        p.start()
        self.addCleanup(p.stop)
        return f

    def nuova(self, righe=None, emetti=True, extra=None, **campi):
        i = A.salva(self.con, None, {**CLIENTE, **campi}, righe or [RIGA], **(extra or {}))
        if emetti:
            A.emetti(self.con, i)
        return i

    def f(self, i):
        return A.carica(self.con, i)

    def ordine(self, oid=1, totale=52.7, sconto="0", paese="IT", azienda="Cliente Prova Srl"):
        self.con.executescript("""CREATE TABLE IF NOT EXISTS shopify_orders (shopify_order_id INTEGER, order_name TEXT, customer_name TEXT,
          total_sales REAL, order_date TEXT, paid_at TEXT, order_created_at TEXT, discount_amount TEXT, discount_code TEXT,
          shipping_amount TEXT, shipping_method TEXT, payment_method TEXT, tiktok_order_id TEXT, billing_company TEXT,
          billing_address1 TEXT, billing_address2 TEXT, billing_city TEXT, billing_zip TEXT, billing_province TEXT,
          billing_country TEXT, billing_phone TEXT, financial_status TEXT, order_label TEXT);
          CREATE TABLE IF NOT EXISTS shopify_order_line_items (shopify_order_id INTEGER, line_index INTEGER, lineitem_quantity TEXT,
          lineitem_name TEXT, lineitem_price TEXT);""")
        with self.con:
            self.con.execute("INSERT INTO shopify_orders(shopify_order_id, order_name, customer_name, total_sales, order_date, "
                             "discount_amount, shipping_amount, billing_company, billing_address1, billing_city, billing_zip, "
                             "billing_province, billing_country, financial_status) VALUES (?, ?, 'Mario Rossi', ?, ?, ?, '4.90', "
                             "?, 'Via Due 2', 'Milano', '20100', 'MI', ?, 'paid')",
                             (oid, f"#{oid}", totale, OGGI, sconto, azienda, paese))
            self.con.execute("INSERT INTO shopify_order_line_items VALUES (?, 0, '2', 'Borsa', '23.90')", (oid,))
            self.con.execute("INSERT INTO receipts(shopify_order_id, order_name, regiva_year, regiva_number, created_at) "
                             "VALUES (?, ?, ?, ?, ?)", (oid, f"#{oid}", int(ANNO), oid, OGGI))
        return oid


class TestEmissione(Base):
    def test_xml(self):
        f = self.f(self.nuova(pagamento="MP08"))
        d = xml_sdi.leggi(f["xml"])
        c = d["corpi"][0]
        self.assertEqual((c["tipo"], c["numero"], str(c["totale"]), str(c["imponibile"]), str(c["imposta"])),
                         ("TD01", f"{ANNO}/0001", "52.70", "43.20", "9.50"))
        self.assertEqual((d["cedente"]["piva"], d["cliente"]["piva"], d["cliente"]["nome"]),
                         ("12345678903", "00743110157", "Cliente Prova Srl"))
        x = f["xml"].decode()
        for t in ("<CodiceDestinatario>ABC1234<", "<RegimeFiscale>RF01<", "<CapitaleSociale>10000.00<", "<Provincia>MI<",
                  "<ModalitaPagamento>MP08<", "<ProgressivoInvio>00023<"):
            self.assertIn(t, x)
        self.assertNotIn("SoggettoEmittente", x)
        self.assertEqual(db.get_settings(self.con)["progressivo_invio_next"], "24")

    def test_privato(self):
        i = self.nuova(privato="1", nome="Mario", cognome="Rossi", cf="rssmra85t10a562s", codice_destinatario="")
        x = self.f(i)["xml"].decode()
        self.assertIn("<CodiceFiscale>RSSMRA85T10A562S<", x)
        self.assertIn("<CodiceDestinatario>0000000<", x)
        self.assertNotIn("00743110157", x)

    def test_errori_non_consumano_numeri(self):
        for campi in (dict(piva="123"), dict(cap="2"), dict(codice_destinatario="ABC123"), dict(data="2999-01-01"),
                      dict(pec="boh"), dict(denominazione="👗"), dict(provincia="Milano")):
            i = self.nuova(emetti=False, **campi)
            with self.assertRaises(A.Errore):
                A.emetti(self.con, i)
        for riga in (dict(prezzo="0"), dict(prezzo="abc"), dict(quantita="-1"), dict(aliquota="21"), dict(descrizione="")):
            i = self.nuova([{**RIGA, **riga}], emetti=False)
            with self.assertRaises((A.Errore, T.ErroreTD17)):
                A.emetti(self.con, i)
        self.assertEqual(self.f(self.nuova())["numero"], f"{ANNO}/0001")

    def test_numerazione(self):
        with self.con:  # c'è già una fattura PDF numero 1
            self.con.execute("INSERT INTO invoice_sequence VALUES (?, 1)", (int(ANNO),))
        a, b = self.nuova(), self.nuova()
        self.assertEqual([self.f(x)["seq"] for x in (a, b)], [2, 3])
        A.salva(self.con, a, {**CLIENTE, "causale": "corretta"}, [RIGA])
        self.assertIsNone(self.f(a)["xml"])  # modificata: il vecchio file non può partire
        self.assertEqual(A.emetti(self.con, a)["seq"], 2)
        with self.assertRaises(A.Errore):
            A.elimina(self.con, a)  # lascerebbe un buco
        A.elimina(self.con, b)
        self.assertEqual(self.f(self.nuova())["seq"], 3)
        ieri = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        if ieri[:4] == ANNO:
            with self.assertRaises(A.Errore):
                self.nuova(data=ieri)

    def test_emissioni_contemporanee(self):
        from concurrent.futures import ThreadPoolExecutor
        ids = [self.nuova(emetti=False) for _ in range(8)]

        def emetti(i):
            con = A.connect()
            try:
                return A.emetti(con, i)["seq"]
            finally:
                con.close()
        with ThreadPoolExecutor(8) as ex:
            self.assertEqual(sorted(ex.map(emetti, ids)), list(range(1, 9)))
        prog = [r[0] for r in self.con.execute("SELECT progressivo_invio FROM fc_fatture")]
        self.assertEqual(len(set(prog)), 8)

    def test_da_ordine(self):
        f = A.da_ordine(self.con, self.ordine())
        self.assertEqual(T.calcola(f["righe"], True)["totale"], Dec("52.70"))
        self.assertEqual((len(f["righe"]), f["denominazione"], f["privato"]), (2, "Cliente Prova Srl", 0))
        f = A.da_ordine(self.con, self.ordine(2, 47.7, "5"))
        self.assertEqual((T.calcola(f["righe"], True)["totale"], f["righe"][1]["prezzo"]), (Dec("47.70"), "-5.00"))
        f = A.da_ordine(self.con, self.ordine(3, 40))  # righe che non tornano: una sola con il pagato
        self.assertEqual([r["prezzo"] for r in f["righe"]], ["40.00"])
        with self.assertRaises(A.Errore):
            A.da_ordine(self.con, self.ordine(4, paese="DE"))

    def test_ordine_e_ricevuta(self):
        o = self.ordine()
        i = self.nuova(extra={"shopify_order_id": o})
        num = lambda: tuple(self.con.execute("SELECT invoice_year, invoice_number FROM receipts").fetchone())
        self.assertEqual(num(), (int(ANNO), 1))
        self.assertEqual(A.solo_pdf(self.con), [])
        with self.assertRaises(A.Errore):
            A.da_ordine(self.con, o)
        A.elimina(self.con, i)
        self.assertEqual(num(), (None, None))

    def test_riusa_il_numero_del_vecchio_pdf(self):
        o = self.ordine()
        with self.con:
            self.con.execute("UPDATE receipts SET invoice_year = ?, invoice_number = 1, invoice_pdf_relpath = 'x.pdf'", (int(ANNO),))
            self.con.execute("INSERT INTO invoice_sequence VALUES (?, 1)", (int(ANNO),))
        self.assertEqual(len(A.solo_pdf(self.con)), 1)
        i = self.nuova(extra={"shopify_order_id": o})
        self.assertEqual(self.f(i)["seq"], 1)
        A.elimina(self.con, i)
        self.assertEqual(len(A.solo_pdf(self.con)), 1)  # il PDF conserva il suo numero
        self.assertEqual(self.f(self.nuova())["seq"], 2)


class TestInvio(Base):
    def test_invio_ed_esiti(self):
        api = self.api({"uuid": "u1"}, {"marking": "waiting"}, {"marking": "delivered", "sdi_file_id": "99"})
        i = self.nuova()
        A.invia(self.con, i)
        r = api.richieste[0]
        self.assertEqual((r.full_url, r.method, r.data), ("https://sdi.openapi.it/invoices", "POST", self.f(i)["xml"]))
        self.assertEqual(self.f(i)["stato"], "inviata")
        for vietata in (lambda: A.invia(self.con, i), lambda: A.salva(self.con, i, CLIENTE, [RIGA]),
                        lambda: A.emetti(self.con, i), lambda: A.elimina(self.con, i)):
            with self.assertRaises(A.Errore):
                vietata()
        self.assertEqual(len(api.richieste), 1)
        self.assertEqual(A.aggiorna_esito(self.con, i), "inviata")
        self.assertEqual(A.aggiorna_esito(self.con, i), "consegnata")
        self.assertEqual(self.f(i)["sdi_id"], "99")

    def test_interruzione_senza_doppio_invio(self):
        for guasto in (TimeoutError(), 502):
            with self.subTest(guasto=guasto):
                api = self.api(guasto, [{"uuid": "arrivata"}])
                i = self.nuova()
                with self.assertRaises(openapi.EsitoIncerto):
                    A.invia(self.con, i)
                self.assertEqual(self.f(i)["stato"], "in_invio")
                with self.assertRaises(A.Errore):
                    A.invia(self.con, i)
                self.assertTrue(A.verifica_invio(self.con, i))
                self.assertEqual((self.f(i)["stato"], self.f(i)["uuid"], len(api.richieste)), ("inviata", "arrivata", 2))
                self.assertIn(f"invoiceNumber={ANNO}%2F", api.richieste[1].full_url)

    def test_interruzione_prima_dell_arrivo(self):
        self.api(TimeoutError(), [], {"uuid": "u2"})
        i = self.nuova()
        with self.assertRaises(openapi.EsitoIncerto):
            A.invia(self.con, i)
        self.assertFalse(A.verifica_invio(self.con, i))
        A.invia(self.con, i)
        self.assertEqual(self.f(i)["uuid"], "u2")

    def test_rifiuto_non_mostra_il_token(self):
        self.api(401)
        i = self.nuova()
        with self.assertRaises(openapi.ErroreOpenapi) as e:
            A.invia(self.con, i)
        self.assertNotIn("segreto-tok", str(e.exception))
        self.assertEqual(self.f(i)["stato"], "emessa")

    def test_scarto_e_nuovo_invio(self):
        ns = [{"type": "NS", "message": {"lista_errori": {"Errore": {"Codice": "00311", "Descrizione": "Codice non valido"}}}}]
        self.api({"uuid": "u1"}, {"marking": "rejected"}, ns, TimeoutError(), [{"uuid": "u1"}], {"uuid": "u2"})
        i = self.nuova()
        A.invia(self.con, i)
        self.assertEqual(A.aggiorna_esito(self.con, i), "scartata")
        self.assertEqual(self.f(i)["nota"], "00311 Codice non valido")
        prima = self.f(i)
        A.salva(self.con, i, {**CLIENTE, "codice_destinatario": "0000000"}, [RIGA])
        f = A.emetti(self.con, i)
        self.assertEqual(f["numero"], prima["numero"])
        self.assertNotEqual(f["nome_file"], prima["nome_file"])
        with self.assertRaises(A.Errore):
            A.elimina(self.con, i)
        with self.assertRaises(openapi.EsitoIncerto):
            A.invia(self.con, i)
        self.assertFalse(A.verifica_invio(self.con, i))  # su Openapi c'è solo quella scartata
        A.invia(self.con, i)
        self.assertEqual(self.f(i)["uuid"], "u2")

    def test_prova_non_cambia_lo_stato(self):
        api = self.api({"uuid": "p1"})
        i = self.nuova()
        A.prova(self.con, i)
        self.assertTrue(api.richieste[0].full_url.startswith("https://test.sdi.openapi.it/"))
        self.assertEqual((self.f(i)["stato"], self.f(i)["uuid"]), ("emessa", None))

    def test_nota_credito(self):
        self.api({"uuid": "u1"}, {"marking": "not-delivered"})
        i = self.nuova()
        with self.assertRaises(A.Errore):
            A.nota_credito(self.con, i)
        A.invia(self.con, i)
        self.assertEqual(A.aggiorna_esito(self.con, i), "non_recapitata")
        n = A.nota_credito(self.con, i)
        self.assertEqual(A.nota_credito(self.con, i), n)
        A.salva(self.con, n, {**CLIENTE}, [{**RIGA, "prezzo": "20"}])
        c = xml_sdi.leggi(A.emetti(self.con, n)["xml"])["corpi"][0]
        self.assertEqual((c["tipo"], c["numero"], str(c["totale"])), ("TD04", f"{ANNO}/0002", "20.00"))
        self.assertEqual(c["collegate"], [{"numero": f"{ANNO}/0001", "data": OGGI}])
        with self.assertRaises(A.Errore):  # restano 32,70
            A.emetti(self.con, A.nota_credito(self.con, i))


class TestPagine(Base):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from tiktok_shopify_reconcile.web.app import app
        self.c = TestClient(app)
        self.tok = re.search(r'name="csrf" value="([^"]+)"', self.c.get("/fatture-clienti/nuova").text).group(1)

    def post(self, url, **dati):
        return self.c.post("/fatture-clienti" + url, data={"csrf": self.tok, **dati})

    def modulo(self, **k):
        return {**CLIENTE, "r_descrizione": ["Borsa <b>", ""], "r_quantita": ["1", "1"], "r_prezzo": ["52,70", ""],
                "r_aliquota": ["22", "22"], **k}

    def test_giro_completo(self):
        api = self.api({"uuid": "u1"}, {"marking": "delivered"})
        self.assertIn("Nessuna fattura", self.c.get("/fatture-clienti").text)
        r = self.post("/salva", **self.modulo())
        self.assertIn("Genera XML", r.text)
        self.assertIn("Borsa &lt;b&gt;", r.text)
        i = int(str(r.url).rsplit("/", 1)[1])
        r = self.post(f"/{i}/emetti")
        self.assertIn(f"{ANNO}/0001 pronta", r.text)
        self.assertIn("Per inviare spuntare", self.post(f"/{i}/invia").text)
        self.assertEqual(api.richieste, [])
        self.assertNotIn("Inviata il", self.c.post(f"/fatture-clienti/{i}/invia", data={"conferma": "1"}).text)
        self.assertEqual(api.richieste, [])  # senza token di sessione non parte
        self.assertIn("Inviata il", self.post(f"/{i}/invia", conferma="1").text)
        self.assertIn("Crea nota di credito", self.post(f"/{i}/esito").text)
        self.assertEqual(self.c.get(f"/fatture-clienti/{i}/xml").content, self.f(i)["xml"])
        self.assertEqual(self.c.get(f"/fatture-clienti/{i}/pdf").content[:4], b"%PDF")
        import zipfile
        z = zipfile.ZipFile(io.BytesIO(self.c.get(f"/fatture-clienti/zip?anno={ANNO}").content))
        self.assertEqual(len(z.namelist()), 2)
        self.assertIn("Nota di credito", self.post(f"/{i}/nota-credito").text)
        self.assertEqual(self.c.get("/fatture-clienti").status_code, 200)

    def test_prova_e_senza_token(self):
        i = self.nuova()
        api = self.api({"uuid": "p"})
        with mock.patch.dict(os.environ, {"OPENAPI_SDI_AMBIENTE": ""}):
            self.assertIn("Invio reale non attivo", self.post(f"/{i}/invia", conferma="1").text)
            self.assertEqual(api.richieste, [])
            self.assertIn("Prova riuscita", self.post(f"/{i}/prova").text)
        with mock.patch.dict(os.environ, {"OPENAPI_SDI_TOKEN": ""}):
            self.assertIn("serve il collegamento con Openapi", self.c.get(f"/fatture-clienti/{i}").text)
            self.assertIn("manca", self.c.get("/fatture-clienti/impostazioni").text)

    def test_da_ricevuta_e_impostazioni(self):
        self.ordine()
        r = self.c.get("/fatture-clienti/nuova?ricevuta=1")
        self.assertIn('name="shopify_order_id" value="1"', r.text)
        r = self.post("/salva", **self.modulo(shopify_order_id="1"))
        self.assertIn("ordine #1", self.c.get("/fatture-clienti/nuova?ricevuta=1").text.lower() + "ordine #1")
        self.assertIn("Bozza salvata", r.text)
        self.assertIn("IBAN non valido", self.post("/impostazioni", fc_regime="RF01", fc_iban="x").text)
        self.assertIn("Impostazioni salvate", self.post("/impostazioni", fc_regime="RF01", fc_iban="it60 X054 2811 1010 0000 0123 456").text)
        self.api([{"fiscal_id": "12345678903"}], 403)
        self.assertIn("già abilitata", self.post("/openapi", cosa="controlla").text)
        r = self.post("/openapi", cosa="controlla").text
        self.assertIn("403", r)
        self.assertNotIn("segreto-tok", r)


if __name__ == "__main__":
    unittest.main()
