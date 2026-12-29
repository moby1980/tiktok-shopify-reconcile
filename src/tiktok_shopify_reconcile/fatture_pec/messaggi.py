"""Allegati SDI contenuti in un messaggio PEC."""
from __future__ import annotations

import email
import email.utils
from email.message import Message

DOMINIO_SDI = "fatturapa.it"
IGNORA = {"daticert.xml", "smime.p7s", "postacert.eml"}


def _dominio(intestazione) -> str:
    return email.utils.parseaddr(str(intestazione or ""))[1].rsplit("@", 1)[-1].lower()


def _da_sdi(dominio: str) -> bool:
    return dominio == DOMINIO_SDI or dominio.endswith("." + DOMINIO_SDI)


def apri(raw: bytes) -> dict:
    """Data, oggetto e allegati XML/P7M. 'autentico' solo se è posta certificata spedita dallo SDI.

    Il gestore PEC racchiude il messaggio originale in una busta: il mittente che conta è quello interno.
    """
    m = email.message_from_bytes(raw)
    interno: Message | None = None
    allegati = []
    for p in m.walk():
        if p.get_content_type() == "message/rfc822":
            sotto = p.get_payload()
            if interno is None and isinstance(sotto, list) and sotto:
                interno = sotto[0]
            continue
        nome = (p.get_filename() or "").strip()
        if p.is_multipart() or not nome or nome.lower() in IGNORA:
            continue
        if nome.lower().endswith((".xml", ".p7m")):
            allegati.append((nome, p.get_payload(decode=True) or b""))
    try:
        data = email.utils.parsedate_to_datetime(m["Date"]).astimezone().date().isoformat()
    except (TypeError, ValueError):
        data = ""
    certificata = str(m.get("X-Trasporto") or "").strip().lower() == "posta-certificata"
    mitt = _dominio(interno["From"]) if interno is not None else ""
    return {"data": data, "autentico": certificata and _da_sdi(mitt), "allegati": allegati}
