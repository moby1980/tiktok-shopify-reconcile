"""Regole TD17, TD18, TD19 e generazione XML FatturaPA (FPR12).

Riferimento: Guida AdE "Compilazione fatture elettroniche e esterometro" v1.9
(5 marzo 2024), pag. 11-13 (TD17), 13-15 (TD18), 15-17 (TD19) e 33-36 (codici Natura).
"""
from __future__ import annotations

import calendar
import datetime as dt
import xml.etree.ElementTree as ET
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from .countries import area

NS = "http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2"
NS_DS = "http://www.w3.org/2000/09/xmldsig#"
NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"

# Tipo di documento secondo ciò che si è acquistato.
TIPI = {
    "TD17": {"acquisto": "Servizi da fornitore estero (software, domini, commissioni…)",
             "breve": "servizi", "nature": ("", "N2.2", "N3.4", "N4")},
    "TD18": {"acquisto": "Merce spedita da un altro Paese UE",
             "breve": "beni da UE", "nature": ("", "N3.4", "N3.5", "N3.6", "N4")},
    "TD19": {"acquisto": "Merce già in Italia (o da San Marino) venduta da fornitore estero",
             "breve": "beni già in Italia", "nature": ("", "N2.2", "N3.5", "N3.6", "N4")},
}
# Scelta offerta nel modulo ma senza documento da generare.
DOGANA = "DOGANA"
MSG_DOGANA = ("Merce importata da fuori UE: l'IVA si assolve in dogana e si registra la bolletta doganale. "
              "Non si genera nessun TD17/18/19 e la fattura non va inserita qui.")

# Codici Natura ammessi (guida AdE pag. 13-17, 33-36).
NATURE = {
    "": "Imponibile (reverse charge con IVA)",
    "N2.2": "N2.2 – Non soggette, altri casi (acquisti non rilevanti in Italia)",
    "N3.4": "N3.4 – Non imponibili (es. servizi internazionali art. 9)",
    "N3.5": "N3.5 – Non imponibili con dichiarazione d'intento (plafond)",
    "N3.6": "N3.6 – Non imponibili, beni in deposito IVA",
    "N4": "N4 – Esenti (es. commissioni/servizi finanziari art. 10)",
}

RIF_NORMATIVO = {
    "N2.2": "Operazione non soggetta - art. 1 c.3-bis D.Lgs. 127/2015",
    "N3.4": "Non imponibile art. 9 DPR 633/72",
    "N3.5": "Non imponibile art. 8 c.1 lett. c) DPR 633/72 - dichiarazione d'intento",
    "N3.6": "Non imponibile art. 50-bis c.4 DL 331/93",
    "N4": "Esente art. 10 DPR 633/72",
}
# Per gli acquisti intracomunitari la norma di riferimento è diversa.
RIF_NORMATIVO_TD18 = {"N3.4": "Non imponibile art. 42 DL 331/93", "N4": "Esente art. 42 DL 331/93"}

CENT = Decimal("0.01")


class ErroreTD17(ValueError):
    pass


def D(v, default: str = "0") -> Decimal:
    """Decimale da stringa (accetta la virgola come separatore)."""
    if v is None or str(v).strip() == "":
        v = default
    try:
        return Decimal(str(v).strip().replace(" ", "").replace(",", "."))
    except InvalidOperation as e:
        raise ErroreTD17(f"Valore numerico non valido: {v!r}") from e


