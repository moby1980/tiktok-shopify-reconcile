"""Sezione TD17: doppioni, importazione multipla, generazione, trasferimento dati."""
import os
import re
import tempfile
import unittest
import sqlite3
from pathlib import Path
from unittest import mock

from tiktok_shopify_reconcile.td17 import db, doppioni, trasferisci

SHOPIFY = """Fattura #DUP-473973194
Jan 15, 2026
Shopify International Limited
2nd Floor, 1-2 Victoria Buildings
Dublin 4, D04 XN32, Ireland
IVA IE3347697KH
Totale 28,00 € EUR
"""
ALTRA = """Invoice No. DUP-A-77
Date: 2026-03-02
Acme Hosting Ltd
1 Harbour Square
VAT No: IE 9876543W
Total 12.00 EUR
"""


def pdf(testo: str) -> bytes:
    from reportlab.pdfgen import canvas
    path = os.path.join(tempfile.mkdtemp(), "f.pdf")
    c = canvas.Canvas(path)
    y = 800
    for riga in testo.splitlines():
        c.drawString(40, y, riga)
        y -= 16
    c.save()
    with open(path, "rb") as fh:
        return fh.read()


class ConDbTemporaneo(unittest.TestCase):
    """Ogni classe usa un database e una cartella dati propri, mai quelli reali."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        cls.dir = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"TSR_DB": str(cls.dir / "reconcile.db")})
        env.start()
        cls.addClassCleanup(env.stop)


class TestNormalizzazione(unittest.TestCase):
    def test_norm(self):
        self.assertEqual(doppioni.norm_numero("inv - 00123"), doppioni.norm_numero("INV00123"))
        self.assertEqual(doppioni.norm_id("IE 3347697KH"), "3347697KH")
        self.assertEqual(doppioni.norm_id("3347697kh"), "3347697KH")
        self.assertEqual(doppioni.norm_nome("Shopify International Limited."),
                         doppioni.norm_nome("SHOPIFY  international limited"))


class TestCerca(ConDbTemporaneo):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        con = db.connect()
        with con:
            a = con.execute("INSERT INTO td17_suppliers(denominazione, paese, id_codice) VALUES "
                            "('Cerca Spa Ltd', 'IE', 'IE1112223X')").lastrowid
            cls.b = con.execute("INSERT INTO td17_suppliers(denominazione, paese, id_codice) VALUES "
                                "('Altro Ltd', 'DE', 'DE999888777')").lastrowid
            cls.inv = con.execute(
                "INSERT INTO td17_invoices(supplier_id, numero, data, data_ricezione, allegato_sha256) "
                "VALUES (?, 'C-1', '2026-02-01', '2026-02-01', 'abc123')", (a,)).lastrowid
        con.close()

    def cerca(self, **kw):
        con = db.connect()
        try:
            return doppioni.cerca(con, **kw)
        finally:
            con.close()

    def test_stesso_file(self):
        r = self.cerca(sha256="abc123")
        self.assertEqual([x["id"] for x in r], [self.inv])
        self.assertIn("stesso file", r[0]["motivo"])

    def test_stesso_numero_altro_record_stessa_piva(self):
        # fornitore registrato due volte: riconosciuto dalla partita IVA
        r = self.cerca(numero="c 1", data="2026-02-01", fornitore_id=None, id_codice="IE 1112223X")
        self.assertEqual([x["id"] for x in r], [self.inv])

    def test_stesso_numero_per_nome(self):
        r = self.cerca(numero="C-1", data="2026-02-01", denominazione="CERCA SPA LTD")
        self.assertEqual(len(r), 1)

    def test_altro_fornitore_non_e_doppione(self):
        self.assertEqual(self.cerca(numero="C-1", data="2026-02-01", fornitore_id=self.b,
                                    id_codice="DE999888777", denominazione="Altro Ltd"), [])

    def test_altra_data_non_e_doppione(self):
        self.assertEqual(self.cerca(numero="C-1", data="2026-02-02", id_codice="IE1112223X"), [])

    def test_esclude_se_stessa(self):
        self.assertEqual(self.cerca(sha256="abc123", escludi_id=self.inv), [])


class TestWeb(ConDbTemporaneo):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from fastapi.testclient import TestClient
        from tiktok_shopify_reconcile.web.app import app
        cls.c = TestClient(app)
        cls.pdf_shopify, cls.pdf_altra = pdf(SHOPIFY), pdf(ALTRA)

    @staticmethod
    def csrf(html):
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def carica(self, *files):
        tok = self.csrf(self.c.get("/td17/fatture/importa").text)
        return self.c.post("/td17/fatture/importa", data={"csrf": tok},
                           files=[("documento", (n, d, "application/pdf")) for n, d in files])

    def salva(self, imp, html):
        dati = {"csrf": self.csrf(html), "imp": imp}
        dati["supplier_id"] = re.search(r'<option value="([^"]+)"[^>]*selected', html).group(1)
        for campo in ("numero", "data", "data_ricezione", "nf_denominazione", "nf_paese", "nf_id_codice"):
            m = re.search(rf'name="{campo}"[^>]*value="([^"]*)"', html)
            if m:
                dati[campo] = m.group(1)
        dati.update(tipo="TD17", valuta="EUR", r_desc="Servizio", r_qta="1", r_prezzo="10", r_aliq="22", r_natura="")
        return self.c.post("/td17/fatture/salva", data=dati, headers={"referer": "http://testserver/x"})

    def test_flusso(self):
        # 1) tre file, di cui uno ripetuto
        r = self.carica(("a.pdf", self.pdf_shopify), ("b.pdf", self.pdf_altra), ("a_copia.pdf", self.pdf_shopify))
        self.assertIn("/td17/fatture/importa/lotto/", str(r.url))
        pag = r.text
        self.assertEqual(pag.count("/td17/fatture/nuova?imp="), 3)
        self.assertIn("stesso documento di a.pdf", pag)
        lotto_url = str(r.url)
        toks = re.findall(r'/td17/fatture/nuova\?imp=([A-Za-z0-9_-]+)', pag)

        # 2) salva il primo: si torna all'elenco, che lo mostra salvato
        form = self.c.get(f"/td17/fatture/nuova?imp={toks[0]}").text
        self.assertNotIn("risulta già registrata", form)
        r = self.salva(toks[0], form)
        self.assertEqual(str(r.url), lotto_url)
        self.assertIn("Salvata", r.text)
        # la copia ora risulta già registrata
        self.assertIn("Già registrata", r.text)

        # 3) la copia: il modulo avvisa e il salvataggio viene rifiutato
        form = self.c.get(f"/td17/fatture/nuova?imp={toks[2]}").text
        self.assertIn("risulta già registrata", form)
        r = self.salva(toks[2], form)
        self.assertIn("Fattura già registrata", self.c.get(lotto_url).text + r.text)

        # 4) scarta la copia
        tok = self.csrf(self.c.get(lotto_url).text)
        r = self.c.post(f"/td17/fatture/importa/{toks[2]}/scarta", data={"csrf": tok})
        self.assertIn("Scartato", r.text)
        self.assertEqual(r.text.count("/td17/fatture/nuova?imp="), 1)

        # 5) ricaricato da solo, lo stesso PDF apre il modulo con l'avviso
        r = self.carica(("ancora.pdf", self.pdf_shopify))
        self.assertIn("/td17/fatture/nuova?imp=", str(r.url))
        self.assertIn("stesso file già caricato", r.text)

    def test_file_non_supportato_nel_lotto(self):
        r = self.carica(("x.pdf", self.pdf_altra), ("note.txt", b"ciao"))
        self.assertIn("formato non supportato", r.text)

    def test_pagine_nella_grafica_dell_hub(self):
        for u in ("/td17", "/td17/fatture", "/td17/fatture/nuova", "/td17/fornitori", "/td17/fornitori/nuovo",
                  "/td17/registro", "/td17/impostazioni", "/td17/fatture/importa"):
            r = self.c.get(u)
            self.assertEqual(r.status_code, 200, u)
            self.assertIn("Registro corrispettivi", r.text, u)
            self.assertNotRegex(r.text, r"""['"]/(fatture|fornitori|registro|impostazioni)[/'"?]""")
        for u in ("/td17/static/td17.css", "/td17/static/td17.js"):
            self.assertEqual(self.c.get(u).status_code, 200)

    def test_modulo_senza_token_rifiutato(self):
        r = self.c.post("/td17/impostazioni", data={"azienda_denominazione": "Intruso"})
        self.assertIn("non è stata eseguita", r.text)
        con = db.connect()
        self.assertNotEqual(db.get_settings(con)["azienda_denominazione"], "Intruso")
        con.close()


