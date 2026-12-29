"""Pagine «Fatture ai clienti» (/fatture-clienti). Sessione, messaggi e token sono quelli della sezione TD17."""
from __future__ import annotations

import datetime as dt
import re
import zipfile
from io import BytesIO

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response

from tiktok_shopify_reconcile.td17 import db
from tiktok_shopify_reconcile.td17.web import flash, form_checked, redirect, render

from . import archivio as A
from . import documento as T
from . import openapi, pdf

router = APIRouter()
BASE = "/fatture-clienti"


def installa(app) -> None:
    app.include_router(router)


def _con_totali(f: dict) -> dict:
    try:
        f["calc"] = T.calcola(f["righe"], bool(f["ivati"]))
    except T.ErroreTD17:
        f["calc"] = T.calcola([], True)
    f["cliente"] = (f"{f['nome']} {f['cognome']}" if f["privato"] else f["denominazione"]) or "(senza nome)"
    return f


def _pagina(request, nome, **ctx):
    return render(request, f"fatture_clienti/{nome}.html", STATI_FC=A.STATI, TIPI_FC=T.TIPI, PAGAMENTI=T.PAGAMENTI,
                  ambiente=openapi.ambiente(), token=openapi.configurato(), **ctx)


def _fattura(fid: int) -> tuple[dict, dict]:
    con = A.connect()
    try:
        f = A.carica(con, fid)
        if not f:
            raise HTTPException(404, "Fattura non trovata.")
        return _con_totali(f), db.get_settings(con)
    finally:
        con.close()


@router.get(BASE, response_class=HTMLResponse)
def elenco(request: Request, anno: str = ""):
    con = A.connect()
    try:
        ids = [r[0] for r in con.execute(
            "SELECT id FROM fc_fatture WHERE ? = '' OR substr(data, 1, 4) = ? ORDER BY numero IS NOT NULL, anno DESC, "
            "seq DESC, id DESC", (anno, anno))]
        righe = [_con_totali(A.carica(con, i)) for i in ids]
        anni = [r[0] for r in con.execute("SELECT DISTINCT substr(data, 1, 4) FROM fc_fatture WHERE data <> '' ORDER BY 1 DESC")]
        return _pagina(request, "elenco", righe=righe, anni=anni, anno=anno, solo_pdf=A.solo_pdf(con))
    finally:
        con.close()


@router.get(BASE + "/nuova", response_class=HTMLResponse)
def nuova(request: Request, ordine: int | None = None, ricevuta: int | None = None):
    f = {"tipo": "TD01", "privato": 0, "ivati": 0, "data": dt.date.today().isoformat(),
         "righe": [{"descrizione": "", "quantita": "1", "prezzo": "", "aliquota": "22"}]}
    con = A.connect()
    try:
        if ricevuta is not None:
            r = con.execute("SELECT shopify_order_id FROM receipts WHERE id = ?", (ricevuta,)).fetchone()
            if not r:
                raise HTTPException(404, "Ricevuta non trovata.")
            ordine = r[0]
        if ordine is not None:
            gia = con.execute("SELECT id FROM fc_fatture WHERE shopify_order_id = ? AND tipo = 'TD01'", (ordine,)).fetchone()
            if gia:
                return redirect(f"{BASE}/{gia[0]}")
            try:
                f = A.da_ordine(con, ordine)
            except A.Errore as e:
                flash(request, str(e), "err")
                return redirect(BASE)
    finally:
        con.close()
    return _pagina(request, "modulo", f=f, azione=f"{BASE}/salva")


@router.get(BASE + "/{fid:int}/modifica", response_class=HTMLResponse)
def modifica(request: Request, fid: int):
    f, _ = _fattura(fid)
    if f["stato"] not in A.MODIFICABILI:
        flash(request, "Una fattura inviata non si modifica: serve una nota di credito.", "err")
        return redirect(f"{BASE}/{fid}")
    return _pagina(request, "modulo", f=f, azione=f"{BASE}/{fid}/salva")


def _righe(form) -> list[dict]:
    col = [form.getlist(k) for k in ("r_descrizione", "r_quantita", "r_prezzo", "r_aliquota")]
    return [dict(zip(("descrizione", "quantita", "prezzo", "aliquota"), (x.strip() for x in r)))
            for r in zip(*col) if r[0].strip() or r[2].strip()]


