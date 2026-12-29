"""Regole, importi e XML FatturaPA (FPR12) delle fatture emesse a clienti italiani. Nessun accesso a rete o database."""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
import xml.etree.ElementTree as ET
from decimal import Decimal

from tiktok_shopify_reconcile.td17.documento import (
    NS, NS_DS, NS_XSI, D, ErroreTD17, _sub, fmt_dec, id_trasmittente, nome_file, r2, valida_xsd)

__all__ = ["D", "ErroreTD17", "nome_file", "valida_xsd"]

TIPI = {"TD01": "Fattura", "TD04": "Nota di credito"}
ALIQUOTE = ("22", "10", "5", "4")
PAGAMENTI = {"": "Non indicato", "MP05": "Bonifico", "MP08": "Carta di pagamento", "MP01": "Contanti"}
GIORNI_INVIO = 12  # fattura immediata: trasmissione entro 12 giorni dall'operazione (art. 21 c.4 DPR 633/72)

_SIMBOLI = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...", "€": "EUR",
                          "™": "(TM)", "•": "-", "Ł": "L", "ł": "l", "Đ": "D", "đ": "d", "\u00a0": " "})


def latino(s, n: int = 1000) -> str:
    """Solo i caratteri ammessi dallo schema (Latin-1): emoji e simboli farebbero scartare la fattura."""
    s = str(s or "").translate(_SIMBOLI)
    s = "".join(c if ord(c) < 256 else unicodedata.normalize("NFKD", c).encode("ascii", "ignore").decode() for c in s)
    return " ".join("".join(c for c in s if c.isprintable() or c.isspace()).split())[:n]


def piva_valida(s: str) -> bool:
    if not re.fullmatch(r"[0-9]{11}", s or "") or s == "0" * 11:
        return False
    tot = 0
    for i, c in enumerate(s):
        n = int(c) * (1 + i % 2)
        tot += n - 9 if n > 9 else n
    return tot % 10 == 0


_DISPARI = dict(zip("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                    [1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 2, 4, 18, 20, 11, 3, 6, 8,
                     12, 14, 16, 10, 22, 25, 24, 23]))


def cf_valido(s: str) -> bool:
    if not re.fullmatch(r"[A-Z]{6}[0-9LMNPQRSTUV]{2}[A-Z][0-9LMNPQRSTUV]{2}[A-Z][0-9LMNPQRSTUV]{3}[A-Z]", s or ""):
        return False
    tot = sum(_DISPARI[c] if i % 2 == 0 else (int(c) if c.isdigit() else ord(c) - 65) for i, c in enumerate(s[:15]))
    return chr(65 + tot % 26) == s[15]


def calcola(righe: list[dict], ivati: bool) -> dict:
    """Importi per riga e per aliquota.

    Con prezzi IVA inclusa il totale resta quello pagato dal cliente: l'imposta è la differenza, che può
    scostarsi di un centesimo dal calcolo diretto (tolleranza ammessa dallo SDI).
    """
    out, gruppi = [], {}
    for i, r in enumerate(righe, 1):
        q, p, a = D(r.get("quantita"), "1"), D(r.get("prezzo")), D(r.get("aliquota"), "22")
        unit = (p / (1 + a / 100) if ivati else p).quantize(Decimal("0.00000001"))
        out.append({"numero": i, "descrizione": latino(r.get("descrizione")), "quantita": q, "prezzo": p, "aliquota": a,
                    "unitario": unit, "totale": (unit * q).quantize(Decimal("0.00000001"))})
        gruppi[a] = gruppi.get(a, Decimal(0)) + q * p
    riep = []
    for a, somma in sorted(gruppi.items(), reverse=True):
        if ivati:
            lordo = r2(somma)
            imponibile = r2(lordo / (1 + a / 100))
            imposta = lordo - imponibile
        else:
            imponibile = r2(somma)
            imposta = r2(imponibile * a / 100)
        riep.append({"aliquota": a, "imponibile": imponibile, "imposta": imposta})
    imp = sum((x["imponibile"] for x in riep), Decimal(0))
    iva = sum((x["imposta"] for x in riep), Decimal(0))
    return {"righe": out, "riepiloghi": riep, "imponibile": imp, "imposta": iva, "totale": imp + iva}