class TestGenerazione(ConDbTemporaneo):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from fastapi.testclient import TestClient
        from tiktok_shopify_reconcile.web.app import app
        cls.c = TestClient(app)
        con = db.connect()
        with con:
            for k, v in dict(azienda_denominazione="Esempio SRL", azienda_piva="01234567890",
                             azienda_indirizzo="Via Roma", azienda_cap="20100", azienda_comune="Milano",
                             progressivo_invio_next="23").items():
                db.set_setting(con, k, v)
            s = con.execute("INSERT INTO td17_suppliers(denominazione, paese, id_codice, indirizzo, comune) "
                            "VALUES ('Google Ireland', 'IE', 'IE6388047V', 'Gordon House', 'Dublin')").lastrowid
            cls.inv = con.execute("INSERT INTO td17_invoices(supplier_id, numero, data, data_ricezione) "
                                  "VALUES (?, 'G-1', '2026-02-01', '2026-02-01')", (s,)).lastrowid
            con.execute("INSERT INTO td17_invoice_lines(invoice_id, ordine, descrizione, prezzo, aliquota) "
                        "VALUES (?, 1, 'Servizio', '100', '22')", (cls.inv,))
        con.close()

    def _nuova(self, **kw):
        tok = TestWeb.csrf(self.c.get("/td17/fatture/nuova").text)
        con = db.connect()
        sup = con.execute("SELECT id FROM td17_suppliers").fetchone()[0]
        con.close()
        dati = dict(csrf=tok, supplier_id=str(sup), tipo="TD18", data="2026-03-10", data_ricezione="2026-04-02",
                    valuta="EUR", r_desc="Flaconi", r_qta="2", r_prezzo="50", r_aliq="22", r_natura="")
        dati.update(kw)
        r = self.c.post("/td17/fatture/salva", data=dati, headers={"referer": "http://testserver/td17/fatture"})
        m = re.search(r"/fatture/(\d+)$", str(r.url))
        return tok, (int(m.group(1)) if m else None), r

    def _genera(self, tok, inv):
        r = self.c.post(f"/td17/fatture/{inv}/genera", data={"csrf": tok})
        con = db.connect()
        d = dict(con.execute("SELECT * FROM td17_docs WHERE invoice_id = ?", (inv,)).fetchone())
        con.close()
        return r, d

    def test_td18_e_td19_con_serie_proprie(self):
        docs = []
        for num, tipo in (("M-1", "TD18"), ("M-2", "TD18"), ("M-3", "TD19")):
            tok, inv, _ = self._nuova(numero=num, tipo=tipo, data="2025-03-10", data_ricezione="2025-04-02")
            docs.append(self._genera(tok, inv)[1])
        self.assertEqual([d["numero"] for d in docs], ["TD18/2025/0001", "TD18/2025/0002", "TD19/2025/0001"])
        self.assertEqual(docs[0]["data"], "2025-04-02")
        self.assertEqual(len({d["progressivo_invio"] for d in docs}), 3)
        self.assertIn(b"<TipoDocumento>TD18</TipoDocumento>", bytes(docs[0]["xml"]))
        # il tipo dell'ultima fattura viene proposto per lo stesso fornitore
        self.assertIn('data-tipo="TD19"', self.c.get("/td17/fatture/nuova").text)
        self.assertIn("TD18/2025/0002", self.c.get("/td17/registro?anno=2025").text)
        self.assertNotIn("M-3 del", self.c.get("/td17/fatture?tipo=TD18").text)

    def test_nota_di_credito_cambia_segno(self):
        tok, inv, _ = self._nuova(numero="NC-1", nota_credito="1")
        x = bytes(self._genera(tok, inv)[1]["xml"]).decode()
        self.assertIn("<ImportoTotaleDocumento>-122.00</ImportoTotaleDocumento>", x)
        self.assertIn("nota di credito n. NC-1", x)
        # risalvata con gli importi già negativi resta negativa
        tok, stesso, _ = self._nuova(id=str(inv), numero="NC-1", nota_credito="1", r_prezzo="-50")
        self.assertEqual(stesso, inv)
        self.assertIn("-122,00", self.c.get(f"/td17/fatture/{inv}").text)

    def test_dogana_e_tipo_mancante_non_salvati(self):
        for tipo, msg in (("DOGANA", "bolletta doganale"), ("", "che cosa è stato acquistato"), ("TD01", "che cosa")):
            _, inv, r = self._nuova(numero="D-1", tipo=tipo)
            self.assertIsNone(inv)
            self.assertIn(msg, r.text)

    def test_tipo_corretto_dopo_la_generazione(self):
        tok, inv, _ = self._nuova(numero="K-1", tipo="TD17")
        _, prima = self._genera(tok, inv)
        self._nuova(id=str(inv), numero="K-1", tipo="TD19")
        self.assertIn("ancora un TD17", self.c.get(f"/td17/fatture/{inv}").text)
        _, dopo = self._genera(tok, inv)
        self.assertEqual((dopo["id"], dopo["tipo"], dopo["numero"][:5]), (prima["id"], "TD19", "TD19/"))
        self.assertNotEqual(dopo["progressivo_invio"], prima["progressivo_invio"])

    def test_numerazioni_uguali_rifiutate(self):
        tok = TestWeb.csrf(self.c.get("/td17/impostazioni").text)
        r = self.c.post("/td17/impostazioni", data={"csrf": tok, "numerazione_formato_td18": "TD17/{anno}/{n:04d}"})
        self.assertIn("stessa numerazione", r.text)

    def test_genera_scarica_e_blocca(self):
        u = f"/td17/fatture/{self.inv}"
        tok = TestWeb.csrf(self.c.get(u).text)
        r = self.c.post(u + "/genera", data={"csrf": tok})
        self.assertIn("TD17/2026/0001", r.text)
        doc = re.search(r"/td17/doc/(\d+)/xml", r.text).group(1)
        x = self.c.get(f"/td17/doc/{doc}/xml")
        self.assertIn("IT01234567890_00023.xml", x.headers["content-disposition"])
        self.assertIn("<SoggettoEmittente>CC</SoggettoEmittente>", x.text)
        self.assertIn("<ImportoTotaleDocumento>122.00</ImportoTotaleDocumento>", x.text)
        r = self.c.post(f"/td17/doc/{doc}/stato", data={"csrf": tok, "stato": "consegnato"})
        self.assertNotIn("Rigenera XML", r.text)
        self.assertIn("già inviato", self.c.post(u + "/genera", data={"csrf": tok}).text)