async def _salva(request: Request, fid: int | None):
    form = await form_checked(request)
    righe = _righe(form)
    con = A.connect()
    try:
        extra = {}
        if fid is None and str(form.get("shopify_order_id") or "").isdigit():
            base = A.da_ordine(con, int(form["shopify_order_id"]))
            extra = {k: base[k] for k in ("shopify_order_id", "ordine", "data_operazione")}
        try:
            nid = A.salva(con, fid, dict(form), righe, **extra)
        except A.Errore as e:
            flash(request, str(e), "err")
            return redirect(f"{BASE}/{fid}" if fid else BASE)
        f = A.carica(con, nid)
        errori = T.controlla(db.get_settings(con), f, f["righe"])
    except A.Errore as e:
        flash(request, str(e), "err")
        return redirect(BASE)
    finally:
        con.close()
    flash(request, "Bozza salvata. Da completare: " + " ".join(errori) if errori else "Bozza salvata.", "warn" if errori else "ok")
    return redirect(f"{BASE}/{nid}")


@router.post(BASE + "/salva")
async def crea(request: Request):
    return await _salva(request, None)


@router.post(BASE + "/{fid:int}/salva")
async def aggiorna(request: Request, fid: int):
    return await _salva(request, fid)


@router.get(BASE + "/{fid:int}", response_class=HTMLResponse)
def dettaglio(request: Request, fid: int):
    f, s = _fattura(fid)
    con = A.connect()
    try:
        note = [_con_totali(A.carica(con, r[0])) for r in con.execute("SELECT id FROM fc_fatture WHERE collegata_id = ?", (fid,))]
    finally:
        con.close()
    modificabile = f["stato"] in A.MODIFICABILI
    return _pagina(request, "dettaglio", f=f, note=note, modificabile=modificabile,
                   errori=T.controlla(s, f, f["righe"]) if modificabile else [],
                   avvisi=T.avvisi(f) if modificabile else [], valide=A.VALIDE)


@router.post(BASE + "/{fid:int}/{azione}")
async def esegui(request: Request, fid: int, azione: str):
    form = await form_checked(request)

    def lavora() -> tuple[str, str, str]:
        con = A.connect()
        try:
            qui = f"{BASE}/{fid}"
            if azione == "emetti":
                f = A.emetti(con, fid)
                return f"{T.TIPI[f['tipo']]} {f['numero']} pronta. Non è ancora stata inviata.", "ok", qui
            if azione == "elimina":
                A.elimina(con, fid)
                return "Eliminata.", "ok", BASE
            if azione == "nota-credito":
                n = A.nota_credito(con, fid)
                return "Nota di credito in bozza per l'intero importo: modificarla se lo storno è parziale.", "ok", f"{BASE}/{n}"
            if azione == "prova":
                if openapi.ambiente() != "prova":
                    raise A.Errore("Il file .env è impostato sull'ambiente reale: la prova non è disponibile.")
                A.prova(con, fid)
                return "Prova riuscita: Openapi ha accettato il file. Allo SDI non è arrivato nulla.", "ok", qui
            if azione == "invia":
                if openapi.ambiente() != "reale":
                    raise A.Errore("Invio reale non attivo: nel file .env l'ambiente è «prova».")
                if form.get("conferma") != "1":
                    raise A.Errore("Per inviare spuntare la conferma.")
                A.invia(con, fid)
                return "Inviata. L'esito dello SDI può arrivare dopo minuti o qualche giorno.", "ok", qui
            if azione == "verifica":
                if A.verifica_invio(con, fid):
                    return "La fattura era arrivata a Openapi: non va rispedita.", "ok", qui
                return "L'invio precedente non risulta arrivato: si può inviare di nuovo.", "warn", qui
            if azione == "esito":
                stato = A.aggiorna_esito(con, fid)
                return f"Stato: {A.STATI[stato][0]}.", "err" if stato == "scartata" else "ok", qui
            raise HTTPException(404)
        finally:
            con.close()

    try:
        testo, tipo, dove = await run_in_threadpool(lavora)
    except openapi.EsitoIncerto as e:
        coda = " Prima di riprovare premere «Verifica invio»." if azione == "invia" else ""
        testo, tipo, dove = str(e) + coda, "err", f"{BASE}/{fid}"
    except (A.Errore, T.ErroreTD17, openapi.ErroreOpenapi) as e:
        testo, tipo, dove = str(e), "err", f"{BASE}/{fid}"
    flash(request, testo, tipo)
    return redirect(dove)


