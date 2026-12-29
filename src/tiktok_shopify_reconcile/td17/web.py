"""Sezione «Fatture estere» (TD17, TD18, TD19) di Nixxis Hub: pagine web sotto /td17.

Si collega all'app con ``installa(app, templates)``. Le pagine usano la base grafica
dell'hub; i dati stanno nelle tabelle ``td17_*`` del database dell'hub (vedi ``db.py``).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import shutil
import sqlite3
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import countries, db, documento as T, doppioni, estrazione, fx

MAX_UPLOAD = 15 * 1024 * 1024
STATI_FATTURA = {
    None: ("Da elaborare", "warn"),
    "generato": ("XML generato", "info"),
    "inviato": ("Inviato a SDI", "ok"),
    "consegnato": ("Consegnato", "ok"),
    "scartato": ("Scartato da SDI", "err"),
}

router = APIRouter()
_templates = None


def _secret_key() -> str:
    """NIXXIS_SECRET_KEY se impostata, altrimenti una chiave generata una volta e salvata in data/."""
    k = (os.environ.get("NIXXIS_SECRET_KEY") or "").strip()
    if k:
        return k
    f = db.data_dir() / ".secret_key"
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    return f.read_text(encoding="utf-8").strip()


def installa(app: FastAPI, templates) -> None:
    global _templates
    _templates = templates
    templates.env.filters["money"] = _money
    templates.env.filters["data_it"] = _data_it
    app.add_middleware(SessionMiddleware, secret_key=_secret_key(), session_cookie="nixxis_hub_session",
                       same_site="lax", max_age=8 * 3600)
    app.mount("/td17/static", StaticFiles(directory=Path(__file__).parent / "static"), name="td17_static")
    app.include_router(router)
    app.add_exception_handler(ModuloScaduto, _modulo_scaduto)


# --------------------------------------------------------------------------
# Utilità di richiesta
# --------------------------------------------------------------------------

def _money(v) -> str:
    if v is None or v == "":
        return ""
    s = f"{T.D(v):,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def _data_it(v) -> str:
    if not v:
        return ""
    d = v if isinstance(v, dt.date) else dt.date.fromisoformat(str(v)[:10])
    return d.strftime("%d/%m/%Y")

class ModuloScaduto(Exception):
    """Token del modulo mancante o diverso da quello della sessione."""


async def _modulo_scaduto(request: Request, exc: Exception):
    flash(request, "La pagina era scaduta e l'operazione non è stata eseguita: riprovare.", "err")
    return RedirectResponse("/td17", status_code=303)


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session["csrf"] = tok
    return tok


async def form_checked(request: Request):
    form = await request.form()
    tok = request.session.get("csrf")
    if not tok or not secrets.compare_digest(str(form.get("csrf") or "").encode(), tok.encode()):
        raise ModuloScaduto()
    return form


def render(request: Request, name: str, **ctx):
    ctx.update(csrf=csrf_token(request), flash=request.session.pop("flash", None),
               nome_paese=countries.nome, NATURE=T.NATURE, STATI=STATI_FATTURA, TIPI=T.TIPI,
               DOGANA=T.DOGANA, MSG_DOGANA=T.MSG_DOGANA)
    return _templates.TemplateResponse(request, name, ctx)


def flash(request: Request, msg: str, kind: str = "ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


def redirect(url: str):
    return RedirectResponse(url, status_code=303)


# --------------------------------------------------------------------------
# Modello di vista fattura
# --------------------------------------------------------------------------

def carica_fattura(con, inv_id: int) -> dict:
    inv = con.execute("SELECT * FROM td17_invoices WHERE id = ?", (inv_id,)).fetchone()
    if not inv:
        raise HTTPException(404, "Fattura non trovata")
    inv = dict(inv)
    sup = dict(con.execute("SELECT * FROM td17_suppliers WHERE id = ?", (inv["supplier_id"],)).fetchone())
    righe = [dict(r) for r in con.execute(
        "SELECT * FROM td17_invoice_lines WHERE invoice_id = ? ORDER BY ordine", (inv_id,))]
    doc = con.execute("SELECT id, tipo, numero, data, stato, nome_file, sdi_id, sdi_data, sdi_note, "
                      "progressivo_invio, updated_at FROM td17_docs WHERE invoice_id = ?",
                      (inv_id,)).fetchone()
    doc = dict(doc) if doc else None
    d_doc = T.data_documento(sup["paese"], inv["data"], inv["data_ricezione"], inv["data_operazione"],
                             inv["tipo"])
    try:
        calc = T.calcola(righe, inv["cambio"], inv["tipo"]) if righe else None
    except T.ErroreTD17:
        calc = None
    return {
        "inv": inv, "sup": sup, "righe": righe, "doc": doc, "calc": calc,
        "area": countries.area(sup["paese"]),
        "data_doc": d_doc, "da_ricezione": T.usa_data_ricezione(sup["paese"], inv["tipo"]),
        "scadenza": T.scadenza_invio(d_doc) if d_doc else None,
        "fine_mese": T.fine_mese(d_doc) if d_doc else None,
    }


def elenco_fatture(con, where: str = "", params: tuple = ()) -> list[dict]:
    rows = con.execute(
        "SELECT i.id FROM td17_invoices i JOIN td17_suppliers s ON s.id = i.supplier_id "
        f"LEFT JOIN td17_docs d ON d.invoice_id = i.id {where} "
        "ORDER BY i.data_ricezione DESC, i.id DESC", params).fetchall()
    return [carica_fattura(con, r["id"]) for r in rows]


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------

@router.get("/td17", response_class=HTMLResponse)
def dashboard(request: Request):
    con = db.connect()
    da_fare = elenco_fatture(con, "WHERE d.id IS NULL OR d.stato IN ('generato', 'scartato')")
    oggi = dt.date.today()
    for f in da_fare:
        f["giorni"] = (f["scadenza"] - oggi).days if f["scadenza"] else None
    da_fare.sort(key=lambda f: f["scadenza"] or dt.date.max)
    anno = oggi.year
    tot = con.execute(
        "SELECT COUNT(*) n FROM td17_docs WHERE anno = ? AND stato IN ('inviato','consegnato')",
        (anno,)).fetchone()["n"]
    s = db.get_settings(con)
    con.close()
    config_ok = all((s.get(k) or "").strip() for k in
                    ("azienda_denominazione", "azienda_piva", "azienda_indirizzo", "azienda_cap", "azienda_comune"))
    return render(request, "td17/dashboard.html", da_fare=da_fare, oggi=oggi, inviati_anno=tot,
                  anno=anno, config_ok=config_ok)


# --------------------------------------------------------------------------
# Fornitori
# --------------------------------------------------------------------------

@router.get("/td17/fornitori", response_class=HTMLResponse)
def fornitori(request: Request):
    con = db.connect()
    rows = [dict(r) for r in con.execute(
        "SELECT s.*, (SELECT COUNT(*) FROM td17_invoices i WHERE i.supplier_id = s.id) AS n_fatture "
        "FROM td17_suppliers s ORDER BY s.denominazione COLLATE NOCASE")]
    con.close()
    for r in rows:
        r["area"] = countries.area(r["paese"])
    return render(request, "td17/fornitori.html", fornitori=rows)


@router.get("/td17/fornitori/nuovo", response_class=HTMLResponse)
@router.get("/td17/fornitori/{sid:int}", response_class=HTMLResponse)
def fornitore_form(request: Request, sid: int | None = None):
    con = db.connect()
    sup = {"paese": "", "natura_default": "", "aliquota_default": db.get_settings(con)["aliquota_default"]}
    if sid:
        row = con.execute("SELECT * FROM td17_suppliers WHERE id = ?", (sid,)).fetchone()
        if not row:
            raise HTTPException(404)
        sup = dict(row)
    con.close()
    return render(request, "td17/fornitore_form.html", sup=sup, paesi=countries.elenco_ordinato(),
                  categorie=["Dominio / hosting", "Email / account", "Servizi web / SaaS",
                             "Pubblicità online", "Commissioni bancarie / pagamenti",
                             "Consulenza", "Altro"])


@router.post("/td17/fornitori/salva")
async def fornitore_salva(request: Request):
    f = await form_checked(request)
    paese = (f.get("paese") or "").strip().upper()
    if len(paese) != 2 or not paese.isalpha():
        flash(request, "Codice paese non valido: usare 2 lettere ISO (es. US, IE, DE).", "err")
        return redirect(request.headers.get("referer") or "/td17/fornitori")
    natura = f.get("natura_default") or ""
    vals = dict(
        denominazione=(f.get("denominazione") or "").strip(), paese=paese,
        id_codice=(f.get("id_codice") or "").strip(), codice_fiscale=(f.get("codice_fiscale") or "").strip(),
        indirizzo=(f.get("indirizzo") or "").strip(), numero_civico=(f.get("numero_civico") or "").strip(),
        cap=(f.get("cap") or "").strip(), comune=(f.get("comune") or "").strip(),
        categoria=f.get("categoria") or "", natura_default=natura,
        aliquota_default="0" if natura else (f.get("aliquota_default") or "22.00"),
        note=f.get("note") or "",
    )
    con = db.connect()
    with con:
        sid = f.get("id")
        if sid:
            sets = ", ".join(f"{k} = ?" for k in vals)
            con.execute(f"UPDATE td17_suppliers SET {sets} WHERE id = ?", (*vals.values(), int(sid)))
        else:
            cur = con.execute(f"INSERT INTO td17_suppliers ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                              tuple(vals.values()))
            sid = cur.lastrowid
    con.close()
    flash(request, f"Fornitore salvato ({countries.area(paese)}).")
    return redirect("/td17/fornitori")


# --------------------------------------------------------------------------
# Fatture ricevute
# --------------------------------------------------------------------------

@router.get("/td17/fatture", response_class=HTMLResponse)
def fatture(request: Request, anno: int | None = None, stato: str = "", tipo: str = ""):
    con = db.connect()
    where, params = [], []
    if anno:
        where.append("substr(i.data_ricezione, 1, 4) = ?")
        params.append(str(anno))
    if tipo in T.TIPI:
        where.append("i.tipo = ?")
        params.append(tipo)
    if stato == "da_elaborare":
        where.append("d.id IS NULL")
    elif stato:
        where.append("d.stato = ?")
        params.append(stato)
    rows = elenco_fatture(con, ("WHERE " + " AND ".join(where)) if where else "", tuple(params))
    anni = [r["a"] for r in con.execute(
        "SELECT DISTINCT substr(data_ricezione,1,4) a FROM td17_invoices ORDER BY a DESC")]
    con.close()
    return render(request, "td17/fatture.html", fatture=rows, anni=anni, anno=anno, stato=stato, tipo=tipo)


# --------------------------------------------------------------------------
# Importazione dalla fattura del fornitore (lettura locale + AI su richiesta)
# --------------------------------------------------------------------------

ESTENSIONI_IMPORT = {"pdf", "png", "jpg", "jpeg", "webp"}


def _import_path(tok: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", tok or ""):
        raise HTTPException(404)
    p = db.importazioni_dir() / f"{tok}.json"
    if not p.exists():
        raise HTTPException(404, "Importazione scaduta o non trovata: ricaricare il documento.")
    return p


def _import_carica(tok: str) -> dict:
    return json.loads(_import_path(tok).read_text(encoding="utf-8"))


def _import_salva(tok: str, info: dict) -> None:
    (db.importazioni_dir() / f"{tok}.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")


def _fornitori(con) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM td17_suppliers ORDER BY denominazione COLLATE NOCASE")]


def _completa_cambio(r: dict) -> None:
    """Se la fattura è in valuta, prova a recuperare il cambio BCE della data."""
    if r.get("valuta", "EUR") == "EUR" or not r.get("data"):
        r["cambio"], r["cambio_data"] = "1", None
        return
    try:
        data = dt.date.fromisoformat(r.get("data_operazione") or r["data"])
        r["cambio"], r["cambio_data"] = fx.cambio_bce(r["valuta"], data)
    except Exception:
        r["cambio"], r["cambio_data"] = "", None
        r.setdefault("avvisi", []).append("Cambio BCE non recuperato: inserirlo a mano.")


MAX_FILE_LOTTO = 20


def _lotto_path(lotto: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", lotto or ""):
        raise HTTPException(404)
    p = db.importazioni_dir() / f"lotto-{lotto}.json"
    if not p.exists():
        raise HTTPException(404, "Caricamento non trovato.")
    return p


def _lotto_carica(lotto: str) -> dict:
    return json.loads(_lotto_path(lotto).read_text(encoding="utf-8"))


def _lotto_salva(lotto: str, info: dict) -> None:
    (db.importazioni_dir() / f"lotto-{lotto}.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")


def _lotto_segna(lotto: str | None, tok: str, **campi) -> None:
    """Aggiorna lo stato di un documento del caricamento multiplo (salvato / scartato)."""
    if not lotto:
        return
    try:
        info = _lotto_carica(lotto)
    except HTTPException:
        return
    for v in info["voci"]:
        if v.get("tok") == tok:
            v.update(campi)
    _lotto_salva(lotto, info)


def _doppioni_import(con, r: dict, sups: list[dict] | None = None) -> list[dict]:
    """Fatture già registrate che coincidono con i dati letti da un documento importato."""
    sups = sups if sups is not None else _fornitori(con)
    sup = next((x for x in sups if x["id"] == r.get("fornitore_id")), None)
    letto = r.get("fornitore") or {}
    return doppioni.cerca(
        con, sha256=r.get("sha256"), numero=r.get("numero"), data=r.get("data"),
        fornitore_id=r.get("fornitore_id"),
        id_codice=(sup or {}).get("id_codice") or letto.get("id_codice"),
        denominazione=(sup or {}).get("denominazione") or letto.get("denominazione"))


def _lotti_aperti() -> list[dict]:
    out = []
    if not db.importazioni_dir().exists():
        return out
    for p in sorted(db.importazioni_dir().glob("lotto-*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        info = json.loads(p.read_text(encoding="utf-8"))
        da_fare = sum(1 for v in info["voci"] if v.get("tok") and not v.get("inv_id") and not v.get("scartato"))
        if da_fare:
            out.append({"id": p.stem[len("lotto-"):], "creato": info.get("creato", ""),
                        "totale": len(info["voci"]), "da_fare": da_fare})
    return out


@router.get("/td17/fatture/importa", response_class=HTMLResponse)
def importa_form(request: Request):
    return render(request, "td17/importa.html", ai=estrazione.ai_disponibile(), lotti=_lotti_aperti(),
                  max_file=MAX_FILE_LOTTO)


@router.post("/td17/fatture/importa")
async def importa(request: Request):
    f = await form_checked(request)
    files = [u for u in f.getlist("documento") if getattr(u, "filename", "")]
    if not files:
        flash(request, "Selezionare il file della fattura.", "err")
        return redirect("/td17/fatture/importa")
    if len(files) > MAX_FILE_LOTTO:
        flash(request, f"Troppi file: al massimo {MAX_FILE_LOTTO} per volta.", "err")
        return redirect("/td17/fatture/importa")
    db.importazioni_dir().mkdir(parents=True, exist_ok=True)
    con = db.connect()
    s = db.get_settings(con)
    fornitori = _fornitori(con)
    con.close()

    voci = []
    for up in files:
        nome = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(up.filename).name)[-100:]
        est = up.filename.lower().rsplit(".", 1)[-1]
        if est not in ESTENSIONI_IMPORT:
            voci.append({"nome_file": nome, "errore": "formato non supportato (usare PDF, PNG o JPG)"})
            continue
        dati = await up.read()
        if len(dati) > MAX_UPLOAD:
            voci.append({"nome_file": nome, "errore": "file troppo grande (max 15 MB)"})
            continue
        voci.append({"nome_file": nome, "tok": _importa_documento(dati, est, nome, s, fornitori)})

    if len(voci) == 1:
        if voci[0].get("errore"):
            flash(request, f"{voci[0]['nome_file']}: {voci[0]['errore']}.", "err")
            return redirect("/td17/fatture/importa")
        return redirect(f"/td17/fatture/nuova?imp={voci[0]['tok']}")

    lotto = secrets.token_urlsafe(16)
    for v in voci:
        if v.get("tok"):
            info = _import_carica(v["tok"])
            info["lotto"] = lotto
            _import_salva(v["tok"], info)
    _lotto_salva(lotto, {"creato": dt.datetime.now().strftime("%d/%m/%Y %H:%M"), "voci": voci})
    return redirect(f"/td17/fatture/importa/lotto/{lotto}")


@router.get("/td17/fatture/importa/lotto/{lotto}", response_class=HTMLResponse)
def importa_lotto(request: Request, lotto: str):
    info = _lotto_carica(lotto)
    con = db.connect()
    sups = _fornitori(con)
    nomi = {x["id"]: x["denominazione"] for x in sups}
    righe, viste = [], {}
    for v in info["voci"]:
        riga = {"nome_file": v["nome_file"], "tok": v.get("tok"), "errore": v.get("errore"),
                "inv_id": v.get("inv_id"), "scartato": v.get("scartato"), "doppioni": [], "interni": []}
        if v.get("tok") and not v.get("inv_id") and not v.get("scartato"):
            try:
                r = _import_carica(v["tok"])
            except HTTPException:
                riga["errore"] = "importazione non più disponibile"
            else:
                riga.update(
                    fornitore=nomi.get(r.get("fornitore_id")) or (r.get("fornitore") or {}).get("denominazione"),
                    fornitore_nuovo=not r.get("fornitore_id"), numero=r.get("numero"), data=r.get("data"),
                    totale=r.get("totale"), valuta=r.get("valuta"), mancanti=r.get("mancanti") or [],
                    doppioni=_doppioni_import(con, r, sups))
                # stesso documento selezionato due volte in questo caricamento
                chiavi = [("file", r.get("sha256"))]
                if doppioni.norm_numero(r.get("numero")) and r.get("data"):
                    chiavi.append(("fattura", doppioni.norm_numero(r.get("numero")), r.get("data")))
                for k in chiavi:
                    if k[1] and k in viste:
                        riga["interni"].append(viste[k])
                    elif k[1]:
                        viste[k] = v["nome_file"]
        righe.append(riga)
    con.close()
    da_fare = sum(1 for r in righe if r["tok"] and not r["inv_id"] and not r["scartato"] and not r["errore"])
    return render(request, "td17/importa_lotto.html", lotto=lotto, creato=info.get("creato"), righe=righe,
                  da_fare=da_fare)


@router.post("/td17/fatture/importa/{tok}/scarta")
async def importa_scarta(request: Request, tok: str):
    await form_checked(request)
    info = _import_carica(tok)
    for p in db.importazioni_dir().glob(f"{tok}.*"):
        p.unlink(missing_ok=True)
    _lotto_segna(info.get("lotto"), tok, scartato=True)
    flash(request, f"{info['nome_file']} scartato.")
    return redirect(f"/td17/fatture/importa/lotto/{info['lotto']}" if info.get("lotto") else "/td17/fatture/importa")


def _importa_documento(dati: bytes, est: str, nome: str, s: dict, fornitori: list[dict]) -> str:
    """Salva il documento tra le importazioni, ne legge i dati e restituisce il token."""
    tok = secrets.token_urlsafe(24)
    (db.importazioni_dir() / f"{tok}.{est}").write_bytes(dati)
    testo = ""
    if est == "pdf":
        try:
            testo = estrazione.testo_pdf(dati)
        except Exception:
            testo = ""
    if testo.strip():
        r = estrazione.estrai_locale(testo, fornitori, s.get("azienda_piva", ""))
    else:
        r = {"origine": "locale", "fornitore_id": None, "fornitore": {}, "numero": "", "data": "",
             "data_operazione": "", "valuta": "EUR", "totale": "", "righe": [],
             "avvisi": ["Nessun testo leggibile nel documento (probabile scansione o immagine)."]}
        r["mancanti"] = estrazione.mancanti(r)
    _completa_cambio(r)
    r.update(file=f"{tok}.{est}", nome_file=nome, sha256=doppioni.impronta(dati))
    _import_salva(tok, r)
    return tok


@router.post("/td17/fatture/importa/{tok}/ai")
async def importa_ai(request: Request, tok: str):
    await form_checked(request)
    info = _import_carica(tok)
    if not estrazione.ai_disponibile():
        flash(request, "Lettura con AI non configurata (manca ANTHROPIC_API_KEY).", "err")
        return redirect(f"/td17/fatture/nuova?imp={tok}")
    con = db.connect()
    fornitori = _fornitori(con)
    con.close()
    dati = (db.importazioni_dir() / info["file"]).read_bytes()
    try:
        r = estrazione.estrai_ai(dati, info["file"], fornitori)
    except Exception as e:
        flash(request, f"Lettura con AI non riuscita: {e}", "err")
        return redirect(f"/td17/fatture/nuova?imp={tok}")
    _completa_cambio(r)
    r.update({k: info[k] for k in ("file", "nome_file", "sha256", "lotto") if k in info})
    _import_salva(tok, r)
    flash(request, "Dati letti con AI: controllarli prima di salvare.")
    return redirect(f"/td17/fatture/nuova?imp={tok}")


@router.get("/td17/fatture/importa/{tok}/documento")
def importa_documento(request: Request, tok: str):
    info = _import_carica(tok)
    return FileResponse(db.importazioni_dir() / info["file"], filename=info["nome_file"],
                        content_disposition_type="inline")


@router.get("/td17/fatture/nuova", response_class=HTMLResponse)
@router.get("/td17/fatture/{inv_id}/modifica", response_class=HTMLResponse)
def fattura_form(request: Request, inv_id: int | None = None, imp: str | None = None):
    con = db.connect()
    s = db.get_settings(con)
    sups = _fornitori(con)
    for x in sups:
        x["area"] = countries.area(x["paese"])
        ultimo = con.execute("SELECT tipo FROM td17_invoices WHERE supplier_id = ? ORDER BY id DESC LIMIT 1",
                             (x["id"],)).fetchone()
        x["tipo"] = ultimo["tipo"] if ultimo else ""  # proposto sulla prossima fattura dello stesso fornitore
    estratto = None
    if imp and not inv_id:
        estratto = _import_carica(imp)
        estratto["tok"] = imp
        estratto["doppioni"] = _doppioni_import(con, estratto, sups)
        sup_def = next((x for x in sups if x["id"] == estratto.get("fornitore_id")), None)
        righe = []
        for r in estratto.get("righe") or []:
            natura = r.get("natura") or ""
            aliq = s["aliquota_default"]
            if sup_def:  # il trattamento IVA dell'anagrafica prevale sul suggerimento
                natura = sup_def.get("natura_default") or ""
                aliq = sup_def.get("aliquota_default") or aliq
            righe.append({**r, "natura": natura, "aliquota": "0" if natura else aliq})
        oggi = dt.date.today().isoformat()
        inv = {"supplier_id": estratto.get("fornitore_id") or "nuovo",
               "numero": estratto.get("numero"), "data": estratto.get("data") or oggi,
               # Le fatture dei servizi online arrivano di norma via email il giorno di emissione:
               # si propone la data fattura, da correggere se ricevuta più tardi.
               "data_ricezione": estratto.get("data") or oggi,
               "data_operazione": estratto.get("data_operazione") or "",
               "valuta": estratto.get("valuta") or "EUR", "cambio": estratto.get("cambio") or "",
               "cambio_data": estratto.get("cambio_data") or "",
               "tipo": (sup_def or {}).get("tipo") or "", "nota_credito": _totale_negativo(estratto)}
        con.close()
        return render(request, "td17/fattura_form.html", inv=inv, righe=righe, fornitori=sups,
                      aliquota_default=s["aliquota_default"], estratto=estratto,
                      ai=estrazione.ai_disponibile(), paesi=countries.elenco_ordinato())
    if inv_id:
        v = carica_fattura(con, inv_id)
        if v["doc"] and v["doc"]["stato"] in ("inviato", "consegnato"):
            flash(request, "Il documento è già stato inviato: la fattura non è più modificabile.", "err")
            return redirect(f"/td17/fatture/{inv_id}")
        inv, righe = v["inv"], v["righe"]
    else:
        oggi = dt.date.today().isoformat()
        inv = {"data": oggi, "data_ricezione": oggi, "valuta": "EUR", "cambio": "1"}
        righe = []
    con.close()
    if not sups:
        flash(request, "Inserire prima almeno un fornitore.", "err")
        return redirect("/td17/fornitori/nuovo")
    return render(request, "td17/fattura_form.html", inv=inv, righe=righe, fornitori=sups,
                  aliquota_default=s["aliquota_default"], estratto=None, ai=False,
                  paesi=countries.elenco_ordinato())


def _totale_negativo(estratto: dict) -> bool:
    try:
        return T.D(estratto.get("totale")) < 0
    except T.ErroreTD17:
        return False


def _salva_allegato(inv_id: int, up: UploadFile, data: bytes) -> str:
    nome = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(up.filename or "fattura").name)[-100:]
    cartella = db.allegati_dir() / str(inv_id)
    cartella.mkdir(parents=True, exist_ok=True)
    (cartella / nome).write_bytes(data)
    return f"{inv_id}/{nome}"


@router.post("/td17/fatture/salva")
async def fattura_salva(request: Request):
    f = await form_checked(request)
    inv_id = int(f["id"]) if f.get("id") else None
    valuta = (f.get("valuta") or "EUR").strip().upper()
    imp = f.get("imp") or None
    nuovo_forn = None
    if f.get("supplier_id") == "nuovo":
        paese = (f.get("nf_paese") or "").strip().upper()
        nuovo_forn = dict(
            denominazione=(f.get("nf_denominazione") or "").strip(), paese=paese,
            id_codice=(f.get("nf_id_codice") or "").strip(), indirizzo=(f.get("nf_indirizzo") or "").strip(),
            numero_civico=(f.get("nf_numero_civico") or "").strip(), cap=(f.get("nf_cap") or "").strip(),
            comune=(f.get("nf_comune") or "").strip(), natura_default=f.get("nf_natura") or "",
            aliquota_default="0" if f.get("nf_natura") else (f.get("r_aliq") or "22.00"),
        )
        if not nuovo_forn["denominazione"] or len(paese) != 2 or not paese.isalpha():
            flash(request, "Nuovo fornitore: indicare almeno denominazione e codice paese (2 lettere).", "err")
            return redirect(request.headers.get("referer") or "/td17/fatture")
    vals = dict(
        supplier_id=0 if nuovo_forn else int(f["supplier_id"]),
        numero=(f.get("numero") or "").strip(),
        data=f.get("data") or "",
        data_ricezione=f.get("data_ricezione") or f.get("data") or "",
        data_operazione=f.get("data_operazione") or None,
        valuta=valuta,
        cambio="1" if valuta == "EUR" else (f.get("cambio") or "").replace(",", ".").strip(),
        cambio_data=None if valuta == "EUR" else (f.get("cambio_data") or None),
        descrizione=f.get("descrizione") or "",
        note=f.get("note") or "",
        tipo=f.get("tipo") or "",
        nota_credito=1 if f.get("nota_credito") else 0,
    )
    righe = []
    for desc, q, p, a, n in zip(f.getlist("r_desc"), f.getlist("r_qta"), f.getlist("r_prezzo"),
                                f.getlist("r_aliq"), f.getlist("r_natura")):
        if not (desc or "").strip() and not (p or "").strip():
            continue
        righe.append({"descrizione": desc.strip(), "quantita": (q or "1").replace(",", "."),
                      "prezzo": (p or "0").replace(",", "."),
                      "aliquota": "0" if n else (a or "22").replace(",", "."), "natura": n or None})
    errori = []
    if vals["tipo"] == T.DOGANA:
        errori.append(T.MSG_DOGANA)
    elif vals["tipo"] not in T.TIPI:
        errori.append("Indicare che cosa è stato acquistato: da questo dipende il tipo di documento.")
    if not vals["numero"] or not vals["data"]:
        errori.append("Numero e data della fattura estera sono obbligatori.")
    if valuta != "EUR":
        try:
            if T.D(vals["cambio"]) <= 0:
                raise T.ErroreTD17("x")
        except T.ErroreTD17:
            errori.append("Per una fattura in valuta indicare il cambio BCE (unità di valuta per 1 EUR).")
    try:
        T.calcola(righe, vals["cambio"] or "1")
        # Nota di credito scritta con importi positivi, come di solito sul documento: si cambia segno
        if vals["nota_credito"] and T.totale_righe(righe) > 0:
            for r in righe:
                r["prezzo"] = format(-T.D(r["prezzo"]), "f")
    except T.ErroreTD17 as e:
        errori.append(str(e))
    up = f.get("allegato")
    up_data = None
    if up is not None and getattr(up, "filename", ""):
        up_data = await up.read()
        if len(up_data) > MAX_UPLOAD:
            errori.append("Allegato troppo grande (max 15 MB).")
    if errori:
        flash(request, " ".join(errori), "err")
        return redirect(request.headers.get("referer") or "/td17/fatture")

    con = db.connect()
    imp_info = _import_carica(imp) if imp else None
    sha = doppioni.impronta(up_data) if up_data is not None else (imp_info or {}).get("sha256")
    if nuovo_forn:
        ident = {"fornitore_id": None, "id_codice": nuovo_forn["id_codice"],
                 "denominazione": nuovo_forn["denominazione"]}
    else:
        sup = con.execute("SELECT id, id_codice, denominazione FROM td17_suppliers WHERE id = ?",
                          (vals["supplier_id"],)).fetchone()
        ident = {"fornitore_id": vals["supplier_id"], "id_codice": sup["id_codice"] if sup else None,
                 "denominazione": sup["denominazione"] if sup else None}
    dop = doppioni.cerca(con, sha256=sha, numero=vals["numero"], data=vals["data"], escludi_id=inv_id, **ident)
    if dop:
        con.close()
        d = dop[0]
        flash(request, f"Fattura già registrata: n. {d['numero']} del {d['data']} di {d['fornitore']} "
                       f"({d['motivo']}). Non salvata.", "err")
        return redirect(request.headers.get("referer") or "/td17/fatture")
    try:
        with con:
            if nuovo_forn:
                cur = con.execute(
                    f"INSERT INTO td17_suppliers ({', '.join(nuovo_forn)}) VALUES ({', '.join('?' * len(nuovo_forn))})",
                    tuple(nuovo_forn.values()))
                vals["supplier_id"] = cur.lastrowid
            if inv_id:
                doc = con.execute("SELECT stato FROM td17_docs WHERE invoice_id = ?", (inv_id,)).fetchone()
                if doc and doc["stato"] in ("inviato", "consegnato"):
                    raise HTTPException(409, "Documento già inviato: fattura non modificabile.")
                sets = ", ".join(f"{k} = ?" for k in vals)
                con.execute(f"UPDATE td17_invoices SET {sets} WHERE id = ?", (*vals.values(), inv_id))
                con.execute("DELETE FROM td17_invoice_lines WHERE invoice_id = ?", (inv_id,))
            else:
                cur = con.execute(
                    f"INSERT INTO td17_invoices ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                    tuple(vals.values()))
                inv_id = cur.lastrowid
            for i, r in enumerate(righe, start=1):
                con.execute("INSERT INTO td17_invoice_lines(invoice_id, ordine, descrizione, quantita, prezzo, "
                            "aliquota, natura) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (inv_id, i, r["descrizione"], r["quantita"], r["prezzo"], r["aliquota"], r["natura"]))
            if up_data is not None:
                con.execute("UPDATE td17_invoices SET allegato = ?, allegato_sha256 = ? WHERE id = ?",
                            (_salva_allegato(inv_id, up, up_data), sha, inv_id))
            if imp and not nuovo_forn:
                # Completa i campi vuoti della scheda fornitore con l'indirizzo letto dalla fattura
                letto = imp_info.get("fornitore") or {}
                sup = con.execute("SELECT * FROM td17_suppliers WHERE id = ?", (vals["supplier_id"],)).fetchone()
                for k in ("indirizzo", "numero_civico", "cap", "comune"):
                    if sup and not (sup[k] or "").strip() and (letto.get(k) or "").strip():
                        con.execute(f"UPDATE td17_suppliers SET {k} = ? WHERE id = ?", (letto[k].strip(), sup["id"]))
            if up_data is None and imp:
                info = imp_info
                cartella = db.allegati_dir() / str(inv_id)
                cartella.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(db.importazioni_dir() / info["file"], cartella / info["nome_file"])
                con.execute("UPDATE td17_invoices SET allegato = ?, allegato_sha256 = ? WHERE id = ?",
                            (f"{inv_id}/{info['nome_file']}", info.get("sha256"), inv_id))
    except sqlite3.IntegrityError:
        con.close()
        flash(request, "Esiste già una fattura con lo stesso fornitore, numero e data.", "err")
        return redirect(request.headers.get("referer") or "/td17/fatture")
    con.close()
    if imp:  # importazione conclusa: elimina i file temporanei
        for p in db.importazioni_dir().glob(f"{imp}.*"):
            p.unlink(missing_ok=True)
    msg = f"Fattura {vals['numero']} salvata." + (" Nuovo fornitore creato in anagrafica." if nuovo_forn else "")
    lotto = (imp_info or {}).get("lotto")
    if lotto:
        _lotto_segna(lotto, imp, inv_id=inv_id)
        flash(request, msg)
        return redirect(f"/td17/fatture/importa/lotto/{lotto}")
    flash(request, msg)
    return redirect(f"/td17/fatture/{inv_id}")


@router.get("/td17/fatture/{inv_id}", response_class=HTMLResponse)
def fattura_dettaglio(request: Request, inv_id: int):
    con = db.connect()
    v = carica_fattura(con, inv_id)
    s = db.get_settings(con)
    con.close()
    errori = T.controlla(s, v["sup"], v["inv"], v["righe"])
    return render(request, "td17/fattura.html", v=v, errori=errori, oggi=dt.date.today())


@router.get("/td17/fatture/{inv_id}/allegato")
def fattura_allegato(request: Request, inv_id: int):
    con = db.connect()
    row = con.execute("SELECT allegato FROM td17_invoices WHERE id = ?", (inv_id,)).fetchone()
    con.close()
    if not row or not row["allegato"]:
        raise HTTPException(404)
    path = (db.allegati_dir() / row["allegato"]).resolve()
    if db.allegati_dir().resolve() not in path.parents or not path.exists():
        raise HTTPException(404)
    return FileResponse(path, filename=path.name)


@router.post("/td17/fatture/{inv_id}/elimina")
async def fattura_elimina(request: Request, inv_id: int):
    await form_checked(request)
    con = db.connect()
    if con.execute("SELECT 1 FROM td17_docs WHERE invoice_id = ?", (inv_id,)).fetchone():
        con.close()
        flash(request, "Impossibile eliminare: esiste già un documento numerato per questa fattura.", "err")
        return redirect(f"/td17/fatture/{inv_id}")
    with con:
        con.execute("DELETE FROM td17_invoices WHERE id = ?", (inv_id,))
    con.close()
    flash(request, "Fattura eliminata.")
    return redirect("/td17/fatture")


# --------------------------------------------------------------------------
# Generazione del documento
# --------------------------------------------------------------------------

@router.post("/td17/fatture/{inv_id}/genera")
async def genera_td17(request: Request, inv_id: int):
    await form_checked(request)
    con = db.connect()
    try:
        v = carica_fattura(con, inv_id)
        s = db.get_settings(con)
        errori = T.controlla(s, v["sup"], v["inv"], v["righe"])
        if errori:
            flash(request, "Correggere prima: " + " ".join(errori), "err")
            return redirect(f"/td17/fatture/{inv_id}")
        if v["doc"] and v["doc"]["stato"] in ("inviato", "consegnato"):
            t = v["doc"]["tipo"]
            flash(request, f"{t} già inviato: per correggerlo serve un {t} di rettifica.", "err")
            return redirect(f"/td17/fatture/{inv_id}")
        d_doc, tipo = v["data_doc"], v["inv"]["tipo"]
        con.execute("BEGIN IMMEDIATE")
        if v["doc"] and v["doc"]["tipo"] == tipo:
            numero = v["doc"]["numero"]
            anno, seq = con.execute("SELECT anno, seq FROM td17_docs WHERE id = ?", (v["doc"]["id"],)).fetchone()
        else:  # documento nuovo, oppure tipo corretto dopo la generazione: numero della serie giusta
            anno = d_doc.year
            seq = con.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM td17_docs WHERE tipo = ? AND anno = ?",
                              (tipo, anno)).fetchone()[0]
            numero = s[db.chiave_numerazione(tipo)].format(anno=anno, n=seq)
        prog_n = int(s["progressivo_invio_next"] or "1")
        progressivo = f"{prog_n:05d}"
        db.set_setting(con, "progressivo_invio_next", str(prog_n + 1))
        xml = T.build_xml(s, v["sup"], v["inv"], v["righe"], numero, d_doc, progressivo)
        nome = T.nome_file(s, progressivo)
        if v["doc"]:
            con.execute("UPDATE td17_docs SET tipo = ?, anno = ?, seq = ?, numero = ?, data = ?, "
                        "progressivo_invio = ?, nome_file = ?, xml = ?, "
                        "stato = 'generato', updated_at = datetime('now') WHERE id = ?",
                        (tipo, anno, seq, numero, d_doc.isoformat(), progressivo, nome, xml, v["doc"]["id"]))
        else:
            con.execute("INSERT INTO td17_docs(invoice_id, tipo, anno, seq, numero, data, progressivo_invio, "
                        "nome_file, xml) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (inv_id, tipo, anno, seq, numero, d_doc.isoformat(), progressivo, nome, xml))
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    esito = T.valida_xsd(xml)
    if esito is None:
        flash(request, f"{tipo} n. {numero} generato ({nome}). Validazione XSD non attiva.")
    elif esito:
        flash(request, f"{tipo} n. {numero} generato ma NON valido secondo lo schema: " + "; ".join(esito[:5]), "err")
    else:
        flash(request, f"{tipo} n. {numero} generato e validato con lo schema ufficiale ({nome}).")
    return redirect(f"/td17/fatture/{inv_id}")


@router.get("/td17/doc/{doc_id}/xml")
def scarica_xml(request: Request, doc_id: int, inline: int = 0):
    con = db.connect()
    row = con.execute("SELECT nome_file, xml FROM td17_docs WHERE id = ?", (doc_id,)).fetchone()
    con.close()
    if not row:
        raise HTTPException(404)
    disp = "inline" if inline else "attachment"
    return Response(row["xml"], media_type="application/xml",
                    headers={"Content-Disposition": f'{disp}; filename="{row["nome_file"]}"'})


@router.post("/td17/doc/{doc_id}/stato")
async def td17_stato(request: Request, doc_id: int):
    f = await form_checked(request)
    stato = f.get("stato")
    if stato not in ("generato", "inviato", "consegnato", "scartato"):
        raise HTTPException(400)
    con = db.connect()
    row = con.execute("SELECT invoice_id FROM td17_docs WHERE id = ?", (doc_id,)).fetchone()
    if not row:
        raise HTTPException(404)
    with con:
        con.execute("UPDATE td17_docs SET stato = ?, sdi_id = ?, sdi_data = ?, sdi_note = ?, "
                    "updated_at = datetime('now') WHERE id = ?",
                    (stato, (f.get("sdi_id") or "").strip() or None, f.get("sdi_data") or None,
                     f.get("sdi_note") or None, doc_id))
    con.close()
    flash(request, f"Stato aggiornato: {STATI_FATTURA[stato][0]}.")
    return redirect(f"/td17/fatture/{row['invoice_id']}")


# --------------------------------------------------------------------------
# Registro dei documenti (sezionali) e impostazioni
# --------------------------------------------------------------------------

@router.get("/td17/registro", response_class=HTMLResponse)
def registro(request: Request, anno: int | None = None):
    anno = anno or dt.date.today().year
    con = db.connect()
    docs = [dict(r) for r in con.execute(
        "SELECT d.*, i.numero AS fatt_numero, i.data AS fatt_data, s.denominazione, s.paese "
        "FROM td17_docs d JOIN td17_invoices i ON i.id = d.invoice_id JOIN td17_suppliers s ON s.id = i.supplier_id "
        "WHERE d.anno = ? ORDER BY d.tipo, d.seq", (anno,))]
    for d in docs:
        v = carica_fattura(con, d["invoice_id"])
        d["calc"] = v["calc"]
    anni = [r["anno"] for r in con.execute("SELECT DISTINCT anno FROM td17_docs ORDER BY anno DESC")]
    con.close()
    return render(request, "td17/registro.html", docs=docs, anno=anno, anni=anni or [anno])


@router.get("/td17/impostazioni", response_class=HTMLResponse)
def impostazioni(request: Request):
    con = db.connect()
    s = db.get_settings(con)
    con.close()
    return render(request, "td17/impostazioni.html", s=s, xsd=(T.SCHEMA_DIR / "Schema_VFPR12.xsd").exists())


@router.post("/td17/impostazioni")
async def impostazioni_salva(request: Request):
    f = await form_checked(request)
    con = db.connect()
    errori = []
    attuali = db.get_settings(con)
    esempi = {}
    for t in T.TIPI:
        k = db.chiave_numerazione(t)
        formato = (f.get(k) if k in f else attuali[k]).strip()
        try:
            uno, due = formato.format(anno=2026, n=1), formato.format(anno=2026, n=2)
            altro_anno = formato.format(anno=2027, n=1)
        except (KeyError, ValueError, IndexError):
            errori.append(f"Formato numerazione {t} non valido (usare {{anno}} e {{n:04d}}).")
            continue
        if len({uno, due, altro_anno}) < 3 or len(uno) > 20:
            errori.append(f"Formato numerazione {t}: deve contenere {{anno}} e {{n}} e non superare 20 caratteri.")
        if uno in esempi:
            errori.append(f"{esempi[uno]} e {t} hanno la stessa numerazione: usare formati diversi.")
        esempi[uno] = t
    try:
        T.D(f.get("aliquota_default") or "22")
    except T.ErroreTD17:
        errori.append("Aliquota predefinita non valida.")
    if errori:
        con.close()
        flash(request, " ".join(errori), "err")
        return redirect("/td17/impostazioni")
    with con:
        for k in db.DEFAULT_SETTINGS:
            if k in f and k != "progressivo_invio_next":
                db.set_setting(con, k, (f.get(k) or "").strip())
    con.close()
    flash(request, "Impostazioni salvate.")
    return redirect("/td17/impostazioni")


@router.get("/td17/api/cambio")
def api_cambio(request: Request, valuta: str, data: str):
    try:
        c, d = fx.cambio_bce(valuta, dt.date.fromisoformat(data))
        return {"cambio": c, "data": d}
    except Exception as e:  # rete assente, valuta sconosciuta...
        return JSONResponse({"errore": str(e)}, status_code=502)
