"""Lettura dei file SDI: fatture (anche firmate .p7m), metadati e notifiche. Nessun accesso a rete o database."""
from __future__ import annotations

import base64
import binascii
import re
from decimal import Decimal, InvalidOperation

# Documenti che l'azienda emette verso sé stessa e che lo SDI le riconsegna.
TIPI_PROPRI = {"TD16", "TD17", "TD18", "TD19", "TD20", "TD21", "TD22", "TD23", "TD27", "TD28", "TD29"}
NOTE_CREDITO = {"TD04", "TD08"}  # importi positivi nel file, da sottrarre
TIPI_DOC = {
    "TD01": "Fattura", "TD02": "Acconto su fattura", "TD03": "Acconto su parcella", "TD04": "Nota di credito",
    "TD05": "Nota di debito", "TD06": "Parcella", "TD07": "Fattura semplificata",
    "TD08": "Nota di credito semplificata", "TD09": "Nota di debito semplificata",
    "TD16": "Reverse charge interno", "TD17": "Servizi dall'estero", "TD18": "Beni da UE",
    "TD19": "Beni art. 17 c.2", "TD20": "Autofattura per regolarizzazione", "TD21": "Splafonamento",
    "TD22": "Estrazione da deposito IVA", "TD23": "Estrazione da deposito IVA con versamento",
    "TD24": "Fattura differita", "TD25": "Fattura differita (terzo periodo)", "TD26": "Cessione beni ammortizzabili",
    "TD27": "Autoconsumo", "TD28": "Acquisti da San Marino (cartacea)", "TD29": "Omessa o irregolare fatturazione",
}
PAGAMENTI = {"MP01": "contanti", "MP02": "assegno", "MP05": "bonifico", "MP08": "carta di pagamento",
             "MP12": "RIBA", "MP19": "SEPA", "MP20": "SEPA CORE", "MP21": "SEPA B2B", "MP23": "PagoPA"}
NOTIFICHE = {"RC": "Ricevuta di consegna", "MC": "Mancata consegna", "NS": "Scarto",
             "AT": "Impossibilità di recapito", "NE": "Esito committente", "DT": "Decorrenza termini"}


class FileNonLeggibile(ValueError):
    pass


def estrai_xml(dati: bytes) -> bytes:
    """Contenuto XML di un file SDI; toglie la busta di firma CAdES (.p7m, anche in base64).

    La firma non viene verificata qui: lo fa lo SDI prima di consegnare la fattura.
    """
    d = dati.removeprefix(b"\xef\xbb\xbf").lstrip()
    if d[:1] == b"<":
        return d
    if dati[:1] != b"\x30":
        testo = re.sub(rb"-----[^-]+-----|\s+", b"", dati)
        try:
            dati = base64.b64decode(testo, validate=True)
        except (binascii.Error, ValueError):
            raise FileNonLeggibile("formato non riconosciuto") from None
    from asn1crypto import cms
    try:
        contenuto = cms.ContentInfo.load(dati)["content"]["encap_content_info"]["content"].native
    except Exception:
        raise FileNonLeggibile("busta di firma non leggibile") from None
    if not isinstance(contenuto, bytes):
        raise FileNonLeggibile("busta di firma senza contenuto")
    contenuto = contenuto.removeprefix(b"\xef\xbb\xbf").lstrip()
    if contenuto[:1] == b"\x30":  # firmata due volte
        return estrai_xml(contenuto)
    return contenuto


def _radice(xml: bytes):
    from lxml import etree
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True)
    try:
        r = etree.fromstring(xml, parser)
    except etree.XMLSyntaxError:
        raise FileNonLeggibile("XML non valido") from None
    for el in r.iter():  # i nomi dei campi sono unici: gli spazi dei nomi variano da emittente a emittente
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return r


def _t(el, percorso: str) -> str:
    return (el.findtext(percorso) or "").strip() if el is not None else ""


def _dec(s: str) -> Decimal:
    try:
        v = Decimal(s or "0")
    except InvalidOperation:
        raise FileNonLeggibile(f"importo non valido: {s[:20]}") from None
    if not v.is_finite():
        raise FileNonLeggibile("importo non valido")
    return v


def _data(s: str) -> str:
    """'2026-01-31', anche con fuso o orario, -> '2026-01-31'."""
    m = re.match(r"\d{4}-\d{2}-\d{2}", s)
    return m.group(0) if m else ""


def _soggetto(el) -> dict:
    if el is None:
        return {"paese": "", "piva": "", "cf": "", "nome": "", "indirizzo": ""}
    # fattura ordinaria: DatiAnagrafici/...; semplificata: campi diretti o IdentificativiFiscali
    nome = (_t(el, ".//Denominazione") or f"{_t(el, './/Nome')} {_t(el, './/Cognome')}".strip())
    sede = el.find("Sede") if el.find("Sede") is not None else el.find(".//Sede")
    via = " ".join(x for x in (_t(sede, "Indirizzo"), _t(sede, "NumeroCivico")) if x)
    citta = " ".join(x for x in (_t(sede, "CAP"), _t(sede, "Comune"), _t(sede, "Provincia"), _t(sede, "Nazione")) if x)
    return {"paese": _t(el, ".//IdFiscaleIVA/IdPaese").upper(), "piva": _t(el, ".//IdFiscaleIVA/IdCodice").upper(),
            "cf": _t(el, ".//CodiceFiscale").upper(), "nome": nome,
            "indirizzo": ", ".join(x for x in (via, citta) if x)}


