"""Dati della sezione TD17: tabelle ``td17_*`` nel database dell'hub, file in ``data/td17/``."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

_DOCS = """
CREATE TABLE IF NOT EXISTS td17_docs (
    id                INTEGER PRIMARY KEY,
    invoice_id        INTEGER NOT NULL UNIQUE REFERENCES td17_invoices(id),
    tipo              TEXT NOT NULL DEFAULT 'TD17',
    anno              INTEGER NOT NULL,
    seq               INTEGER NOT NULL,
    numero            TEXT NOT NULL,
    data              TEXT NOT NULL,
    progressivo_invio TEXT NOT NULL,
    nome_file         TEXT NOT NULL,
    xml               BLOB NOT NULL,
    stato             TEXT NOT NULL DEFAULT 'generato',
    sdi_id            TEXT,
    sdi_data          TEXT,
    sdi_note          TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (tipo, anno, seq)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS td17_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS td17_suppliers (
    id              INTEGER PRIMARY KEY,
    denominazione   TEXT NOT NULL,
    paese           TEXT NOT NULL,
    id_codice       TEXT,
    codice_fiscale  TEXT,
    indirizzo       TEXT,
    numero_civico   TEXT,
    cap             TEXT,
    comune          TEXT,
    categoria       TEXT,
    natura_default  TEXT,
    aliquota_default TEXT,
    note            TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS td17_invoices (
    id              INTEGER PRIMARY KEY,
    supplier_id     INTEGER NOT NULL REFERENCES td17_suppliers(id),
    numero          TEXT NOT NULL,
    data            TEXT NOT NULL,
    data_ricezione  TEXT NOT NULL,
    data_operazione TEXT,
    valuta          TEXT NOT NULL DEFAULT 'EUR',
    cambio          TEXT NOT NULL DEFAULT '1',
    cambio_data     TEXT,
    descrizione     TEXT,
    allegato        TEXT,
    allegato_sha256 TEXT,
    note            TEXT,
    tipo            TEXT NOT NULL DEFAULT 'TD17',
    nota_credito    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (supplier_id, numero, data)
);
CREATE TABLE IF NOT EXISTS td17_invoice_lines (
    id          INTEGER PRIMARY KEY,
    invoice_id  INTEGER NOT NULL REFERENCES td17_invoices(id) ON DELETE CASCADE,
    ordine      INTEGER NOT NULL,
    descrizione TEXT NOT NULL,
    quantita    TEXT NOT NULL DEFAULT '1',
    prezzo      TEXT NOT NULL,
    aliquota    TEXT NOT NULL,
    natura      TEXT
);
""" + _DOCS

DEFAULT_SETTINGS = {
    # Azienda (CessionarioCommittente)
    "azienda_denominazione": "",
    "azienda_piva": "",
    "azienda_cf": "",
    "azienda_indirizzo": "",
    "azienda_numero_civico": "",
    "azienda_cap": "",
    "azienda_comune": "",
    "azienda_provincia": "",
    # Trasmissione
    "trasmittente_paese": "IT",
    "trasmittente_codice": "",          # vuoto = P.IVA azienda
    "codice_destinatario": "0000000",
    "pec_destinatario": "",
    "progressivo_invio_next": "1",
    # Regole documento
    "aliquota_default": "22.00",
    "numerazione_formato": "TD17/{anno}/{n:04d}",
    "numerazione_formato_td18": "TD18/{anno}/{n:04d}",
    "numerazione_formato_td19": "TD19/{anno}/{n:04d}",
    "regime_fiscale_fornitore": "RF18",
    "idcodice_fallback": "99999999999",
}


def db_path() -> Path:
    return Path(os.environ.get("TSR_DB", "data/reconcile.db"))


def data_dir() -> Path:
    return db_path().parent


def allegati_dir() -> Path:
    return data_dir() / "td17" / "allegati"


def importazioni_dir() -> Path:
    return data_dir() / "td17" / "importazioni"


def ensure_schema(con: sqlite3.Connection) -> None:
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'td17_docs'").fetchone():
        con.executescript(SCHEMA)
    elif "tipo" not in _colonne(con, "td17_docs"):
        _aggiungi_tipi(con)


def _colonne(con: sqlite3.Connection, tabella: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({tabella})")}


def _aggiungi_tipi(con: sqlite3.Connection) -> None:
    """Aggiorna un database che conosceva solo il TD17: tutto o niente.

    ``td17_docs`` va ricreata perché la numerazione diventa unica per tipo e anno.
    """
    con.execute("BEGIN IMMEDIATE")
    try:
        if "tipo" not in _colonne(con, "td17_docs"):  # può averlo già fatto un'altra connessione
            presenti = _colonne(con, "td17_invoices")
            if "tipo" not in presenti:
                con.execute("ALTER TABLE td17_invoices ADD COLUMN tipo TEXT NOT NULL DEFAULT 'TD17'")
            if "nota_credito" not in presenti:
                con.execute("ALTER TABLE td17_invoices ADD COLUMN nota_credito INTEGER NOT NULL DEFAULT 0")
            col = ", ".join(sorted(_colonne(con, "td17_docs")))
            con.execute("ALTER TABLE td17_docs RENAME TO td17_docs_prima")
            con.execute(_DOCS)
            con.execute(f"INSERT INTO td17_docs ({col}) SELECT {col} FROM td17_docs_prima")
            con.execute("DROP TABLE td17_docs_prima")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def chiave_numerazione(tipo: str) -> str:
    return "numerazione_formato" if tipo == "TD17" else f"numerazione_formato_{tipo.lower()}"


def connect() -> sqlite3.Connection:
    data_dir().mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    ensure_schema(con)
    return con


def get_settings(con: sqlite3.Connection) -> dict:
    s = dict(DEFAULT_SETTINGS)
    s.update({r["key"]: r["value"] for r in con.execute("SELECT key, value FROM td17_settings")})
    return s


def set_setting(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO td17_settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
