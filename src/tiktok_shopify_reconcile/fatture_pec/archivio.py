"""Archivio delle fatture ricevute: tabelle ``sdi_*`` nel database dell'hub, file in ``data/fatture_pec/``."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

from tiktok_shopify_reconcile.td17 import db
from tiktok_shopify_reconcile.td17.doppioni import norm_numero

from . import messaggi, xml_sdi

SCHEMA = """
CREATE TABLE IF NOT EXISTS sdi_messaggi (
    casella     TEXT NOT NULL,
    uidvalidity TEXT NOT NULL,
    uid         INTEGER NOT NULL,
    data        TEXT,
    esito       TEXT NOT NULL,          -- fattura | notifica | altro | errore
    dettaglio   TEXT,
    PRIMARY KEY (casella, uidvalidity, uid)
);
CREATE TABLE IF NOT EXISTS sdi_fatture (
    id             INTEGER PRIMARY KEY,
    sha256         TEXT NOT NULL,       -- del contenuto XML
    corpo          INTEGER NOT NULL,    -- un file può contenere più fatture
    file           TEXT NOT NULL,
    nome_file      TEXT NOT NULL,
    id_sdi         TEXT,
    data_ricezione TEXT,
    propria        INTEGER NOT NULL,    -- TD16-29 emessa dall'azienda verso sé stessa
    per_noi        INTEGER NOT NULL,
    fornitore      TEXT NOT NULL,
    paese          TEXT,
    piva           TEXT,
    tipo           TEXT NOT NULL,
    numero         TEXT NOT NULL,
    data           TEXT NOT NULL,
    divisa         TEXT NOT NULL,
    imponibile     TEXT NOT NULL,       -- con segno: negativi per le note di credito
    imposta        TEXT NOT NULL,
    totale         TEXT NOT NULL,
    collegate      TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (sha256, corpo)
);
CREATE INDEX IF NOT EXISTS idx_sdi_fatture_data ON sdi_fatture(data);
CREATE TABLE IF NOT EXISTS sdi_notifiche (
    id        INTEGER PRIMARY KEY,
    sha256    TEXT NOT NULL UNIQUE,
    file      TEXT NOT NULL,
    sigla     TEXT NOT NULL,
    id_sdi    TEXT NOT NULL,
    nome_file TEXT NOT NULL,
    data      TEXT,
    errori    TEXT
);
CREATE TABLE IF NOT EXISTS sdi_stato (chiave TEXT PRIMARY KEY, valore TEXT NOT NULL);
"""


def connect() -> sqlite3.Connection:
    con = db.connect()
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sdi_stato'").fetchone():
        con.executescript(SCHEMA)
    return con


def cartella() -> Path:
    return db.data_dir() / "fatture_pec"


def stato(con) -> dict:
    return {r["chiave"]: r["valore"] for r in con.execute("SELECT * FROM sdi_stato")}


def imposta_stato(con, **valori) -> None:
    for k, v in valori.items():
        con.execute("INSERT INTO sdi_stato VALUES (?, ?) ON CONFLICT(chiave) DO UPDATE SET valore = excluded.valore",
                    (k, str(v)))


def _salva_file(dati: bytes, nome: str, sha: str, data: str) -> str:
    pulito = re.sub(r"[^A-Za-z0-9._-]+", "_", nome)[-80:]
    rel = f"{(data or 'senza-data')[:4]}/{sha[:12]}_{pulito}"
    p = cartella() / rel
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(dati)
        tmp.replace(p)
    return rel


def registra(con, raw: bytes, piva: str, cf: str = "") -> tuple[str, str, int]:
    """Archivia un messaggio. Ritorna (esito, dettaglio, fatture nuove). Non fa commit."""
    m = messaggi.apri(raw)
    if not m["autentico"]:
        return "altro", "non è posta certificata inviata dallo SDI", 0
    letti, errori = [], []
    for nome, dati in m["allegati"]:
        try:
            letti.append((nome, dati, xml_sdi.leggi(dati)))
        except xml_sdi.FileNonLeggibile as e:
            errori.append(f"{nome}: {e}")
    if errori:  # niente a metà: il messaggio verrà riprovato
        return "errore", "; ".join(errori)[:500], 0
    id_per_file = {d["nome_file"].lower(): d["id_sdi"] for _, _, d in letti if d["genere"] == "metadati"}
    unico = next(iter(id_per_file.values())) if len(id_per_file) == 1 else None
    nuove = trovate = notifiche = 0
    for nome, dati, d in letti:
        if d["genere"] == "fattura":
            trovate += 1
            nuove += _fattura(con, nome, dati, d, m["data"], id_per_file.get(nome.lower()) or unico, piva, cf)
        elif d["genere"] == "notifica":
            notifiche += 1
            sha = hashlib.sha256(dati).hexdigest()
            con.execute("INSERT OR IGNORE INTO sdi_notifiche(sha256, file, sigla, id_sdi, nome_file, data, errori) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (sha, _salva_file(dati, nome, sha, m["data"]), d["sigla"], d["id_sdi"], d["nome_file"],
                         m["data"], d["errori"]))
    if trovate:
        return "fattura", "", nuove
    if notifiche:
        return "notifica", "", 0
    return "altro", "nessuna fattura né notifica riconosciuta: "[:500] + ", ".join(n for n, _ in m["allegati"])[:300], 0


def _fattura(con, nome, dati, d, ricezione, id_sdi, piva, cf) -> int:
    sha = hashlib.sha256(xml_sdi.estrai_xml(dati)).hexdigest()
    rel = _salva_file(dati, nome, sha, ricezione)
    ced, cli = d["cedente"], d["cliente"]
    nostri = {x for x in (piva.strip().upper(), cf.strip().upper()) if x}
    per_noi = bool(nostri & {cli["piva"], cli["cf"]})
    nuove = 0
    for i, c in enumerate(d["corpi"]):
        segno = -1 if c["tipo"] in xml_sdi.NOTE_CREDITO and c["totale"] > 0 else 1
        cur = con.execute(
            "INSERT OR IGNORE INTO sdi_fatture(sha256, corpo, file, nome_file, id_sdi, data_ricezione, propria, per_noi, "
            "fornitore, paese, piva, tipo, numero, data, divisa, imponibile, imposta, totale, collegate) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sha, i, rel, nome, id_sdi, ricezione, int(per_noi and c["tipo"] in xml_sdi.TIPI_PROPRI), int(per_noi),
             ced["nome"], ced["paese"], ced["piva"] or ced["cf"], c["tipo"], c["numero"], c["data"], c["divisa"],
             str(segno * c["imponibile"]), str(segno * c["imposta"]), str(segno * c["totale"]),
             json.dumps(c["collegate"], ensure_ascii=False)))
        nuove += cur.rowcount
    return nuove


def carica(con, fid: int) -> tuple[dict, dict, bytes] | None:
    """Riga di archivio, contenuto completo e XML di una fattura."""
    r = con.execute("SELECT * FROM sdi_fatture WHERE id = ?", (fid,)).fetchone()
    if not r:
        return None
    dati = (cartella() / r["file"]).read_bytes()
    d = xml_sdi.leggi(dati)
    return dict(r), {**d, "corpo": d["corpi"][r["corpo"]]}, xml_sdi.estrai_xml(dati)


# --------------------------------------------------------------------------
# Confronto con i TD17/18/19 generati nell'hub
# --------------------------------------------------------------------------

def confronta_inviati(con) -> list[dict]:
    """Documenti dell'hub ritornati dallo SDI, riconosciuti dalla fattura estera collegata (o dal loro numero)."""
    docs = []
    for r in con.execute("SELECT d.id, d.tipo, d.numero, d.data, d.stato, d.xml, d.invoice_id, i.numero AS orig, "
                         "i.data AS orig_data FROM td17_docs d JOIN td17_invoices i ON i.id = d.invoice_id"):
        d = dict(r)
        d["totale"] = str(xml_sdi.leggi(bytes(d.pop("xml")))["corpi"][0]["totale"])
        docs.append(d)
    trovati: dict[int, dict] = {}
    for f in con.execute("SELECT * FROM sdi_fatture WHERE propria = 1 ORDER BY data_ricezione, id"):
        coll = {(norm_numero(c["numero"]), c["data"]) for c in json.loads(f["collegate"])}
        stesso_tipo = [d for d in docs if d["tipo"] == f["tipo"]]
        cand = ([d for d in stesso_tipo if (norm_numero(d["orig"][:20]), d["orig_data"]) in coll]
                or [d for d in stesso_tipo if not coll and d["numero"] == f["numero"]])
        if len(cand) != 1:
            continue
        d = cand[0]
        v = trovati.setdefault(d["id"], {"doc": d, "sdi": []})
        v["sdi"].append({"id": f["id"], "id_sdi": f["id_sdi"], "numero": f["numero"], "data": f["data"],
                         "ricezione": f["data_ricezione"], "totale": f["totale"],
                         "uguale": xml_sdi.Decimal(f["totale"]) == xml_sdi.Decimal(d["totale"])})
    for v in trovati.values():
        v["ripetuto"] = len(v["sdi"]) > 1
        v["ok"] = not v["ripetuto"] and v["sdi"][0]["uguale"]
        v["da_segnare"] = v["ok"] and v["doc"]["stato"] != "consegnato"
    return sorted(trovati.values(), key=lambda v: v["doc"]["numero"])


def registra_esiti(con) -> int:
    """Segna «consegnato» i documenti ritornati dallo SDI una sola volta e con lo stesso totale."""
    n = 0
    with con:
        for v in confronta_inviati(con):
            if v["da_segnare"]:
                s = v["sdi"][0]
                n += con.execute("UPDATE td17_docs SET stato = 'consegnato', sdi_id = COALESCE(?, sdi_id), sdi_data = ?, "
                                 "updated_at = datetime('now') WHERE id = ? AND stato = ?",
                                 (s["id_sdi"], s["ricezione"] or None, v["doc"]["id"], v["doc"]["stato"])).rowcount
    return n
