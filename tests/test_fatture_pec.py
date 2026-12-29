"""Fatture ricevute dalla PEC: lettura dei file, archivio, scaricamento, pagine. Casella finta, dati inventati."""
import base64
import datetime as dt
import imaplib
import os
import re
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from tiktok_shopify_reconcile import pec
from tiktok_shopify_reconcile.fatture_pec import archivio, messaggi, sincronizza, xml_sdi
from tiktok_shopify_reconcile.td17 import db

NOI = "01234567897"


def fattura(tipo="TD01", numero="FT/1", data="2026-02-10", totale="122.00", imponibile="100.00", imposta="22.00",
            cliente=NOI, collegate="", altri_corpi="", allegato="") -> bytes:
    corpo = f"""<FatturaElettronicaBody><DatiGenerali><DatiGeneraliDocumento><TipoDocumento>{tipo}</TipoDocumento>
<Divisa>EUR</Divisa><Data>{data}</Data><Numero>{numero}</Numero><ImportoTotaleDocumento>{totale}</ImportoTotaleDocumento>
</DatiGeneraliDocumento>{collegate}</DatiGenerali><DatiBeniServizi><DettaglioLinee><NumeroLinea>1</NumeroLinea>
<Descrizione>Servizio &lt;script&gt;alert(1)&lt;/script&gt;</Descrizione><PrezzoUnitario>{imponibile}</PrezzoUnitario>
<PrezzoTotale>{imponibile}</PrezzoTotale><AliquotaIVA>22.00</AliquotaIVA></DettaglioLinee><DatiRiepilogo>
<AliquotaIVA>22.00</AliquotaIVA><ImponibileImporto>{imponibile}</ImponibileImporto><Imposta>{imposta}</Imposta>
</DatiRiepilogo></DatiBeniServizi>{allegato}</FatturaElettronicaBody>"""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<p:FatturaElettronica versione="FPR12" xmlns:p="http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2">
<FatturaElettronicaHeader><CedentePrestatore><DatiAnagrafici><IdFiscaleIVA><IdPaese>IT</IdPaese><IdCodice>09876543217</IdCodice>
</IdFiscaleIVA><Anagrafica><Denominazione>Fornitore Prova Srl</Denominazione></Anagrafica></DatiAnagrafici>
<Sede><Indirizzo>Via Uno</Indirizzo><CAP>20100</CAP><Comune>Milano</Comune><Nazione>IT</Nazione></Sede></CedentePrestatore>
<CessionarioCommittente><DatiAnagrafici><IdFiscaleIVA><IdPaese>IT</IdPaese><IdCodice>{cliente}</IdCodice></IdFiscaleIVA>
<Anagrafica><Denominazione>Noi Srl</Denominazione></Anagrafica></DatiAnagrafici></CessionarioCommittente>
</FatturaElettronicaHeader>{corpo}{altri_corpi}</p:FatturaElettronica>""".encode()


def metadati(nome, ident="111") -> bytes:
    return f"""<ns:MetadatiInvioFile xmlns:ns="urn:x"><IdentificativoSdI>{ident}</IdentificativoSdI>
<NomeFile>{nome}</NomeFile></ns:MetadatiInvioFile>""".encode()


def scarto() -> bytes:
    return b"""<ns:RicevutaScarto xmlns:ns="urn:x"><IdentificativoSdI>222</IdentificativoSdI><NomeFile>IT1_9.xml</NomeFile>