@router.get(BASE + "/{fid:int}/xml")
def scarica_xml(fid: int):
    f, _ = _fattura(fid)
    if not f["xml"]:
        raise HTTPException(404, "XML non ancora generato.")
    return Response(f["xml"], media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="{f["nome_file"]}"'})


@router.get(BASE + "/{fid:int}/pdf")
def scarica_pdf(fid: int):
    f, s = _fattura(fid)
    if not f["numero"]:
        raise HTTPException(404, "La fattura non ha ancora un numero.")
    nome = f"{'fattura' if f['tipo'] == 'TD01' else 'nota-credito'}-{f['numero'].replace('/', '-')}.pdf"
    return Response(pdf.crea(s, f), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{nome}"', "Cache-Control": "no-store"})


@router.get(BASE + "/zip")
def scarica_zip(anno: int):
    """XML e PDF delle fatture accettate dallo SDI, per il commercialista."""
    con = A.connect()
    buf = BytesIO()
    try:
        s = db.get_settings(con)
        ids = [r[0] for r in con.execute("SELECT id FROM fc_fatture WHERE anno = ? AND stato IN ('consegnata', "
                                         "'non_recapitata') ORDER BY seq", (anno,))]
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for i in ids:
                f = A.carica(con, i)
                base = f"{f['seq']:04d}-{f['tipo']}"
                z.writestr(f"{base}-{f['nome_file']}", f["xml"])
                z.writestr(f"{base}.pdf", pdf.crea(s, f))
    finally:
        con.close()
    if not ids:
        raise HTTPException(404, f"Nessuna fattura accettata dallo SDI nel {anno}.")
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="fatture-clienti-{anno}.zip"'})


@router.get(BASE + "/impostazioni", response_class=HTMLResponse)
def impostazioni(request: Request):
    con = A.connect()
    try:
        return _pagina(request, "impostazioni", s=db.get_settings(con))
    finally:
        con.close()


@router.post(BASE + "/impostazioni")
async def impostazioni_salva(request: Request):
    form = await form_checked(request)
    v = {k: str(form.get(k) or "").strip() for k in A.IMPOSTAZIONI}
    v["fc_iban"] = re.sub(r"\s", "", v["fc_iban"]).upper()
    errori = []
    if not re.fullmatch(r"RF(0[1-9]|1[0-9]|20)", v["fc_regime"]) or v["fc_regime"] == "RF03":
        errori.append("Regime fiscale non valido.")
    if v["fc_iban"] and not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", v["fc_iban"]):
        errori.append("IBAN non valido.")
    if v["fc_rea_ufficio"] and not re.fullmatch(r"[A-Za-z]{2}", v["fc_rea_ufficio"]):
        errori.append("Provincia REA: sigla di 2 lettere.")
    try:
        T.D(v["fc_capitale"])
    except T.ErroreTD17:
        errori.append("Capitale sociale non valido.")
    if errori:
        flash(request, " ".join(errori), "err")
        return redirect(BASE + "/impostazioni")
    con = A.connect()
    try:
        with con:
            for k, x in v.items():
                db.set_setting(con, k, x)
    finally:
        con.close()
    flash(request, "Impostazioni salvate.")
    return redirect(BASE + "/impostazioni")


@router.post(BASE + "/openapi")
async def collega(request: Request):
    """Prova del token e, su richiesta esplicita, abilitazione della P.IVA all'invio."""
    form = await form_checked(request)
    con = A.connect()
    try:
        s = db.get_settings(con)
    finally:
        con.close()
    piva, amb = (s["azienda_piva"] or "").strip(), openapi.ambiente()
    try:
        if form.get("cosa") == "registra":
            email = str(form.get("email") or "").strip()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or not T.piva_valida(piva):
                raise A.Errore("Servono un'email valida e la P.IVA dell'azienda nelle impostazioni.")
            await run_in_threadpool(openapi.registra_azienda, amb, piva, s["azienda_denominazione"], email)
            flash(request, f"P.IVA abilitata all'invio nell'ambiente «{amb}».")
        elif await run_in_threadpool(openapi.azienda_registrata, amb, piva):
            flash(request, f"Collegamento riuscito (ambiente «{amb}»): la P.IVA è già abilitata.")
        else:
            flash(request, f"Collegamento riuscito (ambiente «{amb}»), ma la P.IVA non è ancora abilitata.", "warn")
    except (A.Errore, openapi.ErroreOpenapi) as e:
        flash(request, str(e), "err")
    return redirect(BASE + "/impostazioni")