def controlla(s: dict, f: dict, righe: list[dict], oggi: dt.date | None = None) -> list[str]:
    """Errori che impediscono l'emissione."""
    oggi = oggi or dt.date.today()
    e = []
    for k, nome in (("azienda_denominazione", "denominazione"), ("azienda_indirizzo", "indirizzo"),
                    ("azienda_comune", "comune")):
        if not (s.get(k) or "").strip():
            e.append(f"Impostazioni azienda: manca {nome}.")
    if not piva_valida((s.get("azienda_piva") or "").strip()):
        e.append("Impostazioni azienda: P.IVA non valida.")
    if not re.fullmatch(r"[0-9]{5}", (s.get("azienda_cap") or "").strip()):
        e.append("Impostazioni azienda: CAP non valido.")
    if bool((s.get("fc_rea_ufficio") or "").strip()) != bool((s.get("fc_rea_numero") or "").strip()):
        e.append("Impostazioni: indicare sia provincia sia numero REA, oppure nessuno dei due.")

    piva, cf = f.get("piva") or "", f.get("cf") or ""
    if f.get("privato"):
        if not latino(f.get("nome")) or not latino(f.get("cognome")):
            e.append("Cliente: servono nome e cognome.")
        if not cf_valido(cf):
            e.append("Cliente: codice fiscale non valido.")
    else:
        if not latino(f.get("denominazione")):
            e.append("Cliente: manca la ragione sociale.")
        if not piva_valida(piva):
            e.append("Cliente: P.IVA non valida (11 cifre, senza IT).")
        if cf and not (piva_valida(cf) or cf_valido(cf)):
            e.append("Cliente: codice fiscale non valido.")
    if piva and piva == (s.get("azienda_piva") or "").strip():
        e.append("Cliente: è la P.IVA della tua azienda.")
    if not latino(f.get("indirizzo")) or not latino(f.get("comune")):
        e.append("Cliente: servono indirizzo e comune.")
    if not re.fullmatch(r"[0-9]{5}", f.get("cap") or ""):
        e.append("Cliente: il CAP deve avere 5 cifre.")
    if f.get("provincia") and not re.fullmatch(r"[A-Z]{2}", f["provincia"]):
        e.append("Cliente: la provincia va indicata con la sigla di 2 lettere.")
    cod, pec = f.get("codice_destinatario") or "", f.get("pec") or ""
    if cod and len(cod) == 6:
        e.append("Il codice di 6 caratteri è di una Pubblica Amministrazione: queste fatture non sono ancora gestite.")
    elif cod and not re.fullmatch(r"[A-Z0-9]{7}", cod):
        e.append("Cliente: il codice destinatario deve avere 7 caratteri.")
    if pec and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", pec):
        e.append("Cliente: indirizzo PEC non valido.")

    try:
        d = dt.date.fromisoformat(f.get("data") or "")
        if d > oggi:
            e.append("La data della fattura è nel futuro.")
        if f["tipo"] == "TD04" and f.get("collegata_data") and d.isoformat() < f["collegata_data"]:
            e.append("La nota di credito non può precedere la fattura.")
    except ValueError:
        e.append("Data della fattura non valida.")
    if f["tipo"] == "TD04" and not (f.get("collegata_numero") and f.get("collegata_data")):
        e.append("Nota di credito: manca la fattura a cui si riferisce.")
    if not righe:
        e.append("Inserire almeno una riga.")
    try:
        for i, r in enumerate(righe, 1):
            if not latino(r.get("descrizione")):
                e.append(f"Riga {i}: manca la descrizione.")
            if D(r.get("quantita"), "1") <= 0:
                e.append(f"Riga {i}: la quantità deve essere maggiore di zero (per uno sconto usare il prezzo negativo).")
            if D(r.get("aliquota"), "22") not in map(Decimal, ALIQUOTE):
                e.append(f"Riga {i}: aliquota non gestita.")
        if righe:
            c = calcola(righe, bool(f.get("ivati")))
            if c["totale"] <= 0 or any(x["imponibile"] < 0 for x in c["riepiloghi"]):
                e.append("Il totale deve essere maggiore di zero, anche per ogni aliquota.")
    except ErroreTD17 as x:
        e.append(str(x))
    return e