<ListaErrori><Errore><Codice>00404</Codice><Descrizione>Fattura duplicata</Descrizione></Errore></ListaErrori>
</ns:RicevutaScarto>"""


def firma(xml: bytes) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs7
    from cryptography.x509.oid import NameOID
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Prova")])
    ora = dt.datetime.now(dt.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(k.public_key()).serial_number(1)
         .not_valid_before(ora).not_valid_after(ora + dt.timedelta(days=1)).sign(k, hashes.SHA256()))
    return (pkcs7.PKCS7SignatureBuilder().set_data(xml).add_signer(c, k, hashes.SHA256())
            .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary]))


def busta(*file, mittente="sdi12@pec.fatturapa.it", certificata=True) -> bytes:
    """Messaggio come lo consegna il gestore PEC: l'originale sta dentro postacert.eml."""
    dentro = EmailMessage()
    dentro["From"], dentro["Subject"] = mittente, "Invio file"
    dentro.set_content("In allegato")
    for nome, dati in file:
        dentro.add_attachment(dati, maintype="application", subtype="octet-stream", filename=nome)
    fuori = EmailMessage()
    fuori["From"] = f'"Per conto di: {mittente}" <posta-certificata@pec.gestore.test>'
    fuori["Date"] = "Wed, 11 Feb 2026 10:00:00 +0100"
    if certificata:
        fuori["X-Trasporto"] = "posta-certificata"
    fuori.set_content("Messaggio di posta certificata")
    fuori.add_attachment(b"<postacert/>", maintype="application", subtype="xml", filename="daticert.xml")
    fuori.add_attachment(dentro, filename="postacert.eml")
    return fuori.as_bytes()


class Casella:
    """IMAP finto: rifiuta qualunque comando che non sia di sola lettura."""

    def __init__(self, posta, validita=b"7", guasto_dopo=None):
        self.posta, self.validita, self.guasto_dopo, self.scaricati, self.uscita = posta, validita, guasto_dopo, [], 0

    def response(self, codice):
        return codice, [self.validita]

    def uid(self, comando, *arg):
        if comando == "SEARCH":
            assert arg == (None, "FROM", '"fatturapa.it"', "SINCE", "01-Jan-2026"), arg
            return "OK", [b" ".join(str(u).encode() for u in self.posta)]
        assert comando == "FETCH", comando
        uid, cosa = int(arg[0]), arg[1]
        if cosa == "(RFC822.SIZE)":
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(self.posta[uid])})".encode()]
        assert cosa == "(BODY.PEEK[])", cosa
        if self.guasto_dopo is not None and len(self.scaricati) >= self.guasto_dopo:
            raise imaplib.IMAP4.abort("caduta")
        self.scaricati.append(uid)
        return "OK", [(b"1 (BODY[] {9}", self.posta[uid]), b")"]

    def logout(self):
        self.uscita += 1


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TSR_DB": str(Path(tmp.name) / "reconcile.db"), "PEC_USER": "a@pec.test",
                                           "PEC_PASSWORD_SCADENZA": ""})
        env.start()
        self.addCleanup(env.stop)
        self.con = archivio.connect()
        self.addCleanup(self.con.close)
        with self.con:
            db.set_setting(self.con, "azienda_piva", NOI)

    def aggiorna(self, casella, **kw):
        with mock.patch.object(pec, "apri", return_value=casella):
            return sincronizza.aggiorna(**kw)

    def fatture(self):
        return [dict(r) for r in self.con.execute("SELECT * FROM sdi_fatture ORDER BY id")]