def _corpo(b, semplificata: bool) -> dict:
    g = b.find("DatiGenerali/DatiGeneraliDocumento")
    righe, riepiloghi = [], []
    if semplificata:
        for r in b.findall("DatiBeniServizi"):
            lordo, aliq, imposta = _dec(_t(r, "Importo")), _dec(_t(r, "DatiIVA/Aliquota")), _t(r, "DatiIVA/Imposta")
            iva = _dec(imposta) if imposta else (lordo * aliq / (100 + aliq)).quantize(Decimal("0.01"))
            righe.append({"descrizione": _t(r, "Descrizione"), "quantita": "", "prezzo": "", "totale": lordo,
                          "iva": _t(r, "Natura") or _t(r, "DatiIVA/Aliquota")})
            riepiloghi.append({"aliquota": aliq, "natura": _t(r, "Natura"), "imponibile": lordo - iva, "imposta": iva,
                               "rif": _t(r, "RiferimentoNormativo")})
    else:
        for r in b.findall("DatiBeniServizi/DettaglioLinee"):
            righe.append({"descrizione": _t(r, "Descrizione"), "quantita": _t(r, "Quantita"),
                          "prezzo": _t(r, "PrezzoUnitario"), "totale": _dec(_t(r, "PrezzoTotale")),
                          "iva": _t(r, "Natura") or _t(r, "AliquotaIVA")})
        for r in b.findall("DatiBeniServizi/DatiRiepilogo"):
            riepiloghi.append({"aliquota": _dec(_t(r, "AliquotaIVA")), "natura": _t(r, "Natura"),
                               "imponibile": _dec(_t(r, "ImponibileImporto")), "imposta": _dec(_t(r, "Imposta")),
                               "rif": _t(r, "RiferimentoNormativo")})
    imponibile = sum((r["imponibile"] for r in riepiloghi), Decimal("0"))
    imposta = sum((r["imposta"] for r in riepiloghi), Decimal("0"))
    totale = _t(g, "ImportoTotaleDocumento")
    allegati = []
    for a in b.findall("Allegati"):
        allegati.append({"nome": _t(a, "NomeAttachment"), "formato": _t(a, "FormatoAttachment"),
                         "dati": _t(a, "Attachment")})
    return {
        "tipo": _t(g, "TipoDocumento").upper(), "numero": _t(g, "Numero"), "data": _data(_t(g, "Data")),
        "divisa": _t(g, "Divisa") or "EUR", "causale": " ".join((c.text or "").strip() for c in g.findall("Causale"))
        if g is not None else "",
        "imponibile": imponibile, "imposta": imposta,
        "totale": _dec(totale) if totale else imponibile + imposta,
        "righe": righe, "riepiloghi": riepiloghi, "allegati": allegati,
        "collegate": [{"numero": _t(c, "IdDocumento"), "data": _data(_t(c, "Data"))}
                      for c in b.findall("DatiGenerali/DatiFattureCollegate")],
        "pagamenti": [{"modo": PAGAMENTI.get(_t(p, "ModalitaPagamento"), _t(p, "ModalitaPagamento")),
                       "scadenza": _data(_t(p, "DataScadenzaPagamento")), "importo": _t(p, "ImportoPagamento"),
                       "iban": _t(p, "IBAN")} for p in b.findall("DatiPagamento/DettaglioPagamento")],
    }


def leggi(dati: bytes) -> dict:
    """Riconosce un file SDI. 'genere': fattura | metadati | notifica | altro."""
    r = _radice(estrai_xml(dati))
    nome = r.tag if isinstance(r.tag, str) else ""
    if nome.startswith("FatturaElettronica"):
        semplificata = nome.endswith("Semplificata")
        h = r.find("FatturaElettronicaHeader")
        corpi = [_corpo(b, semplificata) for b in r.findall("FatturaElettronicaBody")]
        if h is None or not corpi:
            raise FileNonLeggibile("fattura incompleta")
        return {"genere": "fattura", "cedente": _soggetto(h.find("CedentePrestatore")),
                "cliente": _soggetto(h.find("CessionarioCommittente")), "corpi": corpi}
    comune = {"id_sdi": _t(r, "IdentificativoSdI"), "nome_file": _t(r, "NomeFile")}
    if "Metadati" in nome:
        return {"genere": "metadati", **comune}
    for sigla, chiavi in (("NS", ("Scarto",)), ("RC", ("RicevutaConsegna",)),
                          ("MC", ("MancataConsegna", "ImpossibilitaRecapito")), ("AT", ("AttestazioneTrasmissione",)),
                          ("NE", ("NotificaEsito",)), ("DT", ("DecorrenzaTermini",))):
        if comune["id_sdi"] and any(k in nome for k in chiavi):
            errori = [f"{_t(e, 'Codice')} {_t(e, 'Descrizione')}".strip() for e in r.findall(".//ListaErrori/Errore")]
            return {"genere": "notifica", "sigla": sigla, "errori": "; ".join(errori), **comune}
    return {"genere": "altro", "radice": nome}