def avvisi(f: dict, oggi: dt.date | None = None) -> list[str]:
    """Situazioni ammesse ma da guardare prima di inviare."""
    oggi = oggi or dt.date.today()
    a = []
    try:
        giorni = (oggi - dt.date.fromisoformat(f.get("data_operazione") or f["data"])).days
    except (ValueError, TypeError, KeyError):
        giorni = 0
    if f["tipo"] == "TD01" and giorni > GIORNI_INVIO:
        a.append(f"L'operazione è di {giorni} giorni fa: il termine di {GIORNI_INVIO} giorni per l'invio è passato. "
                 "Sentire il commercialista prima di inviare.")
    if not f.get("privato") and not f.get("pec") and (f.get("codice_destinatario") or "0000000") == "0000000":
        a.append("Mancano codice destinatario e PEC: il cliente troverà la fattura solo nella sua area riservata "
                 "dell'Agenzia delle Entrate e va avvisato.")
    return a


def build_xml(s: dict, f: dict, righe: list[dict], numero: str, progressivo: str) -> bytes:
    c = calcola(righe, bool(f.get("ivati")))
    for pre, ns in (("p", NS), ("ds", NS_DS), ("xsi", NS_XSI)):
        ET.register_namespace(pre, ns)
    root = ET.Element(f"{{{NS}}}FatturaElettronica", {"versione": "FPR12"})
    h = _sub(root, "FatturaElettronicaHeader")
    t = _sub(h, "DatiTrasmissione")
    paese, codice = id_trasmittente(s)
    x = _sub(t, "IdTrasmittente")
    _sub(x, "IdPaese", paese)
    _sub(x, "IdCodice", codice)
    _sub(t, "ProgressivoInvio", progressivo)
    _sub(t, "FormatoTrasmissione", "FPR12")
    cod = f.get("codice_destinatario") or "0000000"
    _sub(t, "CodiceDestinatario", cod)
    if cod == "0000000" and f.get("pec"):
        _sub(t, "PECDestinatario", f["pec"])

    def sede(padre, indirizzo, civico, cap, comune, provincia):
        x = _sub(padre, "Sede")
        _sub(x, "Indirizzo", latino(indirizzo, 60))
        if latino(civico):
            _sub(x, "NumeroCivico", latino(civico, 8))
        _sub(x, "CAP", cap)
        _sub(x, "Comune", latino(comune, 60))
        if provincia:
            _sub(x, "Provincia", provincia)
        _sub(x, "Nazione", "IT")

    g = {k: (v or "").strip() if isinstance(v, str) else v for k, v in s.items()}
    noi = _sub(h, "CedentePrestatore")
    da = _sub(noi, "DatiAnagrafici")
    x = _sub(da, "IdFiscaleIVA")
    _sub(x, "IdPaese", "IT")
    _sub(x, "IdCodice", g["azienda_piva"])
    if g.get("azienda_cf"):
        _sub(da, "CodiceFiscale", g["azienda_cf"].upper())
    _sub(_sub(da, "Anagrafica"), "Denominazione", latino(g["azienda_denominazione"], 80))
    _sub(da, "RegimeFiscale", g.get("fc_regime") or "RF01")
    sede(noi, g["azienda_indirizzo"], g.get("azienda_numero_civico"), g["azienda_cap"], g["azienda_comune"],
         (g.get("azienda_provincia") or "").upper()[:2])
    if g.get("fc_rea_ufficio") and g.get("fc_rea_numero"):
        x = _sub(noi, "IscrizioneREA")
        _sub(x, "Ufficio", g["fc_rea_ufficio"].upper()[:2])
        _sub(x, "NumeroREA", latino(g["fc_rea_numero"], 20))
        if g.get("fc_capitale"):
            _sub(x, "CapitaleSociale", fmt_dec(D(g["fc_capitale"]), 2, 2))
        if g.get("fc_socio_unico") in ("SU", "SM"):
            _sub(x, "SocioUnico", g["fc_socio_unico"])
        _sub(x, "StatoLiquidazione", "LS" if g.get("fc_liquidazione") == "LS" else "LN")

    cli = _sub(h, "CessionarioCommittente")
    da = _sub(cli, "DatiAnagrafici")
    if not f.get("privato"):
        x = _sub(da, "IdFiscaleIVA")
        _sub(x, "IdPaese", "IT")
        _sub(x, "IdCodice", f["piva"])
    if f.get("cf"):
        _sub(da, "CodiceFiscale", f["cf"])
    x = _sub(da, "Anagrafica")
    if f.get("privato"):
        _sub(x, "Nome", latino(f["nome"], 60))
        _sub(x, "Cognome", latino(f["cognome"], 60))
    else:
        _sub(x, "Denominazione", latino(f["denominazione"], 80))
    sede(cli, f["indirizzo"], "", f["cap"], f["comune"], f.get("provincia"))

    b = _sub(root, "FatturaElettronicaBody")
    dg = _sub(b, "DatiGenerali")
    x = _sub(dg, "DatiGeneraliDocumento")
    _sub(x, "TipoDocumento", f["tipo"])
    _sub(x, "Divisa", "EUR")
    _sub(x, "Data", f["data"])
    _sub(x, "Numero", numero)
    _sub(x, "ImportoTotaleDocumento", fmt_dec(c["totale"], 2, 2))
    if latino(f.get("causale")):
        _sub(x, "Causale", latino(f["causale"], 200))
    if f["tipo"] == "TD04":
        x = _sub(dg, "DatiFattureCollegate")
        _sub(x, "IdDocumento", f["collegata_numero"])
        _sub(x, "Data", f["collegata_data"])
    beni = _sub(b, "DatiBeniServizi")
    for r in c["righe"]:
        x = _sub(beni, "DettaglioLinee")
        _sub(x, "NumeroLinea", r["numero"])
        _sub(x, "Descrizione", r["descrizione"])
        _sub(x, "Quantita", fmt_dec(r["quantita"]))
        _sub(x, "PrezzoUnitario", fmt_dec(r["unitario"]))
        _sub(x, "PrezzoTotale", fmt_dec(r["totale"]))
        _sub(x, "AliquotaIVA", fmt_dec(r["aliquota"], 2, 2))
    for r in c["riepiloghi"]:
        x = _sub(beni, "DatiRiepilogo")
        _sub(x, "AliquotaIVA", fmt_dec(r["aliquota"], 2, 2))
        _sub(x, "ImponibileImporto", fmt_dec(r["imponibile"], 2, 2))
        _sub(x, "Imposta", fmt_dec(r["imposta"], 2, 2))
        _sub(x, "EsigibilitaIVA", "I")
    if f.get("pagamento") in PAGAMENTI and f.get("pagamento") and f["tipo"] == "TD01":
        p = _sub(b, "DatiPagamento")
        _sub(p, "CondizioniPagamento", "TP02")
        x = _sub(p, "DettaglioPagamento")
        _sub(x, "ModalitaPagamento", f["pagamento"])
        _sub(x, "ImportoPagamento", fmt_dec(c["totale"], 2, 2))
        iban = re.sub(r"\s", "", g.get("fc_iban") or "").upper()
        if f["pagamento"] == "MP05" and iban:
            _sub(x, "IBAN", iban)
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)
