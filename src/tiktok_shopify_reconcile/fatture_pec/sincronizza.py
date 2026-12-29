"""Scarica dalla PEC i messaggi SDI non ancora letti dall'hub. La casella resta com'è."""
from __future__ import annotations

import datetime as dt
import imaplib
import os
import threading
import time

from tiktok_shopify_reconcile import pec
from tiktok_shopify_reconcile.td17 import db

from . import archivio

DURATA_MAX = 75  # secondi per volta: il resto al giro successivo
DAL = dt.date(2026, 1, 1)  # le precedenti sono già contabilizzate: non si leggono
DIM_MAX = 40 * 1024 * 1024
_blocco = threading.Lock()


class GiaInCorso(Exception):
    pass


def _data_imap(d: dt.date) -> str:
    """'01-Jan-2026': i mesi sono in inglese qualunque sia la lingua del computer."""
    mesi = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{d.day:02d}-{mesi[d.month - 1]}-{d.year}"


def _scarica(casella, uid: int) -> bytes:
    esito, dati = casella.uid("FETCH", str(uid), "(RFC822.SIZE)")
    testo = b" ".join(x if isinstance(x, bytes) else x[0] for x in dati or [] if x)
    dim = testo.split(b"RFC822.SIZE ", 1)[-1].split(b")")[0].split()[0] if b"RFC822.SIZE " in testo else b"0"
    if int(dim) > DIM_MAX:
        raise ValueError("messaggio troppo grande")
    esito, dati = casella.uid("FETCH", str(uid), "(BODY.PEEK[])")  # PEEK: non lo segna come letto
    raw = next((x[1] for x in dati or [] if isinstance(x, tuple)), None)
    if esito != "OK" or raw is None:
        raise ValueError("messaggio non scaricato")
    return raw


def aggiorna(durata_max: float = DURATA_MAX) -> dict:
    """Ritorna i conteggi: messaggi letti, fatture nuove, errori, rimasti."""
    if not _blocco.acquire(blocking=False):
        raise GiaInCorso()
    con = casella = None
    try:
        con = archivio.connect()
        s = db.get_settings(con)
        inizio = time.monotonic()
        try:
            casella = pec.apri()
            utente = (os.environ.get("PEC_USER") or "").strip().lower()
            validita = (casella.response("UIDVALIDITY")[1] or [b""])[0] or b"0"
            validita = validita.decode()
            esito, dati = casella.uid("SEARCH", None, "FROM", f'"{pec.MITTENTE_SDI}"',
                                       "SINCE", _data_imap(DAL))
            if esito != "OK":
                raise pec.ErrorePec("La casella non risponde alla ricerca dei messaggi.")
            fatti = {r[0] for r in con.execute("SELECT uid FROM sdi_messaggi WHERE casella = ? AND uidvalidity = ? "
                                               "AND esito <> 'errore'", (utente, validita))}
            coda = [u for u in sorted(int(x) for x in (dati[0] or b"").split()) if u not in fatti]
            r = {"letti": 0, "nuove": 0, "errori": 0, "rimasti": len(coda)}
            for uid in coda:
                if time.monotonic() - inizio > durata_max:
                    break
                try:
                    raw = _scarica(casella, uid)
                except ValueError as e:
                    raw, err = None, str(e)
                with con:  # un messaggio per volta: se si interrompe, il già fatto resta
                    if raw is None:
                        esito, dettaglio, nuove = "errore", err, 0
                    else:
                        con.execute("SAVEPOINT messaggio")
                        try:
                            esito, dettaglio, nuove = archivio.registra(con, raw, s["azienda_piva"], s["azienda_cf"])
                        except Exception as e:  # un messaggio anomalo non deve fermare gli altri
                            con.execute("ROLLBACK TO messaggio")
                            esito, dettaglio, nuove = "errore", f"{type(e).__name__}: {e}"[:500], 0
                        con.execute("RELEASE messaggio")
                    con.execute("INSERT OR REPLACE INTO sdi_messaggi VALUES (?, ?, ?, ?, ?, ?)",
                                (utente, validita, uid, dt.date.today().isoformat(), esito, dettaglio))
                r["letti"] += 1
                r["rimasti"] -= 1
                r["nuove"] += nuove
                r["errori"] += esito == "errore"
        except pec.ErrorePec as e:
            with con:
                archivio.imposta_stato(con, errore=str(e))
            raise
        except (imaplib.IMAP4.error, OSError) as e:
            testo = f"Collegamento interrotto ({type(e).__name__}). Quello già scaricato è salvo: riprovare."
            with con:
                archivio.imposta_stato(con, errore=testo)
            raise pec.ErrorePec(testo) from None
        with con:
            archivio.imposta_stato(con, errore="", ultimo=dt.datetime.now().strftime("%d/%m/%Y %H:%M"),
                                   rimasti=r["rimasti"])
        return r
    finally:
        if casella is not None:
            pec._chiudi(casella)
        if con is not None:
            con.close()
        _blocco.release()


def giorni_alla_scadenza(oggi: dt.date | None = None) -> int | None:
    """Giorni di validità della password PEC, se PEC_PASSWORD_SCADENZA (AAAA-MM-GG) è nel file .env."""
    try:
        fine = dt.date.fromisoformat((os.environ.get("PEC_PASSWORD_SCADENZA") or "").strip())
    except ValueError:
        return None
    return (fine - (oggi or dt.date.today())).days
