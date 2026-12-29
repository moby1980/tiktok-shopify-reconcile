"""Archivio delle fatture emesse (tabella ``fc_fatture``).

Stati: bozza -> emessa (numero assegnato, XML pronto) -> in_invio -> inviata -> consegnata | non_recapitata | scartata.
Il numero viene dalla stessa sequenza delle vecchie fatture PDF (``invoice_sequence``), così non può ripetersi.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

from tiktok_shopify_reconcile import receipt_build as rb
from tiktok_shopify_reconcile.receipt_invoice import format_invoice_progressivo
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.td17 import db

from . import documento as T
from . import openapi

STATI = {"bozza": ("Bozza", ""), "emessa": ("Da inviare", "warn"), "in_invio": ("Invio da verificare", "err"),
         "inviata": ("Inviata, in attesa", "info"), "consegnata": ("Consegnata", "ok"),
         "non_recapitata": ("Emessa, non recapitata", "warn"), "scartata": ("Scartata", "err")}
MODIFICABILI = ("bozza", "emessa", "scartata")
VALIDE = ("consegnata", "non_recapitata")
CAMPI = ("privato", "denominazione", "nome", "cognome", "piva", "cf", "indirizzo", "cap", "comune", "provincia",
         "codice_destinatario", "pec", "data", "causale", "pagamento", "ivati")
IMPOSTAZIONI = ("fc_regime", "fc_rea_ufficio", "fc_rea_numero", "fc_capitale", "fc_socio_unico", "fc_liquidazione",
                "fc_iban")

SCHEMA = """
CREATE TABLE IF NOT EXISTS fc_fatture (
    id INTEGER PRIMARY KEY,
    tipo TEXT NOT NULL DEFAULT 'TD01',
    stato TEXT NOT NULL DEFAULT 'bozza',
    shopify_order_id INTEGER,
    ordine TEXT,
    collegata_id INTEGER REFERENCES fc_fatture(id),
    collegata_numero TEXT, collegata_data TEXT,
    privato INTEGER NOT NULL DEFAULT 0,
    denominazione TEXT, nome TEXT, cognome TEXT, piva TEXT, cf TEXT,
    indirizzo TEXT, cap TEXT, comune TEXT, provincia TEXT, codice_destinatario TEXT, pec TEXT,
    data TEXT, data_operazione TEXT, causale TEXT, pagamento TEXT,
    ivati INTEGER NOT NULL DEFAULT 1,
    righe TEXT NOT NULL DEFAULT '[]',
    anno INTEGER, seq INTEGER, numero TEXT,
    progressivo_invio TEXT, nome_file TEXT, xml BLOB,
    uuid TEXT, uuid_vecchi TEXT NOT NULL DEFAULT '[]', sdi_id TEXT, nota TEXT, inviata_il TEXT,
    prova_uuid TEXT, prova_esito TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (anno, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_fc_ordine ON fc_fatture(shopify_order_id)
    WHERE shopify_order_id IS NOT NULL AND tipo = 'TD01';
"""


class Errore(ValueError):
    pass


def connect() -> sqlite3.Connection:
    con = db.connect()
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_fc_ordine'").fetchone():
        con.executescript(SCHEMA)
    ensure_extended_schema(con)
    con.commit()
    return con


def carica(con, fid: int) -> dict | None:
    r = con.execute("SELECT * FROM fc_fatture WHERE id = ?", (fid,)).fetchone()
    if not r:
        return None
    f = dict(r)
    f["righe"] = json.loads(f["righe"])
    return f


def pulisci(campi: dict) -> dict:
    """Normalizza i dati del modulo: 'IT 0123…' -> '0123…', maiuscole, spazi."""
    f = {k: str(campi.get(k) or "").strip() for k in CAMPI}
    f["privato"], f["ivati"] = int(bool(campi.get("privato"))), int(bool(campi.get("ivati")))
    for k in ("piva", "cf", "cap", "codice_destinatario"):
        f[k] = "".join(f[k].split()).upper()
    f["piva"] = f["piva"].removeprefix("IT")
    f["provincia"] = f["provincia"].upper()
    if f["privato"]:
        f["piva"] = f["denominazione"] = ""
    else:
        f["nome"] = f["cognome"] = ""
    return f


def salva(con, fid: int | None, campi: dict, righe: list[dict], **extra) -> int:
    f = pulisci(campi)
    f["righe"] = json.dumps(righe, ensure_ascii=False)
    f.update(extra)
    with con:
        if fid is None:
            cur = con.execute(f"INSERT INTO fc_fatture({', '.join(f)}) VALUES ({', '.join('?' * len(f))})", list(f.values()))
            return cur.lastrowid
        # una fattura già numerata torna da rigenerare: l'XML vecchio non deve poter partire
        n = con.execute(f"UPDATE fc_fatture SET {', '.join(k + ' = ?' for k in f)}, xml = NULL, prova_uuid = NULL, "
                        "prova_esito = NULL, stato = CASE stato WHEN 'emessa' THEN 'bozza' ELSE stato END, "
                        "updated_at = datetime('now') WHERE id = ? AND stato IN ('bozza', 'emessa', 'scartata')",
                        [*f.values(), fid]).rowcount
        if not n:
            raise Errore("Questa fattura è già stata inviata e non si può modificare: serve una nota di credito.")
    return fid


def da_ordine(con, oid: int) -> dict:
    """Dati di partenza presi dall'ordine Shopify. P.IVA, codice fiscale e recapiti li indica l'utente."""
    o = con.execute("SELECT * FROM shopify_orders WHERE shopify_order_id = ?", (oid,)).fetchone()
    if not o:
        raise Errore("Ordine non trovato.")
    o = dict(o)
    gia = con.execute("SELECT id FROM fc_fatture WHERE shopify_order_id = ? AND tipo = 'TD01'", (oid,)).fetchone()
    if gia:
        raise Errore(f"Per questo ordine c'è già una fattura (scheda {gia[0]}).")
    if (o.get("financial_status") or "").lower() in ("voided", "refunded"):
        raise Errore("L'ordine risulta annullato o rimborsato.")
    paese = (o.get("billing_country") or "IT").strip().upper()
    if paese not in ("IT", "ITALY", "ITALIA"):
        raise Errore(f"Cliente estero ({paese}): per ora l'hub emette solo fatture a clienti italiani.")
    doc = rb.load_receipt_document(con, oid, regiva_number=0, regiva_year=int(str(o.get("order_date") or "2026")[:4]))
    righe = [{"descrizione": x.description, "quantita": f"{x.quantity:g}",
              "prezzo": f"{(x.line_gross / x.quantity if x.line_gross < 0 else x.unit_gross):.2f}", "aliquota": "22"}
             for x in doc.lines if x.line_gross]
    totale = T.r2(T.D(o.get("total_sales")))
    if not righe or T.calcola(righe, True)["totale"] != totale:
        # articoli, sconti e spedizione non danno il pagato: meglio una riga sola con l'importo giusto
        righe = [{"descrizione": f"Ordine {doc.order_label}", "quantita": "1", "prezzo": str(totale), "aliquota": "22"}]
    azienda = (o.get("billing_company") or "").strip()
    nome, _, cognome = (o.get("customer_name") or "").strip().partition(" ")
    f = {"tipo": "TD01", "shopify_order_id": oid, "ordine": doc.order_label, "privato": 0 if azienda else 1,
            "denominazione": azienda, "nome": nome, "cognome": cognome,
            "indirizzo": " ".join(x for x in (o.get("billing_address1"), o.get("billing_address2")) if x),
            "cap": str(o.get("billing_zip") or "").strip("' "), "comune": o.get("billing_city") or "",
            "provincia": (o.get("billing_province") or "").removeprefix("IT-"),
            "data": dt.date.today().isoformat(), "data_operazione": str(o.get("paid_at") or o.get("order_date") or "")[:10],
            "causale": f"Ordine {doc.order_label}", "pagamento": "", "ivati": 1, "righe": righe}
    r = con.execute("SELECT * FROM receipts WHERE shopify_order_id = ? AND invoice_number IS NOT NULL", (oid,)).fetchone()
    if r and "invoice_vat_number" in r.keys() and r["invoice_vat_number"]:  # dati già scritti per la vecchia fattura PDF
        f["privato"] = 0
        for campo, col in (("denominazione", "company_name"), ("piva", "vat_number"), ("indirizzo", "street"),
                           ("cap", "cap"), ("comune", "city"), ("provincia", "province"), ("pec", "pec"),
                           ("codice_destinatario", "codice_univoco")):
            f[campo] = r[f"invoice_{col}"] or f.get(campo) or ""
    return f


def nota_credito(con, fid: int) -> int:
    f = carica(con, fid)
    if not f or f["tipo"] != "TD01" or f["stato"] not in VALIDE:
        raise Errore("La nota di credito si fa su una fattura accettata dallo SDI.")
    aperta = con.execute("SELECT id FROM fc_fatture WHERE collegata_id = ? AND stato = 'bozza' AND numero IS NULL",
                         (fid,)).fetchone()
    if aperta:
        return aperta[0]
    f["data"], f["causale"] = dt.date.today().isoformat(), f"Storno fattura {f['numero']} del {f['data']}"
    return salva(con, None, f, f["righe"], tipo="TD04", collegata_id=fid, collegata_numero=f["numero"],
                 collegata_data=carica(con, fid)["data"], ordine=f["ordine"], data_operazione=f["data"])


def _stornato(con, fid: int, escluso: int) -> T.Decimal:
    tot = T.Decimal(0)
    for r in con.execute("SELECT righe, ivati FROM fc_fatture WHERE collegata_id = ? AND id <> ? AND numero IS NOT NULL "
                         "AND stato <> 'scartata'", (fid, escluso)):
        tot += T.calcola(json.loads(r["righe"]), bool(r["ivati"]))["totale"]
    return tot


def emetti(con, fid: int) -> dict:
    """Assegna il numero (o conserva quello già assegnato) e genera l'XML."""
    con.execute("BEGIN IMMEDIATE")
    try:
        f, s = carica(con, fid), db.get_settings(con)
        if not f or f["stato"] not in MODIFICABILI:
            raise Errore("Fattura già inviata.")
        errori = T.controlla(s, f, f["righe"])
        if errori:
            raise Errore(" ".join(errori))
        if f["tipo"] == "TD04":
            orig = carica(con, f["collegata_id"])
            massimo = T.calcola(orig["righe"], bool(orig["ivati"]))["totale"] - _stornato(con, orig["id"], fid)
            if T.calcola(f["righe"], bool(f["ivati"]))["totale"] > massimo:
                raise Errore(f"La nota di credito supera quanto resta da stornare ({massimo} EUR).")
        anno = int(f["data"][:4])
        ric = None
        if f["tipo"] == "TD01" and f["shopify_order_id"]:
            ric = con.execute("SELECT * FROM receipts WHERE shopify_order_id = ?", (f["shopify_order_id"],)).fetchone()
        if f["numero"]:
            if f["anno"] != anno:
                raise Errore(f"Il numero {f['numero']} è già assegnato: la data deve restare nel {f['anno']}.")
            seq = f["seq"]
        elif ric and ric["invoice_number"] is not None:  # il cliente ha già un PDF con questo numero
            seq = int(ric["invoice_number"])
            if int(ric["invoice_year"]) != anno:
                raise Errore(f"L'ordine ha già il numero {format_invoice_progressivo(ric['invoice_year'], seq)}: "
                             f"la data deve essere nel {ric['invoice_year']}.")
        else:
            # non peek_next_invoice_number: aggiorna lo schema e chiuderebbe la transazione a metà
            seq = 1 + max(con.execute(q, (anno,)).fetchone()[0] or 0 for q in (
                "SELECT MAX(last_number) FROM invoice_sequence WHERE year = ?",
                "SELECT MAX(invoice_number) FROM receipts WHERE invoice_year = ?",
                "SELECT MAX(seq) FROM fc_fatture WHERE anno = ?"))
            if con.execute("SELECT 1 FROM fc_fatture WHERE anno = ? AND data > ? AND numero IS NOT NULL",
                           (anno, f["data"])).fetchone():
                raise Errore("Esiste già una fattura numerata con data successiva: usare la stessa data o una più recente.")
            con.execute("INSERT INTO invoice_sequence(year, last_number) VALUES (?, ?) "
                        "ON CONFLICT(year) DO UPDATE SET last_number = MAX(last_number, excluded.last_number)", (anno, seq))
        numero = format_invoice_progressivo(anno, seq)
        prog = int(s["progressivo_invio_next"] or "1")
        db.set_setting(con, "progressivo_invio_next", str(prog + 1))
        progressivo = f"{prog:05d}"
        xml = T.build_xml(s, f, f["righe"], numero, progressivo)
        problemi = T.valida_xsd(xml)
        if problemi:
            raise Errore("XML non conforme allo schema: " + "; ".join(problemi[:3]))
        con.execute("UPDATE fc_fatture SET stato = 'emessa', anno = ?, seq = ?, numero = ?, progressivo_invio = ?, "
                    "nome_file = ?, xml = ?, prova_uuid = NULL, prova_esito = NULL, updated_at = datetime('now') "
                    "WHERE id = ?", (anno, seq, numero, progressivo, T.nome_file(s, progressivo), xml, fid))
        if ric:
            con.execute("UPDATE receipts SET invoice_year = ?, invoice_number = ? WHERE id = ?", (anno, seq, ric["id"]))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return carica(con, fid)


def elimina(con, fid: int) -> None:
    """Bozza, oppure ultimo numero mai trasmesso: in quel caso il numero torna libero."""
    con.execute("BEGIN IMMEDIATE")
    try:
        f = carica(con, fid)
        if not f or f["stato"] not in ("bozza", "emessa") or f["uuid"] or f["uuid_vecchi"] != "[]":
            raise Errore("Una fattura trasmessa non si può eliminare.")
        if f["numero"]:
            ultimo = con.execute("SELECT last_number FROM invoice_sequence WHERE year = ?", (f["anno"],)).fetchone()
            pdf = con.execute("SELECT 1 FROM receipts WHERE shopify_order_id = ? AND invoice_pdf_relpath IS NOT NULL",
                              (f["shopify_order_id"],)).fetchone()
            if pdf:
                pass  # il numero resta alla fattura PDF già esistente
            elif ultimo and ultimo[0] == f["seq"]:
                con.execute("UPDATE receipts SET invoice_year = NULL, invoice_number = NULL WHERE shopify_order_id = ?",
                            (f["shopify_order_id"],))
                con.execute("UPDATE invoice_sequence SET last_number = ? WHERE year = ?", (f["seq"] - 1, f["anno"]))
            else:
                raise Errore("Ci sono numeri successivi: eliminarla lascerebbe un buco. Correggerla e riusarla.")
        con.execute("DELETE FROM fc_fatture WHERE id = ?", (fid,))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


# --------------------------------------------------------------------------
# Invio
# --------------------------------------------------------------------------

def prova(con, fid: int) -> str:
    """Invio all'ambiente di prova: non arriva allo SDI e non cambia lo stato della fattura."""
    f = carica(con, fid)
    if not f or not f["xml"]:
        raise Errore("Prima generare l'XML.")
    uuid = openapi.invia("prova", f["xml"])
    with con:
        con.execute("UPDATE fc_fatture SET prova_uuid = ?, prova_esito = 'accettata da Openapi' WHERE id = ?", (uuid, fid))
    return uuid


def invia(con, fid: int) -> None:
    """Invio reale. Lo stato «in_invio» è salvato prima della chiamata: un secondo clic non spedisce di nuovo."""
    with con:
        n = con.execute("UPDATE fc_fatture SET stato = 'in_invio', nota = NULL, updated_at = datetime('now') "
                        "WHERE id = ? AND stato = 'emessa' AND xml IS NOT NULL", (fid,)).rowcount
    if not n:
        raise Errore("Fattura non pronta per l'invio, oppure già inviata.")
    f = carica(con, fid)
    try:
        uuid = openapi.invia("reale", f["xml"])
    except openapi.EsitoIncerto as e:
        with con:
            con.execute("UPDATE fc_fatture SET nota = ? WHERE id = ?", (str(e), fid))
        raise
    except openapi.ErroreOpenapi as e:
        with con:
            con.execute("UPDATE fc_fatture SET stato = 'emessa', nota = ? WHERE id = ?", (str(e), fid))
        raise
    _partita(con, f, uuid)


def _partita(con, f: dict, uuid: str) -> None:
    with con:
        con.execute("UPDATE fc_fatture SET stato = 'inviata', uuid = ?, nota = NULL, inviata_il = ?, "
                    "updated_at = datetime('now') WHERE id = ? AND stato = 'in_invio'",
                    (uuid, dt.date.today().isoformat(), f["id"]))


def verifica_invio(con, fid: int) -> bool:
    """Dopo un invio interrotto chiede a Openapi se la fattura è arrivata. True = arrivata."""
    f = carica(con, fid)
    if not f or f["stato"] != "in_invio":
        raise Errore("Non c'è un invio da verificare.")
    vecchi = set(json.loads(f["uuid_vecchi"]))
    trovati = [u for u in openapi.cerca("reale", db.get_settings(con)["azienda_piva"].strip(), f["numero"])
               if u not in vecchi]
    if len(trovati) > 1:
        raise Errore("Su Openapi ci sono più fatture con questo numero: controllare dalla loro console prima di proseguire.")
    if trovati:
        _partita(con, f, trovati[0])
        return True
    with con:
        con.execute("UPDATE fc_fatture SET stato = 'emessa', nota = 'Verificato: l''invio precedente non era arrivato.' "
                    "WHERE id = ? AND stato = 'in_invio'", (fid,))
    return False


def aggiorna_esito(con, fid: int) -> str:
    f = carica(con, fid)
    if not f or not f["uuid"] or f["stato"] not in ("inviata", "non_recapitata"):
        raise Errore("Nessun esito da chiedere.")
    r = openapi.esito("reale", f["uuid"])
    if r["stato"] == "inviata":
        r["stato"] = f["stato"]
    vecchi = json.loads(f["uuid_vecchi"])
    uuid = f["uuid"]
    if r["stato"] == "scartata":  # si corregge e si rimanda con lo stesso numero
        vecchi, uuid = vecchi + [uuid], None
    with con:
        con.execute("UPDATE fc_fatture SET stato = ?, uuid = ?, uuid_vecchi = ?, sdi_id = COALESCE(?, sdi_id), nota = ?, "
                    "updated_at = datetime('now') WHERE id = ?",
                    (r["stato"], uuid, json.dumps(vecchi), r["sdi_id"], r["nota"] or None, fid))
    return r["stato"]


def solo_pdf(con) -> list[dict]:
    """Ordini con una vecchia fattura PDF ma senza fattura elettronica."""
    return [dict(r) for r in con.execute(
        "SELECT r.shopify_order_id, r.order_name, r.invoice_year, r.invoice_number, r.invoice_pdf_relpath, r.total_gross, "
        "r.id AS receipt_id FROM receipts r WHERE r.invoice_number IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM fc_fatture f WHERE f.shopify_order_id = r.shopify_order_id AND f.tipo = 'TD01') "
        "ORDER BY r.invoice_year, r.invoice_number")]