def r2(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_dec(x: Decimal, min_dec: int = 2, max_dec: int = 8) -> str:
    """Formato FatturaPA: punto decimale, da 2 a 8 decimali."""
    q = x.quantize(Decimal(1).scaleb(-max_dec), rounding=ROUND_HALF_UP).normalize()
    s = format(q, "f")
    intp, _, dec = s.partition(".")
    dec = dec.ljust(min_dec, "0")
    return f"{intp}.{dec}"


def parse_date(s: str | None) -> dt.date | None:
    if not s:
        return None
    return dt.date.fromisoformat(s)


# --------------------------------------------------------------------------
# Regole di data e scadenza
# --------------------------------------------------------------------------

def usa_data_ricezione(paese: str, tipo: str = "TD17") -> bool:
    """True: integrazione, vale la ricezione. False: autofattura, vale l'effettuazione."""
    if tipo == "TD18":
        return True
    if tipo == "TD19" and (paese or "").strip().upper() == "SM":
        return True
    return area(paese) == "UE"


def data_documento(paese: str, data_fattura: str, data_ricezione: str,
                   data_operazione: str | None, tipo: str = "TD17") -> dt.date:
    """Campo 2.1.1.3 <Data> (guida pag. 12, 14 e 17).

    - TD17 e TD19 da UE, TD18, TD19 da San Marino: data di ricezione della fattura;
    - TD17 e TD19 da extra-UE e Vaticano, TD17 da San Marino: data di effettuazione.
    La data della fattura originale va invece in <DatiFattureCollegate><Data>.
    """
    if usa_data_ricezione(paese, tipo):
        return parse_date(data_ricezione) or parse_date(data_fattura)
    return parse_date(data_operazione) or parse_date(data_fattura)


def scadenza_invio(d: dt.date) -> dt.date:
    """Termine di trasmissione: giorno 15 del mese successivo (art. 1 c.3-bis D.Lgs. 127/2015)."""
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return dt.date(y, m, 15)


def fine_mese(d: dt.date) -> dt.date:
    """Invio consigliato entro fine mese della <Data> per le bozze dei registri IVA (guida pag. 11)."""
    return dt.date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


# --------------------------------------------------------------------------
# Calcolo importi in EUR e riepiloghi
# --------------------------------------------------------------------------

def calcola(righe: list[dict], cambio, tipo: str = "TD17") -> dict:
    """Converte le righe in EUR e costruisce i DatiRiepilogo.

    `cambio` segue la convenzione BCE: unità di valuta estera per 1 EUR
    (importo EUR = importo in valuta / cambio). Per fatture in EUR vale 1.
    """
    cambio = D(cambio, "1")
    if cambio <= 0:
        raise ErroreTD17("Il cambio deve essere maggiore di zero.")
    out_righe, riep = [], {}
    rif = {**RIF_NORMATIVO, **RIF_NORMATIVO_TD18} if tipo == "TD18" else RIF_NORMATIVO
    for i, r in enumerate(righe, start=1):
        q = D(r.get("quantita"), "1")
        p = D(r.get("prezzo"))
        natura = (r.get("natura") or "").strip()
        aliq = Decimal("0") if natura else D(r.get("aliquota"), "22")
        prezzo_eur = (p / cambio).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        totale_eur = r2(q * p / cambio)
        out_righe.append({
            "numero": i,
            "descrizione": (r.get("descrizione") or "").strip(),
            "quantita": q,
            "prezzo_orig": p,
            "prezzo_eur": prezzo_eur,
            "totale_eur": totale_eur,
            "aliquota": aliq,
            "natura": natura,
        })
        key = (aliq, natura)
        riep[key] = riep.get(key, Decimal("0")) + totale_eur
    riepiloghi = []
    for (aliq, natura), imponibile in sorted(riep.items(), key=lambda kv: (-kv[0][0], kv[0][1])):
        imposta = r2(imponibile * aliq / 100) if not natura else Decimal("0.00")
        riepiloghi.append({
            "aliquota": aliq, "natura": natura,
            "imponibile": r2(imponibile), "imposta": imposta,
            "rif_normativo": rif.get(natura, ""),
        })
    tot_imponibile = sum((x["imponibile"] for x in riepiloghi), Decimal("0"))
    tot_imposta = sum((x["imposta"] for x in riepiloghi), Decimal("0"))
    tot_orig = sum((x["quantita"] * x["prezzo_orig"] for x in out_righe), Decimal("0"))
    return {
        "righe": out_righe,
        "riepiloghi": riepiloghi,
        "imponibile": r2(tot_imponibile),
        "imposta": r2(tot_imposta),
        "totale": r2(tot_imponibile + tot_imposta),
        "totale_valuta": r2(tot_orig),
        "cambio": cambio,
    }


# --------------------------------------------------------------------------
# Controlli formali prima della generazione
# --------------------------------------------------------------------------

def controlla(settings: dict, fornitore: dict, fattura: dict, righe: list[dict]) -> list[str]:
    err = []
    tipo = fattura.get("tipo") or "TD17"
    if tipo not in TIPI:
        return [MSG_DOGANA if tipo == DOGANA else f"Fattura: tipo di acquisto {tipo} non previsto."]
    for k, label in [("azienda_denominazione", "Denominazione azienda"),
                     ("azienda_piva", "Partita IVA azienda"),
                     ("azienda_indirizzo", "Indirizzo azienda"),
                     ("azienda_cap", "CAP azienda"),
                     ("azienda_comune", "Comune azienda")]:
        if not (settings.get(k) or "").strip():
            err.append(f"Impostazioni: manca «{label}».")
    piva = (settings.get("azienda_piva") or "").strip()
    if piva and (len(piva) != 11 or not piva.isdigit()):
        err.append("Impostazioni: la Partita IVA azienda deve avere 11 cifre.")
    cap = (settings.get("azienda_cap") or "").strip()
    if cap and (len(cap) != 5 or not cap.isdigit()):
        err.append("Impostazioni: il CAP azienda deve avere 5 cifre.")
    cd = (settings.get("codice_destinatario") or "").strip()
    if len(cd) != 7:
        err.append("Impostazioni: il Codice Destinatario deve avere 7 caratteri.")

    paese = (fornitore.get("paese") or "").strip().upper()
    if len(paese) != 2 or not paese.isalpha():
        err.append("Fornitore: codice paese non valido (2 lettere ISO).")
    if paese == "IT":
        err.append(f"Fornitore: il {tipo} riguarda prestatori esteri; per un fornitore con P.IVA "
                   "italiana da rappresentante fiscale usare l'identificativo estero (guida pag. 12, nota 4).")
    elif tipo == "TD18":
        if area(paese) != "UE" and paese != "XI":
            err.append("TD18: il fornitore deve essere di un Paese UE. Se la merce arriva da fuori UE serve la "
                       "bolletta doganale; se era già in Italia scegliere TD19.")
        if not (fornitore.get("id_codice") or "").strip():
            err.append("TD18: manca la partita IVA UE del fornitore.")
    if not (fornitore.get("denominazione") or "").strip():
        err.append("Fornitore: manca la denominazione.")
    for k, label in [("indirizzo", "indirizzo"), ("comune", "città")]:
        if not (fornitore.get(k) or "").strip():
            err.append(f"Fornitore: manca {label} della sede.")

    if not (fattura.get("numero") or "").strip():
        err.append("Fattura: manca il numero della fattura estera.")
    if not fattura.get("data"):
        err.append("Fattura: manca la data della fattura estera.")
    if usa_data_ricezione(paese, tipo) and not fattura.get("data_ricezione"):
        err.append("Fattura: manca la data di ricezione.")
    if not righe:
        err.append("Fattura: inserire almeno una riga.")
    for i, r in enumerate(righe, start=1):
        if not (r.get("descrizione") or "").strip():
            err.append(f"Riga {i}: manca la descrizione.")
        natura = (r.get("natura") or "").strip()
        if natura and natura not in NATURE:
            err.append(f"Riga {i}: codice Natura {natura} non previsto.")
        elif natura not in TIPI[tipo]["nature"]:
            err.append(f"Riga {i}: la Natura {natura} non si usa con il {tipo}.")
        if not natura:
            try:
                if D(r.get("aliquota"), "0") <= 0:
                    err.append(f"Riga {i}: aliquota a zero senza codice Natura.")
            except ErroreTD17 as e:
                err.append(f"Riga {i}: {e}")
    try:
        totale = totale_righe(righe)
    except ErroreTD17:
        return err
    if fattura.get("nota_credito") and totale >= 0:
        err.append("Nota di credito: il totale deve essere negativo.")
    elif not fattura.get("nota_credito") and totale < 0:
        err.append("Il totale è negativo: se è una nota di credito, spuntare la casella nel modulo.")
    return err


def totale_righe(righe: list[dict]) -> Decimal:
    return sum((D(r.get("quantita"), "1") * D(r.get("prezzo")) for r in righe), Decimal("0"))


# --------------------------------------------------------------------------
# XML
# --------------------------------------------------------------------------

def _sub(parent, tag, text=None):
    el = ET.SubElement(parent, tag)
    if text is not None:
        el.text = str(text)
    return el


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s[:n]


def id_trasmittente(settings: dict) -> tuple[str, str]:
    paese = (settings.get("trasmittente_paese") or "IT").strip().upper()
    codice = (settings.get("trasmittente_codice") or settings.get("azienda_piva") or "").strip()
    return paese, codice


def nome_file(settings: dict, progressivo: str) -> str:
    paese, codice = id_trasmittente(settings)
    return f"{paese}{codice}_{progressivo}.xml"


def build_xml(settings: dict, fornitore: dict, fattura: dict, righe: list[dict],
              numero: str, data_doc: dt.date, progressivo: str) -> bytes:
    tipo_doc = fattura.get("tipo") or "TD17"
    if tipo_doc not in TIPI:
        raise ErroreTD17(MSG_DOGANA if tipo_doc == DOGANA else f"Tipo documento non previsto: {tipo_doc}")
    calc = calcola(righe, fattura.get("cambio") or "1", tipo_doc)
    ET.register_namespace("p", NS)
    ET.register_namespace("ds", NS_DS)
    ET.register_namespace("xsi", NS_XSI)

    root = ET.Element(f"{{{NS}}}FatturaElettronica", {"versione": "FPR12"})

    # ---- Header -----------------------------------------------------------
    h = _sub(root, "FatturaElettronicaHeader")
    dtx = _sub(h, "DatiTrasmissione")
    idt = _sub(dtx, "IdTrasmittente")
    tp, tc = id_trasmittente(settings)
    _sub(idt, "IdPaese", tp)
    _sub(idt, "IdCodice", tc)
    _sub(dtx, "ProgressivoInvio", progressivo)
    _sub(dtx, "FormatoTrasmissione", "FPR12")
    cod_dest = (settings.get("codice_destinatario") or "0000000").strip().upper()
    _sub(dtx, "CodiceDestinatario", cod_dest)
    pec = (settings.get("pec_destinatario") or "").strip()
    if cod_dest == "0000000" and pec:
        _sub(dtx, "PECDestinatario", pec)

    # Cedente/Prestatore = fornitore estero
    cp = _sub(h, "CedentePrestatore")
    da = _sub(cp, "DatiAnagrafici")
    idf = _sub(da, "IdFiscaleIVA")
    paese = fornitore["paese"].strip().upper()
    _sub(idf, "IdPaese", paese)
    idc = (fornitore.get("id_codice") or "").strip().replace(" ", "").upper()
    if idc.startswith(paese) and len(idc) > 2:   # es. "DE123456789" -> "123456789"
        idc = idc[2:]
    _sub(idf, "IdCodice", _clip(idc or settings.get("idcodice_fallback") or "99999999999", 28))
    ana = _sub(da, "Anagrafica")
    _sub(ana, "Denominazione", _clip(fornitore["denominazione"], 80))
    _sub(da, "RegimeFiscale", settings.get("regime_fiscale_fornitore") or "RF18")
    sede = _sub(cp, "Sede")
    _sub(sede, "Indirizzo", _clip(fornitore.get("indirizzo"), 60))
    if (fornitore.get("numero_civico") or "").strip():
        _sub(sede, "NumeroCivico", _clip(fornitore["numero_civico"], 8))
    _sub(sede, "CAP", "00000")  # sede estera: CAP convenzionale
    _sub(sede, "Comune", _clip(fornitore.get("comune"), 60))
    _sub(sede, "Nazione", paese)

    # Cessionario/Committente = azienda
    cc = _sub(h, "CessionarioCommittente")
    da = _sub(cc, "DatiAnagrafici")
    idf = _sub(da, "IdFiscaleIVA")
    _sub(idf, "IdPaese", "IT")
    _sub(idf, "IdCodice", settings["azienda_piva"].strip())
    if (settings.get("azienda_cf") or "").strip():
        _sub(da, "CodiceFiscale", settings["azienda_cf"].strip().upper())
    ana = _sub(da, "Anagrafica")
    _sub(ana, "Denominazione", _clip(settings["azienda_denominazione"], 80))
    sede = _sub(cc, "Sede")
    _sub(sede, "Indirizzo", _clip(settings["azienda_indirizzo"], 60))
    if (settings.get("azienda_numero_civico") or "").strip():
        _sub(sede, "NumeroCivico", _clip(settings["azienda_numero_civico"], 8))
    _sub(sede, "CAP", settings["azienda_cap"].strip())
    _sub(sede, "Comune", _clip(settings["azienda_comune"], 60))
    if (settings.get("azienda_provincia") or "").strip():
        _sub(sede, "Provincia", settings["azienda_provincia"].strip().upper()[:2])
    _sub(sede, "Nazione", "IT")

    # Campo 1.6: documento emesso dal cessionario/committente (integrazione/autofattura).
    # Senza, i software e la procedura web AdE trattano l'utente come cedente ("I miei dati").
    _sub(h, "SoggettoEmittente", "CC")

    # ---- Body -------------------------------------------------------------
    b = _sub(root, "FatturaElettronicaBody")
    dg = _sub(b, "DatiGenerali")
    dgd = _sub(dg, "DatiGeneraliDocumento")
    _sub(dgd, "TipoDocumento", tipo_doc)
    _sub(dgd, "Divisa", "EUR")
    _sub(dgd, "Data", data_doc.isoformat())
    _sub(dgd, "Numero", _clip(numero, 20))
    _sub(dgd, "ImportoTotaleDocumento", fmt_dec(calc["totale"], 2, 2))
    natura_doc = "Integrazione" if usa_data_ricezione(paese, tipo_doc) else "Autofattura"
    norma = "art. 46 DL 331/93" if tipo_doc == "TD18" else "art. 17 c.2 DPR 633/72"
    originale = "nota di credito" if fattura.get("nota_credito") else "fattura"
    causale = f"{natura_doc} {norma} - {originale} n. {fattura['numero']} del {fattura['data']}"
    valuta = (fattura.get("valuta") or "EUR").upper()
    if valuta != "EUR":
        causale += (f" - importo {valuta} {fmt_dec(calc['totale_valuta'], 2, 2)}"
                    f" cambio {fmt_dec(calc['cambio'], 2, 6)}"
                    + (f" del {fattura['cambio_data']}" if fattura.get("cambio_data") else ""))
    _sub(dgd, "Causale", _clip(causale, 200))

    # Riferimento alla fattura originale (guida pag. 13)
    dfc = _sub(dg, "DatiFattureCollegate")
    _sub(dfc, "IdDocumento", _clip(fattura["numero"], 20))
    _sub(dfc, "Data", fattura["data"])

    dbs = _sub(b, "DatiBeniServizi")
    for r in calc["righe"]:
        dl = _sub(dbs, "DettaglioLinee")
        _sub(dl, "NumeroLinea", r["numero"])
        _sub(dl, "Descrizione", _clip(r["descrizione"], 1000))
        _sub(dl, "Quantita", fmt_dec(r["quantita"], 2, 8))
        _sub(dl, "PrezzoUnitario", fmt_dec(r["prezzo_eur"], 2, 8))
        _sub(dl, "PrezzoTotale", fmt_dec(r["totale_eur"], 2, 2))
        _sub(dl, "AliquotaIVA", fmt_dec(r["aliquota"], 2, 2))
        if r["natura"]:
            _sub(dl, "Natura", r["natura"])
    for rp in calc["riepiloghi"]:
        dr = _sub(dbs, "DatiRiepilogo")
        _sub(dr, "AliquotaIVA", fmt_dec(rp["aliquota"], 2, 2))
        if rp["natura"]:
            _sub(dr, "Natura", rp["natura"])
        _sub(dr, "ImponibileImporto", fmt_dec(rp["imponibile"], 2, 2))
        _sub(dr, "Imposta", fmt_dec(rp["imposta"], 2, 2))
        if not rp["natura"]:
            _sub(dr, "EsigibilitaIVA", "I")
        if rp["rif_normativo"]:
            _sub(dr, "RiferimentoNormativo", _clip(rp["rif_normativo"], 100))

    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def valida_xsd(xml: bytes) -> list[str] | None:
    """Valida con lo schema ufficiale se presente in schemas/ e se lxml è installato.

    Ritorna None se la validazione non è disponibile, [] se valido, lista errori altrimenti.
    """
    xsd = SCHEMA_DIR / "Schema_VFPR12.xsd"
    if not xsd.exists():
        return None
    try:
        from lxml import etree
    except ImportError:
        return None
    parser = etree.XMLParser(no_network=True, resolve_entities=False)
    schema = etree.XMLSchema(etree.parse(str(xsd), parser))
    doc = etree.fromstring(xml, parser)
    if schema.validate(doc):
        return []
    return [f"riga {e.line}: {e.message}" for e in schema.error_log]
