"""Controllo delle fatture già registrate (doppioni).

Due criteri:
- stesso file: impronta SHA-256 identica a quella di un allegato già salvato;
- stessa fattura: stesso numero e data di una fattura dello stesso fornitore, riconosciuto
  anche se registrato due volte in anagrafica (stessa partita IVA o stessa denominazione).
"""
import hashlib
import re
import sqlite3


def impronta(dati: bytes) -> str:
    return hashlib.sha256(dati).hexdigest()


def norm_numero(s: str | None) -> str:
    """'INV-00123' e 'inv 00123' sono lo stesso numero."""
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def norm_id(s: str | None) -> str:
    """Identificativo fiscale senza separatori e senza prefisso paese: 'IE 3347697KH' -> '3347697KH'."""
    n = re.sub(r"[^A-Z0-9]", "", (s or "").upper())
    if len(n) > 4 and n[:2].isalpha():
        n = n[2:]
    return n


def norm_nome(s: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split())


def cerca(con: sqlite3.Connection, *, sha256: str | None = None, numero: str | None = None,
          data: str | None = None, fornitore_id: int | None = None, id_codice: str | None = None,
          denominazione: str | None = None, escludi_id: int | None = None) -> list[dict]:
    """Fatture già registrate che coincidono con quella indicata.
    Ogni risultato: id, numero, data, fornitore, motivo."""
    trovate: dict[int, dict] = {}

    def aggiungi(r, motivo):
        if escludi_id is not None and r["id"] == escludi_id:
            return
        voce = trovate.setdefault(r["id"], {"id": r["id"], "numero": r["numero"], "data": r["data"],
                                            "fornitore": r["denominazione"], "motivi": []})
        if motivo not in voce["motivi"]:
            voce["motivi"].append(motivo)

    sql = ("SELECT i.id, i.numero, i.data, i.supplier_id, s.denominazione, s.id_codice "
           "FROM td17_invoices i JOIN td17_suppliers s ON s.id = i.supplier_id ")
    if sha256:
        for r in con.execute(sql + "WHERE i.allegato_sha256 = ?", (sha256,)):
            aggiungi(r, "stesso file già caricato")

    num = norm_numero(numero)
    if num and data:
        idc, nome = norm_id(id_codice), norm_nome(denominazione)
        for r in con.execute(sql + "WHERE i.data = ?", (data,)):
            if norm_numero(r["numero"]) != num:
                continue
            stesso_fornitore = (
                (fornitore_id is not None and r["supplier_id"] == fornitore_id)
                or (idc and norm_id(r["id_codice"]) == idc)
                or (nome and norm_nome(r["denominazione"]) == nome)
            )
            nessun_fornitore = fornitore_id is None and not idc and not nome
            if stesso_fornitore or nessun_fornitore:
                aggiungi(r, "stesso numero e data" + ("" if stesso_fornitore else " (fornitore da verificare)"))

    out = list(trovate.values())
    for v in out:
        v["motivo"] = ", ".join(v.pop("motivi"))
    return out
