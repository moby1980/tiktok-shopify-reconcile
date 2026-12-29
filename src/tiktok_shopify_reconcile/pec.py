"""Collegamento alla casella PEC (IMAP), in sola lettura.

    python -m tiktok_shopify_reconcile.pec

Prova l'accesso con i dati PEC_* del file .env e conta i messaggi. Non apre, non segna come
letto, non sposta e non elimina nulla, e non mostra mai la password.
"""
from __future__ import annotations

import imaplib
import os
import socket
import ssl
import sys

from tiktok_shopify_reconcile.shopify_api import load_env_file

TIMEOUT = 30
MITTENTE_SDI = "fatturapa.it"


class ErrorePec(Exception):
    """Problema di configurazione o di collegamento, con un messaggio per l'utente."""


def apri() -> imaplib.IMAP4_SSL:
    """Casella aperta in sola lettura sulla posta in arrivo. Chi chiama deve fare logout()."""
    host = (os.environ.get("PEC_IMAP_HOST") or "imaps.pec.aruba.it").strip()
    porta = (os.environ.get("PEC_IMAP_PORT") or "993").strip()
    utente = (os.environ.get("PEC_USER") or "").strip()
    password = os.environ.get("PEC_PASSWORD") or ""
    mancanti = [k for k, v in (("PEC_USER", utente), ("PEC_PASSWORD", password)) if not v]
    if mancanti:
        raise ErrorePec(f"Nel file .env manca {' e '.join(mancanti)}: completare, salvare e riprovare.")
    if "@" not in utente:
        raise ErrorePec("PEC_USER deve essere l'indirizzo PEC completo, con la @.")
    if not porta.isdigit():
        raise ErrorePec("PEC_IMAP_PORT deve essere un numero (di norma 993).")
    if not password.isascii():
        raise ErrorePec("La password contiene lettere accentate o simboli non ammessi: controllare di averla "
                        "copiata bene o generarne un'altra.")
    try:
        casella = imaplib.IMAP4_SSL(host, int(porta), ssl_context=ssl.create_default_context(), timeout=TIMEOUT)
    except ssl.SSLError as e:
        raise ErrorePec(f"Connessione sicura a {host} non riuscita: {e.reason}.") from None
    except (socket.gaierror, TimeoutError, OSError) as e:
        raise ErrorePec(f"Server {host}:{porta} non raggiungibile ({type(e).__name__}): controllare la rete "
                        "e PEC_IMAP_HOST.") from None
    try:
        casella.login(utente, password)
    except imaplib.IMAP4.error as e:
        _chiudi(casella)
        motivo = _senza_segreti(e, password, utente)
        raise ErrorePec("Il server risponde ma rifiuta utente o password. Con la verifica in due passaggi serve la "
                        "«password per programmi di posta» generata su Aruba; se funzionava prima, può essere "
                        f"scaduta.\n  Risposta del server: {motivo}"
                        + "".join(f"\n  Attenzione: {x}" for x in _sospetti(utente, password))) from None
    esito, _ = casella.select("INBOX", readonly=True)
    if esito != "OK":
        _chiudi(casella)
        raise ErrorePec("Accesso riuscito, ma la posta in arrivo non si apre.")
    return casella


def _senza_segreti(e: Exception, password: str, utente: str) -> str:
    testo = e.args[0] if e.args else ""
    testo = testo.decode("utf-8", "replace") if isinstance(testo, bytes) else str(testo)
    for segreto, etichetta in ((password, "[password]"), (utente, "[utente]")):
        testo = testo.replace(segreto, etichetta)
    return testo.strip()[:200] or "nessun dettaglio"


def _sospetti(utente: str, password: str) -> list[str]:
    """Errori di copiatura riconoscibili, descritti senza rivelare i valori."""
    out = []
    if any(c.isspace() for c in utente):
        out.append("PEC_USER contiene uno spazio.")
    if utente.count("@") != 1 or "." not in utente.rsplit("@", 1)[-1]:
        out.append("PEC_USER non sembra un indirizzo completo.")
    if any(c.isspace() for c in password):
        out.append("PEC_PASSWORD contiene uno spazio.")
    if len(password) < 8:
        out.append("PEC_PASSWORD è molto corta: forse è stata copiata solo in parte.")
    if password.upper().startswith("PEC_") or password == utente:
        out.append("PEC_PASSWORD contiene un altro valore, non la password.")
    return out


def _chiudi(casella) -> None:
    try:
        casella.logout()
    except (imaplib.IMAP4.error, OSError):
        pass


def _conta(casella, *criteri: str) -> int:
    esito, dati = casella.search(None, *criteri)
    if esito != "OK":
        raise ErrorePec("La casella non risponde alla ricerca dei messaggi.")
    return len((dati[0] or b"").split())


def prova() -> dict[str, int]:
    casella = apri()
    try:
        return {"messaggi": _conta(casella, "ALL"), "da_sdi": _conta(casella, "FROM", f'"{MITTENTE_SDI}"')}
    except (imaplib.IMAP4.error, OSError) as e:
        raise ErrorePec(f"Collegamento interrotto ({type(e).__name__}): riprovare.") from None
    finally:
        _chiudi(casella)


def main() -> int:
    load_env_file()
    try:
        r = prova()
    except ErrorePec as e:
        print(f"PEC: NON collegata. {e}")
        return 1
    print("PEC: collegamento riuscito (sola lettura).")
    print(f"  Messaggi in arrivo: {r['messaggi']}")
    print(f"  Dal Sistema di Interscambio: {r['da_sdi']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
