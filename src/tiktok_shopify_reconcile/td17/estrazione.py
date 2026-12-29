"""Estrazione dei dati dalla fattura del fornitore estero.

Modalità ibrida:
1. lettura locale (testo del PDF + regole): gratuita, nulla esce dal server;
2. lettura con AI (Claude, API Anthropic): solo su richiesta esplicita
   dell'utente, fattura per fattura. Il documento viene inviato ad Anthropic.

Entrambe restituiscono lo stesso dizionario:
{
  "origine": "locale" | "ai",
  "fornitore_id": int | None,          # fornitore già in anagrafica riconosciuto
  "fornitore": {denominazione, paese, id_codice, indirizzo, numero_civico, comune, cap},
  "numero", "data", "data_operazione", "valuta", "totale",
  "righe": [{descrizione, quantita, prezzo, natura}],
  "avvisi": [str], "mancanti": [str]
}
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import os
import re
from decimal import Decimal, InvalidOperation

from .countries import EU

MODELLO_AI = "claude-opus-5-5"  # modificabile con TD17_AI_MODELLO

# --------------------------------------------------------------------------
# Utilità
# --------------------------------------------------------------------------

MESI = {
    # inglese
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    # italiano
    "gen": 1, "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "mag": 5, "maggio": 5,
    "giu": 6, "giugno": 6, "lug": 7, "luglio": 7, "ago": 8, "agosto": 8, "set": 9, "settembre": 9,
    "ott": 10, "ottobre": 10, "novembre": 11, "dic": 12, "dicembre": 12,
    # tedesco / francese / spagnolo (forme principali)
    "januar": 1, "februar": 2, "märz": 3, "maerz": 3, "mai": 5, "juni": 6, "juli": 7,
    "oktober": 10, "dezember": 12, "janvier": 1, "février": 2, "fevrier": 2, "mars": 3,
    "avril": 4, "juin": 6, "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10,
    "décembre": 12, "decembre": 12, "enero": 1, "febrero": 2, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "septiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
}
_MESI_RE = "|".join(sorted((re.escape(k) for k in MESI), key=len, reverse=True))

RE_DATA_ISO = re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")
RE_DATA_NUM = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b")
RE_DATA_MD = re.compile(rf"\b({_MESI_RE})\.?\s+(\d{{1,2}}),?\s+(20\d{{2}})\b", re.I)
RE_DATA_DM = re.compile(rf"\b(\d{{1,2}})\.?\s+({_MESI_RE})\.?,?\s+(20\d{{2}})\b", re.I)

RE_IMPORTO = r"(-?\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{2})|-?\d+(?:[.,]\d{2})?)"
SIMBOLI = {"€": "EUR", "£": "GBP", "US$": "USD", "CA$": "CAD", "A$": "AUD", "CHF": "CHF", "$": "USD"}
VALUTE = ["EUR", "USD", "GBP", "CHF", "CAD", "AUD", "JPY", "SEK", "DKK", "NOK", "PLN", "CZK", "HUF", "SGD", "HKD"]

EU_VAT = re.compile(r"\b(" + "|".join(sorted(EU | {"EL", "CHE", "GB"})) + r")[ .-]?(U?[0-9A-Z][0-9A-Z. -]{6,13}[0-9A-Z])\b")
RE_SOCIETA = re.compile(r"^\s*(.{2,70}?\b(?:Ltd\.?|Limited|Inc\.?|LLC|L\.L\.C\.|GmbH|S\.?A\.?S?|B\.?V\.?|AG|PLC|"
                        r"Corp\.?|Corporation|SARL|S\.?L\.?|AB|ApS|Oy|sp\. z o\.o\.|s\.r\.o\.|Pte\.? Ltd\.?))\s*(?:[-,|]|$)",
                        re.I | re.M)


def parse_importo(s: str) -> Decimal | None:
    s = s.strip().replace(" ", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        intp, _, dec = s.rpartition(",")
        s = (intp.replace(",", "") + "." + dec) if len(dec) == 2 else s.replace(",", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _data(y, m, d) -> dt.date | None:
    try:
        return dt.date(int(y), int(m), int(d))
    except ValueError:
        return None


def trova_date(testo: str, preferisci_usa: bool = False) -> list[tuple[int, dt.date, bool]]:
    """Tutte le date nel testo: (posizione, data, ambigua)."""
    out = []
    for m in RE_DATA_ISO.finditer(testo):
        d = _data(*m.groups())
        if d:
            out.append((m.start(), d, False))
    for m in RE_DATA_NUM.finditer(testo):
        a, b, y = (int(x) for x in m.groups())
        ambigua = a <= 12 and b <= 12 and a != b
        d = _data(y, a, b) if (preferisci_usa and a <= 12) or b > 12 else _data(y, b, a)
        if d:
            out.append((m.start(), d, ambigua))
    for m in RE_DATA_MD.finditer(testo):
        d = _data(m.group(3), MESI[m.group(1).lower()], m.group(2))
        if d:
            out.append((m.start(), d, False))
    for m in RE_DATA_DM.finditer(testo):
        d = _data(m.group(3), MESI[m.group(2).lower()], m.group(1))
        if d:
            out.append((m.start(), d, False))
    return sorted(out)


def testo_pdf(dati: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(dati))
    return "\n".join((p.extract_text() or "") for p in reader.pages[:10])


def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _parole_chiave(nome: str) -> list[str]:
    stop = {"LTD", "LIMITED", "INC", "LLC", "GMBH", "SRL", "SPA", "SAS", "SA", "BV", "AG", "PLC",
            "CORP", "CORPORATION", "COMPANY", "CO", "THE", "EUROPE", "IRELAND", "SARL", "AB", "AS", "OY"}
    return [w for w in re.findall(r"[A-Z0-9]{3,}", (nome or "").upper()) if w not in stop]


NOMI_PAESI = {
    "IRELAND": "IE", "IRLANDA": "IE", "UNITED STATES": "US", "USA": "US", "U.S.A.": "US", "STATI UNITI": "US",
    "UNITED KINGDOM": "GB", "UK": "GB", "REGNO UNITO": "GB", "GERMANY": "DE", "DEUTSCHLAND": "DE",
    "GERMANIA": "DE", "FRANCE": "FR", "FRANCIA": "FR", "NETHERLANDS": "NL", "THE NETHERLANDS": "NL",
    "PAESI BASSI": "NL", "LUXEMBOURG": "LU", "LUSSEMBURGO": "LU", "SPAIN": "ES", "SPAGNA": "ES",
    "SWITZERLAND": "CH", "SVIZZERA": "CH", "CANADA": "CA", "AUSTRALIA": "AU", "SINGAPORE": "SG",
    "BELGIUM": "BE", "BELGIO": "BE", "AUSTRIA": "AT", "SWEDEN": "SE", "SVEZIA": "SE", "DENMARK": "DK",
    "POLAND": "PL", "PORTUGAL": "PT", "MALTA": "MT", "CYPRUS": "CY", "ISRAEL": "IL", "LITHUANIA": "LT",
    "ESTONIA": "EE", "CZECH REPUBLIC": "CZ", "CZECHIA": "CZ", "NORWAY": "NO", "JAPAN": "JP",
}
RE_RIGA_FISCALE = re.compile(r"^\s*(?:VAT|IVA|TAX|EIN|ABN|GST|UID|USt|TVA|P\.?\s?IVA|Reg)", re.I)


def indirizzo_dopo(testo: str, nome: str) -> dict:
    """Indirizzo nelle righe subito sotto la ragione sociale (blocco intestazione del fornitore).

    Es.  Shopify International Limited / 2nd Floor, 1-2 Victoria Buildings / Haddington Road /
         Dublin 4, D04 XN32, Ireland / IVA IE...
    """
    righe = [r.strip() for r in testo.splitlines()]
    chiave = _norm(nome)
    for i, r in enumerate(righe):
        if not chiave or _norm(r) != chiave and not (_norm(r).startswith(chiave) and len(_norm(r)) - len(chiave) < 4):
            continue
        blocco = []
        for r2 in righe[i + 1:i + 7]:
            if not r2 or RE_RIGA_FISCALE.match(r2) or "@" in r2 or "http" in r2.lower():
                break
            blocco.append(r2)
        if len(blocco) < 2:
            continue
        *via, citta = blocco
        parti = [p.strip() for p in citta.split(",") if p.strip()]
        paese = ""
        if parti and parti[-1].upper().strip(".") in NOMI_PAESI or (parti and parti[-1].upper() in NOMI_PAESI):
            paese = NOMI_PAESI.get(parti.pop().upper().strip("."), "")
        if not parti:
            continue
        comune = parti[0]
        cap = ", ".join(parti[1:])
        # "Rome 00143" / "Tempe AZ 85284": separa il codice postale finale
        m = re.match(r"^(.*?\D)\s+([A-Z]{0,2}\s?\d[\d\s-]{2,9})$", comune)
        if m and not cap:
            comune, cap = m.group(1).strip(), m.group(2).strip()
        return {"indirizzo": ", ".join(via)[:60], "comune": comune[:60], "cap": cap[:20], "paese": paese}
    return {}


# --------------------------------------------------------------------------
# Estrazione locale
# --------------------------------------------------------------------------

KW_NUMERO = re.compile(
    r"\b(?:invoice|facture|rechnung|factura|fattura|receipt|bill|nota)[ \t]*"
    r"(?:number|numero|num\.?|no\.?|nr\.?|n\.|n°|#|id)?[ \t]*[:#.]?[ \t]*"
    r"([A-Z0-9][A-Z0-9\-/_.]{1,30})", re.I)
KW_DATA = [re.compile(p, re.I) for p in (
    r"(invoice date|date of issue|issue date|data fattura|data documento|rechnungsdatum|"
    r"date de facture|fecha de factura|billing date|date issued|issued on)",
    r"(?<!due )(?<!payment )\b(date|datum|data|fecha)\b",
)]
KW_TOTALE = [
    r"(?:total due|amount due|balance due|grand total|invoice total|total amount|total payable|"
    r"totale (?:documento|fattura|da pagare)|gesamtbetrag|montant total|importe total|total eur|total usd)",
    r"(?:total|totale|gesamt|summe|importe)",
]
KW_SUBTOTALE = r"(?:subtotal|sub-total|net amount|imponibile|nettobetrag|total excl\.? (?:vat|tax)|total net)"
KW_PERIODO = re.compile(r"(?:service period|billing period|period|periodo)\s*[:\-]?\s*(.{0,60})", re.I)


def _importo_dopo(testo: str, kw: str) -> list[Decimal]:
    pat = re.compile(kw + r"[^\n\d-]{0,40}?" + RE_IMPORTO, re.I)
    vals = []
    for m in pat.finditer(testo):
        v = parse_importo(m.group(1))
        if v is not None:
            vals.append(v)
    return vals


def estrai_locale(testo: str, fornitori: list[dict], piva_azienda: str = "") -> dict:
    avvisi: list[str] = []
    t = testo or ""
    up = t.upper()

    # Valuta
    conteggi = {v: len(re.findall(rf"\b{v}\b", up)) for v in VALUTE}
    for sim, cod in SIMBOLI.items():
        if len(sim) == 1 or not sim.isalpha():
            conteggi[cod] = conteggi.get(cod, 0) + t.count(sim)
    valuta = max(conteggi, key=conteggi.get) if any(conteggi.values()) else ""

    # Fornitore: per identificativo fiscale, poi per nome
    vat_trovati = []
    for m in EU_VAT.finditer(up):
        cod = _norm(m.group(1) + m.group(2))
        if sum(c.isdigit() for c in cod) < 6:   # es. "LTD - 1 DOCK ROAD" non è una partita IVA
            continue
        if piva_azienda and cod.endswith(_norm(piva_azienda)):
            continue
        vat_trovati.append(cod)
    m = re.search(r"(?:VAT|TAX|EIN|ABN|GST|UID|USt|TVA|IVA)[\s-]*(?:ID|NO\.?|NUMBER|REG\.?(?:ISTRATION)?(?: NO\.?)?|IDNR\.?)?"
                  r"[ \t]*[:#]?[ \t]*([A-Z]{0,3}[ -]?[0-9][0-9A-Z -]{5,16}[0-9A-Z])", up)
    if m:
        cod = _norm(m.group(1))
        if not (piva_azienda and cod.endswith(_norm(piva_azienda))):
            vat_trovati.append(cod)
    fornitore_id, fornitore = None, {}
    norm_t = _norm(t)
    for f in fornitori:
        idc = _norm(f.get("id_codice"))
        if idc and len(idc) >= 6 and (idc in norm_t or any(v.endswith(idc) or idc.endswith(v) for v in vat_trovati)):
            fornitore_id = f["id"]
            break
    if not fornitore_id:
        for f in fornitori:
            parole = _parole_chiave(f.get("denominazione"))
            if parole and all(p in up for p in parole[:2]):
                fornitore_id = f["id"]
                break
    if not fornitore_id:
        if vat_trovati:
            v = vat_trovati[0]
            paese = v[:2] if v[:2].isalpha() else ""
            fornitore = {"id_codice": v, "paese": "GR" if paese == "EL" else paese}
        # Ragione sociale: prima riga con forma societaria che non sia l'azienda cliente
        for m in RE_SOCIETA.finditer(t):
            nome = " ".join(m.group(1).split())
            if not re.search(r"\b(bill|invoice|to|cliente|customer)\b\s*:", nome, re.I):
                fornitore["denominazione"] = nome
                avvisi.append(f"Ragione sociale del nuovo fornitore dedotta dal testo («{nome}»): verificarla, "
                              "insieme a indirizzo e paese.")
                break
        if fornitore.get("denominazione"):
            ind = indirizzo_dopo(t, fornitore["denominazione"])
            if ind.get("paese") and not fornitore.get("paese"):
                fornitore["paese"] = ind["paese"]
            fornitore.update({k: v for k, v in ind.items() if k != "paese" and v})
    else:
        # Fornitore già in anagrafica: l'indirizzo letto serve a completare la scheda se è vuota
        sup = next(f for f in fornitori if f["id"] == fornitore_id)
        fornitore = {k: v for k, v in indirizzo_dopo(t, sup["denominazione"]).items() if k != "paese" and v}
        if fornitore.get("indirizzo") and not (sup.get("indirizzo") or "").strip():
            avvisi.append(f"Indirizzo del fornitore letto dalla fattura ({fornitore['indirizzo']}, "
                          f"{fornitore.get('comune', '')}): verrà aggiunto alla sua scheda al salvataggio.")

    # Numero
    numero = ""
    for m in KW_NUMERO.finditer(t):
        cand = m.group(1).strip(".-/")
        if any(c.isdigit() for c in cand) and not RE_DATA_ISO.fullmatch(cand) \
                and not re.fullmatch(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", cand):
            numero = cand
            break

    # Date
    usa = valuta == "USD" or (fornitore.get("paese") == "US")
    date = trova_date(t, preferisci_usa=usa)
    data = None
    for kw_re in KW_DATA:
        for kw in kw_re.finditer(t):
            vicine = [d for d in date if 0 <= d[0] - kw.end() <= 40]
            if vicine:
                data = vicine[0]
                break
        if data:
            break
    if not data and date:
        data = date[0]
    if data and data[2]:
        avvisi.append(f"Data {data[1].isoformat()} ambigua (giorno/mese): verificarla.")

    # Importi
    totale = None
    for kw in KW_TOTALE:
        vals = _importo_dopo(t, kw)
        if vals:
            totale = vals[-1] if kw == KW_TOTALE[0] else max(vals)
            break
    subtot = _importo_dopo(t, KW_SUBTOTALE)
    imponibile = subtot[-1] if subtot else totale
    if subtot and totale and totale > subtot[-1]:
        avvisi.append("La fattura sembra addebitare un'imposta: per il TD17 si usa l'imponibile "
                      "(verificare che il fornitore non abbia applicato IVA estera per errore).")

    descr = f"Servizi come da fattura {numero}".strip() if numero else "Servizi come da fattura"
    m = KW_PERIODO.search(t)
    if m and m.group(1).strip():
        descr += " - periodo " + " ".join(m.group(1).split())[:60]

    ris = {
        "origine": "locale",
        "fornitore_id": fornitore_id,
        "fornitore": fornitore,
        "numero": numero,
        "data": data[1].isoformat() if data else "",
        "data_operazione": "",
        "valuta": valuta or "EUR",
        "totale": str(imponibile) if imponibile is not None else "",
        "righe": [{"descrizione": descr, "quantita": "1",
                   "prezzo": str(imponibile) if imponibile is not None else "", "natura": ""}],
        "avvisi": avvisi,
    }
    if not valuta:
        avvisi.append("Valuta non riconosciuta: impostata EUR.")
    ris["mancanti"] = mancanti(ris)
    return ris


def mancanti(r: dict) -> list[str]:
    out = []
    if not r.get("fornitore_id") and not (r.get("fornitore") or {}).get("denominazione"):
        out.append("fornitore")
    for k, label in [("numero", "numero fattura"), ("data", "data fattura"), ("totale", "importo")]:
        if not r.get(k):
            out.append(label)
    return out


# --------------------------------------------------------------------------
# Estrazione con AI (Claude)
# --------------------------------------------------------------------------

SCHEMA_AI = {
    "type": "object",
    "properties": {
        "fornitore": {
            "type": "object",
            "properties": {
                "denominazione": {"type": "string"},
                "paese": {"type": "string", "description": "ISO 3166-1 alpha-2 del paese della sede"},
                "id_fiscale": {"type": "string", "description": "VAT/Tax ID del fornitore, vuoto se assente"},
                "indirizzo": {"type": "string"},
                "numero_civico": {"type": "string"},
                "citta": {"type": "string"},
                "codice_postale": {"type": "string"},
            },
            "required": ["denominazione", "paese", "id_fiscale", "indirizzo", "numero_civico", "citta",
                         "codice_postale"],
            "additionalProperties": False,
        },
        "numero": {"type": "string"},
        "data": {"type": "string", "description": "data fattura YYYY-MM-DD"},
        "data_operazione": {"type": "string", "description": "data di effettuazione/pagamento YYYY-MM-DD se diversa, altrimenti vuoto"},
        "valuta": {"type": "string", "description": "codice ISO 4217"},
        "righe": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "descrizione": {"type": "string"},
                    "quantita": {"type": "number"},
                    "prezzo_unitario": {"type": "number", "description": "al netto di eventuali imposte"},
                    "natura": {"type": "string", "enum": ["", "N4", "N3.4", "N2.2"]},
                },
                "required": ["descrizione", "quantita", "prezzo_unitario", "natura"],
                "additionalProperties": False,
            },
        },
        "imponibile": {"type": "number"},
        "imposta_addebitata": {"type": "number", "description": "imposta indicata in fattura dal fornitore, 0 se nessuna"},
        "avvisi": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["fornitore", "numero", "data", "data_operazione", "valuta", "righe", "imponibile",
                 "imposta_addebitata", "avvisi"],
    "additionalProperties": False,
}

SYSTEM_AI = """Estrai i dati da una fattura emessa da un fornitore estero a un'azienda italiana \
(committente), per preparare l'integrazione/autofattura (TD17 per i servizi, TD18 o TD19 per i beni).