class TestLettura(unittest.TestCase):
    def test_firmata_e_base64(self):
        x = fattura()
        p7m = firma(x)
        for dati in (x, b"\xef\xbb\xbf" + x, p7m, base64.encodebytes(p7m), firma(p7m)):
            c = xml_sdi.leggi(dati)["corpi"][0]
            self.assertEqual((c["numero"], str(c["totale"])), ("FT/1", "122.00"))

    def test_non_leggibile(self):
        for dati in (b"", b"non xml", b"<a><b></a>", b"\x30\x03\x02\x01\x01", fattura(totale="abc"), fattura(totale="NaN")):
            with self.assertRaises(xml_sdi.FileNonLeggibile):
                xml_sdi.leggi(dati)

    def test_entita_esterne_ignorate(self):
        x = fattura(numero="&e;").replace(b"<p:Fatt", b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///C:/Windows/win.ini">]><p:Fatt', 1)
        self.assertEqual(xml_sdi.leggi(x)["corpi"][0]["numero"], "")

    def test_semplificata(self):
        x = b"""<n:FatturaElettronicaSemplificata xmlns:n="urn:x"><FatturaElettronicaHeader><CedentePrestatore>
<IdFiscaleIVA><IdPaese>IT</IdPaese><IdCodice>1</IdCodice></IdFiscaleIVA><Denominazione>Bar</Denominazione></CedentePrestatore>
<CessionarioCommittente><IdentificativiFiscali><IdFiscaleIVA><IdPaese>IT</IdPaese><IdCodice>01234567897</IdCodice>
</IdFiscaleIVA></IdentificativiFiscali></CessionarioCommittente></FatturaElettronicaHeader><FatturaElettronicaBody>
<DatiGenerali><DatiGeneraliDocumento><TipoDocumento>TD07</TipoDocumento><Divisa>EUR</Divisa><Data>2026-01-05</Data>
<Numero>9</Numero></DatiGeneraliDocumento></DatiGenerali><DatiBeniServizi><Descrizione>Pranzo</Descrizione>
<Importo>11.00</Importo><DatiIVA><Aliquota>10.00</Aliquota></DatiIVA></DatiBeniServizi></FatturaElettronicaBody>
</n:FatturaElettronicaSemplificata>"""
        d = xml_sdi.leggi(x)
        c = d["corpi"][0]
        self.assertEqual((d["cedente"]["nome"], d["cliente"]["piva"]), ("Bar", NOI))
        self.assertEqual([str(c[k]) for k in ("imponibile", "imposta", "totale")], ["10.00", "1.00", "11.00"])

    def test_autenticita(self):
        f = ("IT1_1.xml", fattura())
        self.assertTrue(messaggi.apri(busta(f))["autentico"])
        for raw in (busta(f, certificata=False), busta(f, mittente="x@pec.altro.it"),
                    busta(f, mittente="x@finto-fatturapa.it")):
            self.assertFalse(messaggi.apri(raw)["autentico"])


class TestArchivio(Base):
    def test_fattura_completa(self):
        n = "IT09876543217_1.xml.p7m"
        r = self.aggiorna(Casella({5: busta((n, firma(fattura())), ("IT09876543217_1_MT_001.xml", metadati(n)))}))
        self.assertEqual(r, {"letti": 1, "nuove": 1, "errori": 0, "rimasti": 0})
        f, = self.fatture()
        self.assertEqual((f["id_sdi"], f["data_ricezione"], f["propria"], f["per_noi"], f["totale"]),
                         ("111", "2026-02-11", 0, 1, "122.00"))
        self.assertTrue((archivio.cartella() / f["file"]).is_file())

    def test_niente_doppioni(self):
        x = busta(("a.xml", fattura()))
        c = Casella({1: x})
        self.aggiorna(c)
        self.assertEqual(self.aggiorna(c)["letti"], 0)
        self.assertEqual(c.scaricati, [1])
        # la casella rinumera i messaggi, e lo stesso file torna in una seconda PEC
        self.assertEqual(self.aggiorna(Casella({1: x, 2: x}, validita=b"8"))["nuove"], 0)
        self.assertEqual(len(self.fatture()), 1)

    def test_piu_fatture_note_credito_e_altri_clienti(self):
        due = fattura(numero="A")
        corpo = re.search(rb"<FatturaElettronicaBody>.*</FatturaElettronicaBody>", due, re.S).group(0).decode()
        self.aggiorna(Casella({1: busta(("a.xml", fattura(altri_corpi=corpo))), 2: busta(("n.xml", fattura("TD04", "NC1"))),
                               3: busta(("z.xml", fattura(numero="Z", cliente="99999999999"))),
                               4: busta(("p.xml", fattura("TD17", "TD17-1")))}))
        v = {f["numero"]: f for f in self.fatture()}
        self.assertEqual(set(v), {"FT/1", "A", "NC1", "Z", "TD17-1"})
        self.assertEqual((v["NC1"]["totale"], v["NC1"]["imposta"]), ("-122.00", "-22.00"))
        self.assertEqual((v["Z"]["per_noi"], v["TD17-1"]["propria"], v["FT/1"]["propria"]), (0, 1, 0))

    def test_scarti_errori_e_contraffatti(self):
        c = Casella({1: busta(("IT1_9_NS_001.xml", scarto())), 2: busta(("rotta.xml", b"<a><b></a>")),
                     3: busta(("falsa.xml", fattura()), certificata=False), 4: busta(("ok.xml", fattura(numero="OK")))})
        self.assertEqual(self.aggiorna(c), {"letti": 4, "nuove": 1, "errori": 1, "rimasti": 0})
        n = self.con.execute("SELECT * FROM sdi_notifiche").fetchone()
        self.assertEqual((n["sigla"], n["errori"]), ("NS", "00404 Fattura duplicata"))
        self.assertEqual([f["numero"] for f in self.fatture()], ["OK"])
        c.posta[2] = busta(("rotta.xml", fattura(numero="ORA")))  # quelli in errore vengono riprovati
        self.assertEqual(self.aggiorna(c), {"letti": 1, "nuove": 1, "errori": 0, "rimasti": 0})

    def test_interruzione_e_tempo(self):
        posta = {i: busta((f"{i}.xml", fattura(numero=str(i)))) for i in (1, 2, 3)}
        c = Casella(posta, guasto_dopo=1)
        with self.assertRaises(pec.ErrorePec):
            self.aggiorna(c)
        self.assertEqual((len(self.fatture()), c.uscita), (1, 1))
        self.assertIn("interrotto", archivio.stato(self.con)["errore"])
        self.assertEqual(self.aggiorna(Casella(posta), durata_max=-1)["rimasti"], 2)
        self.assertEqual(self.aggiorna(Casella(posta))["nuove"], 2)
        self.assertEqual(archivio.stato(self.con)["errore"], "")

    def test_anomalia_imprevista_non_ferma_il_resto(self):
        vero = archivio._fattura

        def rompi(con, nome, *a):
            vero(con, nome, *a)
            if nome == "1.xml":
                raise RuntimeError("imprevisto")
            return 1
        with mock.patch.object(archivio, "_fattura", rompi):
            r = self.aggiorna(Casella({i: busta((f"{i}.xml", fattura(numero=str(i)))) for i in (1, 2)}))
        self.assertEqual((r["errori"], r["nuove"]), (1, 1))
        self.assertEqual([f["numero"] for f in self.fatture()], ["2"])

    def test_scadenza(self):
        oggi = dt.date(2027, 6, 20)
        for v, atteso in (("2027-06-27", 7), ("2027-06-19", -1), ("", None), ("boh", None)):
            with mock.patch.dict(os.environ, {"PEC_PASSWORD_SCADENZA": v}):
                self.assertEqual(sincronizza.giorni_alla_scadenza(oggi), atteso)


class TestInviati(Base):
    def documento(self, numero, orig, stato="generato"):
        with self.con:
            s = self.con.execute("INSERT INTO td17_suppliers(denominazione, paese) VALUES (?, 'IE')", (numero,)).lastrowid
            i = self.con.execute("INSERT INTO td17_invoices(supplier_id, numero, data, data_ricezione) VALUES (?, ?, "
                                 "'2026-01-15', '2026-01-15')", (s, orig)).lastrowid
            return self.con.execute(
                "INSERT INTO td17_docs(invoice_id, tipo, anno, seq, numero, data, progressivo_invio, nome_file, xml, stato) "
                "VALUES (?, 'TD17', 2026, ?, ?, '2026-01-15', ?, 'x.xml', ?, ?)",
                (i, i, numero, str(i), fattura("TD17", numero), stato)).lastrowid

    def ritorno(self, numero, orig, totale="122.00"):
        c = f"<DatiFattureCollegate><IdDocumento>{orig}</IdDocumento><Data>2026-01-15</Data></DatiFattureCollegate>"
        return busta((f"{numero}.xml", fattura("TD17", numero, collegate=c, totale=totale)))

    def test_riconosciuti_e_segnati(self):
        a, b, c, d = (self.documento(f"TD17-{i}", f"INV-{i}") for i in range(1, 5))
        self.aggiorna(Casella({1: self.ritorno("TD17-1", "INV-1"), 2: self.ritorno("vecchio", "INV-2"),
                               3: self.ritorno("TD17-3", "INV-3"), 4: self.ritorno("TD17-3bis", "INV-3"),
                               5: self.ritorno("TD17-4", "INV-4", "99.00")}))
        v = {x["doc"]["id"]: x for x in archivio.confronta_inviati(self.con)}
        self.assertEqual({k: (x["ok"], x["ripetuto"]) for k, x in v.items()},
                         {a: (True, False), b: (True, False), c: (False, True), d: (False, False)})
        self.assertEqual(archivio.registra_esiti(self.con), 2)
        self.assertEqual(archivio.registra_esiti(self.con), 0)
        stati = dict(self.con.execute("SELECT id, stato FROM td17_docs").fetchall())
        self.assertEqual(stati, {a: "consegnato", b: "consegnato", c: "generato", d: "generato"})


class TestPagine(Base):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from tiktok_shopify_reconcile.web.app import app
        self.c = TestClient(app)

    def token(self):
        return re.search(r'name="csrf" value="([^"]+)"', self.c.get("/fatture-ricevute").text).group(1)

    def test_giro_completo(self):
        self.assertIn("ricevute dal 01/01/2026", self.c.get("/fatture-ricevute").text)
        self.assertEqual(self.c.get("/fatture-ricevute/1").status_code, 404)
        alleg = ("<Allegati><NomeAttachment>pagina.html</NomeAttachment><Attachment>"
                 + base64.b64encode(b"<script>").decode() + "</Attachment></Allegati>")
        casella = Casella({1: busta(("a.xml.p7m", firma(fattura(allegato=alleg)))), 2: busta(("n.xml", fattura("TD04", "NC1"))),
                           3: busta(("IT1_9_NS_001.xml", scarto()))})
        with mock.patch.object(pec, "apri", return_value=casella):
            self.assertNotEqual(self.c.post("/fatture-ricevute/aggiorna", follow_redirects=False).status_code, 200)
            self.assertEqual(casella.scaricati, [])  # senza token non parte
            r = self.c.post("/fatture-ricevute/aggiorna", data={"csrf": self.token()})
        self.assertIn("Fatture nuove: 2", r.text)
        for atteso in ("Fornitore Prova Srl", "NC1", "Scarto", "Fattura duplicata"):
            self.assertIn(atteso, r.text)
        fid = self.fatture()[0]["id"]
        d = self.c.get(f"/fatture-ricevute/{fid}").text
        self.assertIn("pagina.html", d)
        self.assertNotIn("<script>alert(1)", d)
        self.assertTrue(self.c.get(f"/fatture-ricevute/{fid}/xml").content.startswith(b"<?xml"))
        self.assertEqual(self.c.get(f"/fatture-ricevute/{fid}/originale").content[:1], b"\x30")
        a = self.c.get(f"/fatture-ricevute/{fid}/allegato/0")
        self.assertEqual((a.content, a.headers["content-type"]), (b"<script>", "application/octet-stream"))
        self.assertIn("attachment", a.headers["content-disposition"])
        self.assertEqual(self.c.get(f"/fatture-ricevute/{fid}/allegato/1").status_code, 404)
        self.assertIn("Nessuna fattura con questi filtri", self.c.get("/fatture-ricevute?q=inesistente").text)
        for v in ("proprie", "altre", "tutte", "boh"):
            self.assertEqual(self.c.get(f"/fatture-ricevute?vista={v}&anno=2026").status_code, 200)

    def test_errore_pec_e_scadenza(self):
        with mock.patch.object(pec, "apri", side_effect=pec.ErrorePec("password scaduta")):
            r = self.c.post("/fatture-ricevute/aggiorna", data={"csrf": self.token()})
        self.assertIn("password scaduta", r.text)
        self.assertIn("Ultimo aggiornamento non riuscito", self.c.get("/fatture-ricevute").text)
        domani = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        with mock.patch.dict(os.environ, {"PEC_PASSWORD_SCADENZA": domani}):
            self.assertIn("scade tra 1 giorni", self.c.get("/fatture-ricevute").text)


if __name__ == "__main__":
    unittest.main()
