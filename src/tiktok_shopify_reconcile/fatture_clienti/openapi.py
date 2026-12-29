"""Invio allo SDI con Openapi (sdi.openapi.it). Il token sta solo nel file .env e non viene mai mostrato."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

INDIRIZZI = {"prova": "https://test.sdi.openapi.it", "reale": "https://sdi.openapi.it"}
TIMEOUT = 40


class ErroreOpenapi(Exception):
    """Richiesta sicuramente non accettata."""


class EsitoIncerto(ErroreOpenapi):
    """La risposta non è arrivata: la richiesta potrebbe essere stata accettata."""


def ambiente() -> str:
    """'prova' finché nel file .env non c'è esattamente OPENAPI_SDI_AMBIENTE=reale."""
    return "reale" if (os.environ.get("OPENAPI_SDI_AMBIENTE") or "").strip().lower() == "reale" else "prova"


def configurato() -> bool:
    return bool((os.environ.get("OPENAPI_SDI_TOKEN") or "").strip())


class _SenzaRinvii(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):  # il token non deve seguire un rinvio verso un altro sito
        return None


def _apri(req):
    return urllib.request.build_opener(_SenzaRinvii).open(req, timeout=TIMEOUT)


def _chiama(amb: str, metodo: str, percorso: str, corpo: bytes | None = None, tipo: str = "application/json"):
    token = (os.environ.get("OPENAPI_SDI_TOKEN") or "").strip()
    if not token:
        raise ErroreOpenapi("Nel file .env manca OPENAPI_SDI_TOKEN.")
    req = urllib.request.Request(INDIRIZZI[amb] + percorso, data=corpo, method=metodo, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "python",
        **({"Content-Type": tipo} if corpo is not None else {})})
    try:
        with _apri(req) as r:
            testo = r.read()
    except urllib.error.HTTPError as e:
        dettaglio = ""
        try:
            j = json.loads(e.read())
            dettaglio = f"{j.get('message') or ''} (codice {j.get('error')})" if isinstance(j, dict) else ""
        except (ValueError, OSError):
            pass
        testo = f"Openapi ha risposto {e.code}. {dettaglio}".strip().replace(token, "[token]")[:400]
        if e.code in (401, 403):
            testo += f" Controllare token e permessi per l'ambiente «{amb}»."
        elif e.code == 402:
            testo += " Credito esaurito sul conto Openapi."
        if e.code >= 500 or e.code == 408:
            raise EsitoIncerto(testo) from None
        raise ErroreOpenapi(testo) from None
    except (OSError, urllib.error.URLError) as e:
        raise EsitoIncerto(f"Openapi non raggiungibile o risposta non arrivata ({type(e).__name__}).") from None
    try:
        j = json.loads(testo)
    except ValueError:
        raise EsitoIncerto("Risposta di Openapi non comprensibile.") from None
    if not isinstance(j, dict):
        raise EsitoIncerto("Risposta di Openapi non prevista.")
    if j.get("success") is False:
        raise ErroreOpenapi(f"Openapi: {j.get('message') or 'richiesta rifiutata'}"[:400])
    return j.get("data")


def invia(amb: str, xml: bytes) -> str:
    """Trasmette l'XML e ritorna l'uuid assegnato da Openapi."""
    d = _chiama(amb, "POST", "/invoices", xml, "application/xml")
    uuid = d.get("uuid") if isinstance(d, dict) else None
    if not uuid:
        raise EsitoIncerto("Openapi non ha restituito l'identificativo della fattura.")
    return str(uuid)


def cerca(amb: str, piva: str, numero: str) -> list[str]:
    """uuid delle fatture già presenti su Openapi con quel numero."""
    q = urllib.parse.urlencode({"type": 0, "sender": piva, "invoiceNumber": numero, "itemsPerPage": 30})
    d = _chiama(amb, "GET", f"/invoices?{q}")
    if not isinstance(d, list):
        raise EsitoIncerto("Elenco di Openapi non comprensibile.")
    return [str(x["uuid"]) for x in d if isinstance(x, dict) and x.get("uuid")]


STATI = {"delivered": "consegnata", "not-delivered": "non_recapitata", "rejected": "scartata",
         "invoice-error": "scartata"}


def esito(amb: str, uuid: str) -> dict:
    """{'stato': …, 'sdi_id': …, 'nota': …}; stato 'inviata' finché lo SDI non ha risposto."""
    u = urllib.parse.quote(uuid, safe="")
    d = _chiama(amb, "GET", f"/invoices/{u}") or {}
    marking = str(d.get("marking") or "")
    r = {"stato": STATI.get(marking, "inviata"), "sdi_id": str(d.get("sdi_file_id") or "") or None,
         "nota": str(d.get("notice") or "")[:500]}
    if marking == "rejected":
        errori = []
        for n in _chiama(amb, "GET", f"/invoices_notifications/{u}") or []:
            m = n.get("message") if isinstance(n, dict) else None
            if n.get("type") != "NS" or not isinstance(m, dict):
                continue
            lista = (m.get("lista_errori") or {}).get("Errore") or []
            for x in [lista] if isinstance(lista, dict) else lista:
                errori.append(f"{x.get('Codice', '')} {x.get('Descrizione', '')}".strip())
        r["nota"] = "; ".join(errori)[:1000] or r["nota"]
    return r


def azienda_registrata(amb: str, piva: str) -> bool:
    d = _chiama(amb, "GET", "/business_registry_configurations")
    return any(isinstance(x, dict) and str(x.get("fiscal_id")) == piva for x in (d if isinstance(d, list) else []))


def registra_azienda(amb: str, piva: str, nome: str, email: str) -> None:
    """Abilita l'invio per la P.IVA, senza firma né conservazione. Non riguarda la ricezione delle fatture."""
    _chiama(amb, "POST", "/business_registry_configurations", json.dumps(
        {"fiscal_id": piva, "name": nome, "email": email, "apply_signature": False,
         "apply_legal_storage": False}).encode())