class TestAggiornamentoDatabase(unittest.TestCase):
    def test_da_solo_td17(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, \
                mock.patch.dict(os.environ, {"TSR_DB": str(Path(d) / "reconcile.db")}):
            vecchio = (db.SCHEMA.replace("    tipo              TEXT NOT NULL DEFAULT 'TD17',\n", "")
                       .replace("    tipo            TEXT NOT NULL DEFAULT 'TD17',\n", "")
                       .replace("    nota_credito    INTEGER NOT NULL DEFAULT 0,\n", "")
                       .replace("UNIQUE (tipo, anno, seq)", "UNIQUE (anno, seq)"))
            self.assertNotIn("tipo", vecchio)
            con = sqlite3.connect(db.db_path())
            con.executescript(vecchio + """
                INSERT INTO td17_suppliers(id, denominazione, paese) VALUES (4, 'X', 'IE');
                INSERT INTO td17_invoices(id, supplier_id, numero, data, data_ricezione)
                  VALUES (7, 4, 'A', '2026-01-01', '2026-01-01'), (8, 4, 'B', '2026-01-02', '2026-01-02');
                INSERT INTO td17_docs(id, invoice_id, anno, seq, numero, data, progressivo_invio, nome_file, xml, stato)
                  VALUES (3, 7, 2026, 5, 'TD17/2026/0005', '2026-01-01', '00022', 'f.xml', x'3c612f3e', 'inviato');""")
            con.close()
            for _ in range(2):  # la seconda connessione non deve rifare nulla
                con = db.connect()
                r = dict(con.execute("SELECT * FROM td17_docs").fetchone())
                self.assertEqual((r["id"], r["tipo"], r["seq"], r["stato"], r["xml"]), (3, "TD17", 5, "inviato", b"<a/>"))
                con.close()
            con = db.connect()
            with con:  # stesso numero d'ordine ammesso in un'altra serie
                con.execute("INSERT INTO td17_docs(invoice_id, tipo, anno, seq, numero, data, progressivo_invio, "
                            "nome_file, xml) VALUES (8, 'TD18', 2026, 5, 'x', '2026-01-01', '1', 'g', x'00')")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'td17_docs_prima'").fetchone()[0], 0)
            con.close()


class TestTrasferimento(ConDbTemporaneo):
    def setUp(self):
        self.vecchia = Path(tempfile.mkdtemp(dir=self.dir))
        self.hub = Path(tempfile.mkdtemp(dir=self.dir))
        env = mock.patch.dict(os.environ, {"TSR_DB": str(self.hub / "reconcile.db")})
        env.start()
        self.addCleanup(env.stop)
        con = sqlite3.connect(self.vecchia / "td17.sqlite3")
        con.executescript(re.sub(r"td17_(settings|suppliers|invoices|invoice_lines)", r"\1", db.SCHEMA))
        con.executescript("""INSERT INTO settings VALUES ('progressivo_invio_next', '23');
            INSERT INTO suppliers(id, denominazione, paese) VALUES (4, 'X', 'IE');
            INSERT INTO invoices(id, supplier_id, numero, data, data_ricezione, allegato)
              VALUES (7, 4, 'A', '2026-01-01', '2026-01-01', '7/a.pdf');
            INSERT INTO invoice_lines(invoice_id, ordine, descrizione, prezzo, aliquota) VALUES (7, 1, 'd', '1', '22');
            INSERT INTO td17_docs(id, invoice_id, anno, seq, numero, data, progressivo_invio, nome_file, xml)
              VALUES (3, 7, 2026, 5, 'TD17/2026/0005', '2026-01-01', '00022', 'f.xml', x'3c612f3e');""")
        con.close()
        (self.vecchia / "allegati" / "7").mkdir(parents=True)
        (self.vecchia / "allegati" / "7" / "a.pdf").write_bytes(b"pdf")

    def test_copia_identica_e_non_ripetibile(self):
        c = trasferisci.trasferisci(self.vecchia)
        self.assertEqual((c["td17_docs"], c["file allegati"]), (1, 1))
        con = db.connect()
        self.assertEqual(db.get_settings(con)["progressivo_invio_next"], "23")
        self.assertEqual(con.execute("SELECT xml FROM td17_docs WHERE id = 3").fetchone()[0], b"<a/>")
        con.close()
        with self.assertRaises(trasferisci.ErroreTrasferimento):
            trasferisci.trasferisci(self.vecchia)
        self.assertEqual(trasferisci.verifica(self.vecchia), c)

    def test_errore_non_lascia_nulla(self):
        with mock.patch.object(trasferisci, "_confronta", side_effect=trasferisci.ErroreTrasferimento("x")):
            with self.assertRaises(trasferisci.ErroreTrasferimento):
                trasferisci.trasferisci(self.vecchia)
        con = db.connect()
        self.assertEqual(con.execute("SELECT COUNT(*) FROM td17_docs").fetchone()[0], 0)
        con.close()
        self.assertFalse((self.hub / "td17" / "allegati").exists())


if __name__ == "__main__":
    unittest.main()
