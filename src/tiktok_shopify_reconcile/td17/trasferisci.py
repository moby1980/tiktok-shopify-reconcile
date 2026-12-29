"""Trasferisce i dati del vecchio «generatore-td17» nel database dell'hub.

    python -m tiktok_shopify_reconcile.td17.trasferisci CARTELLA_DATI_VECCHIA [--solo-verifica]

I dati di origine sono aperti in sola lettura. Tabelle, numerazione, progressivo d'invio, XML e
allegati sono copiati identici e poi riconfrontati uno per uno: se qualcosa non torna, nel
database dell'hub non resta nulla. Non sovrascrive una sezione TD17 che contiene già dati.
"""
from __future__ import annotations

import hashlib
import shutil
import sqlite3
import sys
from pathlib import Path

from . import db

TABELLE = {"settings": "td17_settings", "suppliers": "td17_suppliers", "invoices": "td17_invoices",
           "invoice_lines": "td17_invoice_lines", "td17_docs": "td17_docs"}
CARTELLE = ("allegati", "importazioni")


class ErroreTrasferimento(Exception):
    pass


def _file(cartella: Path) -> dict[str, str]:
    return {p.relative_to(cartella).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in cartella.rglob("*") if p.is_file()}


def _colonne(con: sqlite3.Connection, tabella: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({tabella})")]


def _righe(con: sqlite3.Connection, tabella: str, colonne: list[str]) -> list[tuple]:
    return sorted((tuple(r) for r in con.execute(f"SELECT {', '.join(colonne)} FROM {tabella}")), key=repr)


def _apri_origine(origine: Path) -> sqlite3.Connection:
    f = origine / "td17.sqlite3"
    if not f.is_file():
        raise ErroreTrasferimento(f"Database non trovato: {f}")
    return sqlite3.connect(f"{f.resolve().as_uri()}?mode=ro", uri=True)


def _confronta(src: sqlite3.Connection, dst: sqlite3.Connection, origine: Path) -> dict[str, int]:
    conteggi = {}
    for a, b in TABELLE.items():
        col = _colonne(src, a)
        ra, rb = _righe(src, a, col), _righe(dst, b, col)
        if ra != rb:
            raise ErroreTrasferimento(f"La tabella {a} non coincide ({len(ra)} righe contro {len(rb)}).")
        conteggi[a] = len(ra)
    for nome in CARTELLE:
        fa, fb = _file(origine / nome), _file(db.data_dir() / "td17" / nome)
        if fa != fb:
            raise ErroreTrasferimento(f"I file in «{nome}» non coincidono ({len(fa)} contro {len(fb)}).")
        conteggi[f"file {nome}"] = len(fa)
    return conteggi


def verifica(origine: Path) -> dict[str, int]:
    src, dst = _apri_origine(origine), db.connect()
    try:
        return _confronta(src, dst, origine)
    finally:
        src.close()
        dst.close()


def trasferisci(origine: Path) -> dict[str, int]:
    src, dst = _apri_origine(origine), db.connect()
    creati: list[Path] = []
    try:
        dst.execute("BEGIN IMMEDIATE")
        for b in TABELLE.values():
            if dst.execute(f"SELECT 1 FROM {b} LIMIT 1").fetchone():
                raise ErroreTrasferimento(f"La sezione TD17 dell'hub contiene già dati ({b}): non trasferisco nulla.")
        for nome in CARTELLE:
            dest = db.data_dir() / "td17" / nome
            if dest.exists() and _file(dest):
                raise ErroreTrasferimento(f"La cartella {dest} contiene già file: non trasferisco nulla.")
        for a, b in TABELLE.items():
            col = _colonne(src, a)
            mancano = set(col) - set(_colonne(dst, b))
            if mancano:
                raise ErroreTrasferimento(f"Colonne sconosciute in {a}: {', '.join(sorted(mancano))}")
            dst.executemany(f"INSERT INTO {b} ({', '.join(col)}) VALUES ({', '.join('?' * len(col))})",
                            src.execute(f"SELECT {', '.join(col)} FROM {a}").fetchall())
        for nome in CARTELLE:
            if (origine / nome).is_dir():
                dest = db.data_dir() / "td17" / nome
                creati.append(dest)
                shutil.copytree(origine / nome, dest, dirs_exist_ok=True)
        conteggi = _confronta(src, dst, origine)
        dst.commit()
        return conteggi
    except BaseException:
        dst.rollback()
        for d in creati:  # erano vuote: contengono solo copie appena fatte
            shutil.rmtree(d, ignore_errors=True)
        raise
    finally:
        src.close()
        dst.close()


def main(argv: list[str]) -> int:
    percorsi = [a for a in argv if not a.startswith("--")]
    if len(percorsi) != 1:
        print(__doc__)
        return 1
    try:
        c = (verifica if "--solo-verifica" in argv else trasferisci)(Path(percorsi[0]))
    except ErroreTrasferimento as e:
        print(f"ERRORE: {e}")
        return 1
    print(f"Dati identici in {db.db_path()}:")
    for k, v in c.items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
