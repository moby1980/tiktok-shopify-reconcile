"""Pagine «Fatture ricevute» (/fatture-ricevute). Sessione, messaggi e token sono quelli della sezione TD17."""
from __future__ import annotations

import base64
import binascii
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, Response

from tiktok_shopify_reconcile import pec
from tiktok_shopify_reconcile.td17.documento import D
from tiktok_shopify_reconcile.td17.web import flash, form_checked, redirect, render

from . import archivio, sincronizza, xml_sdi

router = APIRouter()
BASE = "/fatture-ricevute"
VISTE = {"fornitori": "Dai fornitori", "proprie": "I miei TD16-TD29", "altre": "Non intestate a noi", "tutte": "Tutte"}
FILTRI = {"fornitori": "propria = 0 AND per_noi = 1", "proprie": "propria = 1", "altre": "per_noi = 0", "tutte": "1"}


def installa(app) -> None:
    app.include_router(router)


@router.get(BASE, response_class=HTMLResponse)
def elenco(request: Request, anno: str = "", vista: str = "fornitori", q: str = ""):
    vista = vista if vista in VISTE else "fornitori"
    where, params = [FILTRI[vista]], []
    if re.fullmatch(r"\d{4}", anno):
        where.append("substr(data, 1, 4) = ?")
        params.append(anno)
    if q.strip():
        where.append("(instr(lower(fornitore), ?) OR instr(lower(numero), ?) OR instr(lower(piva), ?))")
        params += [q.strip().lower()] * 3
    con = archivio.connect()
    try:
        righe = [dict(r) for r in con.execute(
            f"SELECT * FROM sdi_fatture WHERE {' AND '.join(where)} ORDER BY data DESC, id DESC", params)]
        ctx = dict(
            righe=righe, vista=vista, anno=anno, q=q, VISTE=VISTE, TIPI_DOC=xml_sdi.TIPI_DOC,
            conta={k: con.execute(f"SELECT COUNT(*) FROM sdi_fatture WHERE {f}").fetchone()[0] for k, f in FILTRI.items()},
            anni=[r[0] for r in con.execute("SELECT DISTINCT substr(data, 1, 4) FROM sdi_fatture ORDER BY 1 DESC")],
            somme={k: sum((D(r[k]) for r in righe if r["divisa"] == "EUR"), D("0")) for k in ("imponibile", "imposta", "totale")},
            stato=archivio.stato(con), inviati=archivio.confronta_inviati(con),
            notifiche=[dict(r) for r in con.execute("SELECT * FROM sdi_notifiche ORDER BY data DESC, id DESC LIMIT 50")],
            NOTIFICHE=xml_sdi.NOTIFICHE,
            errori=[dict(r) for r in con.execute("SELECT * FROM sdi_messaggi WHERE esito = 'errore' ORDER BY uid")],
            altri=[dict(r) for r in con.execute("SELECT dettaglio, COUNT(*) n FROM sdi_messaggi WHERE esito = 'altro' "
                                                "GROUP BY dettaglio ORDER BY n DESC LIMIT 10")],
            dal=sincronizza.DAL.isoformat(), scade=sincronizza.giorni_alla_scadenza())
    finally:
        con.close()
    return render(request, "fatture_pec/elenco.html", **ctx)


@router.post(BASE + "/aggiorna")
async def aggiorna(request: Request):
    await form_checked(request)
    try:
        r = await run_in_threadpool(sincronizza.aggiorna)
    except sincronizza.GiaInCorso:
        flash(request, "È già in corso un aggiornamento dalla PEC: attendere qualche istante.", "warn")
    except pec.ErrorePec as e:
        flash(request, str(e), "err")
    else:
        testo = f"Messaggi letti: {r['letti']}. Fatture nuove: {r['nuove']}."
        if r["errori"]:
            testo += f" Non leggibili: {r['errori']} (elenco in fondo alla pagina)."
        if r["rimasti"]:
            testo += f" Ne restano {r['rimasti']}: premere di nuovo «Aggiorna dalla PEC»."
        flash(request, testo, "warn" if r["errori"] or r["rimasti"] else "ok")
    return redirect(BASE)


@router.post(BASE + "/esiti")
async def esiti(request: Request):
    await form_checked(request)
    con = archivio.connect()
    try:
        n = archivio.registra_esiti(con)
    finally:
        con.close()
    flash(request, f"Documenti segnati come consegnati: {n}.")
    return redirect(BASE)


def _carica(fid: int):
    con = archivio.connect()
    try:
        v = archivio.carica(con, fid)
    except (OSError, xml_sdi.FileNonLeggibile):
        raise HTTPException(404, "File della fattura non trovato o non leggibile.") from None
    finally:
        con.close()
    if not v:
        raise HTTPException(404, "Fattura non trovata.")
    return v


@router.get(BASE + "/{fid:int}", response_class=HTMLResponse)
def dettaglio(request: Request, fid: int):
    f, d, _ = _carica(fid)
    return render(request, "fatture_pec/dettaglio.html", f=f, d=d, c=d["corpo"], TIPI_DOC=xml_sdi.TIPI_DOC)


def _scarica(dati: bytes, nome: str) -> Response:
    """Sempre come file da salvare: il contenuto arriva da terzi e non va aperto nel browser."""
    pulito = re.sub(r"[^A-Za-z0-9._-]+", "_", nome).strip("._") or "allegato"
    return Response(dati, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{pulito[-100:]}"',
                             "X-Content-Type-Options": "nosniff"})


@router.get(BASE + "/{fid:int}/xml")
def scarica_xml(fid: int):
    f, _, xml = _carica(fid)
    return _scarica(xml, re.sub(r"\.p7m$", "", f["nome_file"], flags=re.I))


@router.get(BASE + "/{fid:int}/originale")
def scarica_originale(fid: int):
    f, _, _ = _carica(fid)
    return FileResponse(archivio.cartella() / f["file"], filename=f["nome_file"], media_type="application/octet-stream")


@router.get(BASE + "/{fid:int}/allegato/{n:int}")
def scarica_allegato(fid: int, n: int):
    _, d, _ = _carica(fid)
    allegati = d["corpo"]["allegati"]
    if n >= len(allegati):
        raise HTTPException(404)
    a = allegati[n]
    try:
        dati = base64.b64decode(re.sub(r"\s+", "", a["dati"]))
    except (binascii.Error, ValueError):
        raise HTTPException(404, "Allegato non leggibile.") from None
    nome, est = a["nome"] or f"allegato-{n + 1}", (a["formato"] or "").lower().strip(".")
    return _scarica(dati, nome if "." in nome or not est else f"{nome}.{est}")