Regole:
- Il fornitore è chi emette la fattura, non il cliente italiano: non confondere i loro dati.
- Importi come numeri, nella valuta della fattura, al netto di imposte; le righe devono sommare all'imponibile.
- Sconti e crediti: riportali come righe con prezzo negativo. Se il documento è una nota di credito, \
tutti gli importi e il totale sono negativi.
- Date in formato YYYY-MM-DD. Per date numeriche ambigue usa la convenzione del paese del fornitore \
(es. Stati Uniti mese/giorno) e segnalalo in avvisi.
- natura: "N4" per servizi finanziari/bancari esenti (commissioni bancarie, bonifici, cambio valuta, \
fee di pagamento su conti), "N2.2" se il servizio chiaramente non è rilevante in Italia, \
altrimenti "" (servizi imponibili: domini, hosting, email, software, pubblicità, consulenze).
- Se il fornitore ha addebitato IVA o altra imposta, riportala in imposta_addebitata e aggiungi un avviso.
- Se un dato non è presente lascia la stringa vuota: non inventare.
- avvisi in italiano, brevi."""


def ai_disponibile() -> bool:
    if os.environ.get("TD17_AI_ABILITATA", "1") == "0":
        return False
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                or os.environ.get("TD17_AI_ABILITATA") == "1")


def _blocco_documento(dati: bytes, nome: str) -> dict:
    b64 = base64.standard_b64encode(dati).decode("ascii")
    est = nome.lower().rsplit(".", 1)[-1]
    if est == "pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
    media = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}.get(est)
    if not media:
        raise ValueError("Formato non supportato per la lettura con AI (usare PDF, PNG o JPG).")
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}}


def chiama_ai(dati: bytes, nome: str, client=None) -> dict:
    """Invia il documento a Claude e ritorna il JSON grezzo conforme a SCHEMA_AI."""
    import anthropic
    client = client or anthropic.Anthropic()
    resp = client.beta.messages.create(
        model=os.environ.get("TD17_AI_MODELLO") or MODELLO_AI,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SYSTEM_AI,
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA_AI}},
        messages=[{"role": "user", "content": [
            _blocco_documento(dati, nome),
            {"type": "text", "text": "Estrai i dati di questa fattura."},
        ]}],
    )
    if resp.stop_reason == "refusal":
        raise ValueError("Il servizio AI ha rifiutato la richiesta per questo documento.")
    if resp.stop_reason == "max_tokens":
        raise ValueError("Risposta AI incompleta (documento troppo lungo).")
    testo = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(testo)


def estrai_ai(dati: bytes, nome: str, fornitori: list[dict], client=None) -> dict:
    j = chiama_ai(dati, nome, client)
    f = j.get("fornitore") or {}
    paese = (f.get("paese") or "").strip().upper()[:2]
    if paese == "EL":
        paese = "GR"
    forn = {
        "denominazione": (f.get("denominazione") or "").strip(),
        "paese": paese,
        "id_codice": (f.get("id_fiscale") or "").strip(),
        "indirizzo": (f.get("indirizzo") or "").strip(),
        "numero_civico": (f.get("numero_civico") or "").strip(),
        "comune": (f.get("citta") or "").strip(),
        "cap": (f.get("codice_postale") or "").strip(),
    }
    # Riconosci un fornitore già in anagrafica
    fornitore_id = None
    idc = _norm(forn["id_codice"])
    for s in fornitori:
        sid = _norm(s.get("id_codice"))
        if idc and sid and (idc.endswith(sid) or sid.endswith(idc)):
            fornitore_id = s["id"]
            break
    if not fornitore_id:
        parole = _parole_chiave(forn["denominazione"])
        for s in fornitori:
            if parole and parole[:2] == _parole_chiave(s.get("denominazione"))[:2]:
                fornitore_id = s["id"]
                break
    righe = [{
        "descrizione": (r.get("descrizione") or "").strip()[:1000],
        "quantita": str(r.get("quantita") or 1),
        "prezzo": str(Decimal(str(r.get("prezzo_unitario") or 0)).quantize(Decimal("0.00000001")).normalize()),
        "natura": r.get("natura") or "",
    } for r in (j.get("righe") or [])]
    avvisi = list(j.get("avvisi") or [])
    if (j.get("imposta_addebitata") or 0) > 0:
        avvisi.append(f"Il fornitore ha addebitato un'imposta di {j['imposta_addebitata']}: "
                      "il TD17 si calcola sull'imponibile.")

    def _iso(s):
        try:
            return dt.date.fromisoformat((s or "").strip()).isoformat()
        except ValueError:
            return ""

    ris = {
        "origine": "ai",
        "fornitore_id": fornitore_id,
        "fornitore": {} if fornitore_id else forn,
        "numero": (j.get("numero") or "").strip()[:20],
        "data": _iso(j.get("data")),
        "data_operazione": _iso(j.get("data_operazione")),
        "valuta": (j.get("valuta") or "EUR").strip().upper()[:3],
        "totale": str(j.get("imponibile") or ""),
        "righe": righe,
        "avvisi": avvisi,
    }
    ris["mancanti"] = mancanti(ris)
    return ris
