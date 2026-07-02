"""Client GLS Italia MU162 — Label Service (SOAP).

Web service: ``https://labelservice.gls-italy.com/ilswebservice.asmx``
WSDL: stesso URL con ``?WSDL``

Flusso tipico:
1. ``AddParcel`` — registra spedizione (stato Aperto / In attesa di chiusura)
2. ``GetPdfBySped`` o PDF in risposta se ``GeneraPdf`` valorizzato
3. ``CloseWorkDay`` — convalida e trasmette a GLS (da eseguire a fine giornata)
"""

from __future__ import annotations

import base64
import logging
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

_log = logging.getLogger(__name__)

NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
NS_LS = "https://labelservice.gls-italy.com/"

DEFAULT_SERVICE_URL = "https://labelservice.gls-italy.com/ilswebservice.asmx"
DEFAULT_GENERA_PDF = "3"

# Default spedizioni Parcel internazionali (CEE/extra-CEE); sovrascrivibili via .env.
DEFAULT_GLS_PERSONA_RIFERIMENTO = "Enrico Bianchi"
DEFAULT_GLS_CONTENUTO = "cosmetici e gioielli"


@dataclass(frozen=True)
class GlsLabelServiceConfig:
    """Credenziali MU162 (stessa famiglia del portale Web Labeling)."""

    service_url: str
    sede: str
    codice_cliente: str
    password: str
    codice_contratto: str
    tipo_porto: str = "F"
    genera_pdf: str = DEFAULT_GENERA_PDF

    @property
    def is_ready(self) -> bool:
        return bool(
            self.sede
            and self.codice_cliente
            and self.password
            and self.codice_contratto
        )


def gls_labelservice_config_from_env() -> GlsLabelServiceConfig:
    sede = (os.environ.get("GLS_SEDE") or "FS").strip() or "FS"
    codice = (os.environ.get("GLS_CODICE_CLIENTE") or os.environ.get("GLS_USER") or "").strip()
    password = (os.environ.get("GLS_PASSWORD") or "").strip()
    contratto = (os.environ.get("GLS_CODICE_CONTRATTO") or "").strip()
    url = (os.environ.get("GLS_LABELSERVICE_URL") or DEFAULT_SERVICE_URL).strip()
    return GlsLabelServiceConfig(
        service_url=url.rstrip("/"),
        sede=sede[:2].upper(),
        codice_cliente=codice,
        password=password,
        codice_contratto=contratto,
        tipo_porto=(os.environ.get("GLS_TIPO_PORTO") or "F").strip() or "F",
        genera_pdf=(os.environ.get("GLS_GENERA_PDF") or DEFAULT_GENERA_PDF).strip(),
    )


@dataclass
class LabelServiceResult:
    success: bool
    numero_spedizione: str | None = None
    contatore_progressivo: str | None = None
    label_pdf: bytes | None = None
    infolabel_xml: str | None = None
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _format_weight_kg(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _normalize_bda(ref: str | None) -> str:
    s = re.sub(r"[^0-9A-Za-z]", "", (ref or "").strip())
    if not s:
        return "0" * 11
    return s[:11].ljust(11, "0")[:11]


def _normalize_province(province: str | None, *, international: bool) -> str:
    p = (province or "").strip()
    if not p:
        return ""
    if international:
        return p[:3].upper()
    return p[:2].upper()


# Web Labeling «ICT» ↔ MU162 ``<Incoterm>`` + etichetta ``<NoteIncoterm>`` suggerita.
GLS_INCOTERM_ICT: dict[str, tuple[str, str]] = {
    "10": ("DDP", "Mittente: dogana, IVA e dazi"),
    "20": ("DAP", "Destinatario: dogana, IVA e dazi"),
    "30": ("DAP/DDP", "Mittente: dogana e dazi; destinatario: IVA (no GB)"),
    "40": ("DAP/DDP", "Mittente: dogana; destinatario: dazi e IVA"),
}

# ISO 3166-1 numerico (tag ``<NazioneOrigine>`` MU162).
_ISO_NUMERIC: dict[str, str] = {
    "IT": "380",
    "CH": "756",
    "GB": "826",
    "US": "840",
    "DE": "276",
    "FR": "250",
    "AT": "040",
    "ES": "724",
    "NL": "528",
    "BE": "056",
    "PL": "616",
    "RO": "642",
    "HR": "191",
    "SI": "705",
}


def _shipping_zone(row: dict[str, object]) -> str:
    from tiktok_shopify_reconcile.shipping import (
        GLS_ZONE_NATIONAL,
        gls_shipping_zone,
    )

    country = row.get("country")
    if country:
        return gls_shipping_zone(str(country))
    if row.get("is_international"):
        return "cee"
    return GLS_ZONE_NATIONAL


def _format_euro(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def _format_date_aammgg(value: object) -> str:
    """Data ``AAMMGG`` (YYMMDD) per MU162."""
    s = str(value or "").strip()
    if not s:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).strftime("%y%m%d")
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 8:
        return digits[2:8]
    if len(digits) == 6:
        return digits
    return digits[:6]


def _normalize_phone(phone: str | None) -> str:
    return re.sub(r"\D", "", (phone or "").strip())[:16]


def enrich_row_for_gls(row: dict[str, object]) -> dict[str, object]:
    """Completa campi Parcel (telefono, CEE/extra-CEE) da env e dati ordine."""
    out = dict(row)
    zone = _shipping_zone(out)

    def _env(key: str, default: str = "") -> str:
        return (os.environ.get(key) or default).strip()

    if not out.get("recipient_phone"):
        from tiktok_shopify_reconcile.shipping import recipient_phone_from_order_fields

        phone = recipient_phone_from_order_fields(out)
        if phone:
            out["recipient_phone"] = phone
    if not out.get("recipient_phone"):
        out["recipient_phone"] = _env("GLS_RECIPIENT_PHONE")
    if zone == "national":
        return out
    if not out.get("persona_riferimento"):
        out["persona_riferimento"] = _env(
            "GLS_PERSONA_RIFERIMENTO", DEFAULT_GLS_PERSONA_RIFERIMENTO
        )
    if out.get("declared_value") is None and out.get("total_sales") is not None:
        try:
            out["declared_value"] = float(str(out["total_sales"]).replace(",", "."))
        except ValueError:
            pass
    if out.get("declared_value") is None and _env("GLS_VALORE_DICHIARATO"):
        try:
            out["declared_value"] = float(_env("GLS_VALORE_DICHIARATO").replace(",", "."))
        except ValueError:
            pass
    if not out.get("incoterm"):
        # MU162: 20 = destinatario paga dogana, IVA e dazi (Web Labeling: ICT 20 DAP).
        intl_default = "20" if zone in ("cee", "extra_cee") else ""
        out["incoterm"] = _env("GLS_INCOTERM", intl_default)
    if not out.get("note_incoterm") and zone in ("cee", "extra_cee"):
        code = str(out.get("incoterm") or "").strip()
        ict_label = GLS_INCOTERM_ICT.get(code, ("DAP", ""))[0]
        out["note_incoterm"] = _env("GLS_NOTE_INCOTERM", ict_label)
    if not out.get("contenuto"):
        out["contenuto"] = _env("GLS_CONTENUTO", DEFAULT_GLS_CONTENUTO)
    if not out.get("categoria_merceologica"):
        out["categoria_merceologica"] = _env("GLS_CATEGORIA_MERCEOLOGICA", "3")
    if not out.get("nazione_origine"):
        out["nazione_origine"] = _env("GLS_NAZIONE_ORIGINE", "380")
    if not out.get("customs_invoice"):
        out["customs_invoice"] = str(
            out.get("bda_ddt") or out.get("order_name") or ""
        ).strip()
    if not out.get("customs_invoice_date"):
        out["customs_invoice_date"] = _format_date_aammgg(out.get("order_date"))
    if out.get("declared_pieces") is None:
        try:
            out["declared_pieces"] = max(1, int(str(out.get("colli") or 1)))
        except ValueError:
            out["declared_pieces"] = 1
    return out


def _validate_gls_row(row: dict[str, object], zone: str) -> None:
    from tiktok_shopify_reconcile.shipping import (
        GLS_ZONE_CEE,
        GLS_ZONE_EXTRA_CEE,
        gls_country_code_for_provincia,
    )

    def _s(key: str) -> str:
        v = row.get(key)
        return "" if v is None else str(v).strip()

    if zone in (GLS_ZONE_CEE, GLS_ZONE_EXTRA_CEE):
        if not _s("zip"):
            raise ValueError("CAP obbligatorio per spedizioni internazionali GLS.")
        if not gls_country_code_for_provincia(_s("country"), _s("province")):
            raise ValueError(
                "Paese destinatario non riconosciuto (serve codice ISO2, es. CH, DE)."
            )
        if not _normalize_phone(_s("recipient_phone")):
            raise ValueError(
                "Telefono destinatario obbligatorio per Parcel GLS "
                "(campo ordine o GLS_RECIPIENT_PHONE in .env)."
            )
        if not _s("persona_riferimento"):
            raise ValueError(
                "Persona di riferimento obbligatoria (GLS_PERSONA_RIFERIMENTO)."
            )
        if row.get("declared_value") is None:
            raise ValueError(
                "Valore dichiarato obbligatorio (totale ordine o GLS_VALORE_DICHIARATO)."
            )
        if not _s("contenuto"):
            raise ValueError("Contenuto obbligatorio (GLS_CONTENUTO).")

    if zone == GLS_ZONE_EXTRA_CEE:
        missing: list[str] = []
        if not row.get("incoterm"):
            missing.append("Incoterm (GLS_INCOTERM)")
        if not _s("categoria_merceologica"):
            missing.append("Categoria merceologica (GLS_CATEGORIA_MERCEOLOGICA)")
        if not _s("customs_invoice"):
            missing.append("Fattura doganale (numero ordine/DDT)")
        if not _s("customs_invoice_date"):
            missing.append("Data fattura doganale")
        if row.get("declared_pieces") is None:
            missing.append("Pezzi dichiarati")
        if not _s("nazione_origine"):
            missing.append("Nazione origine merce (GLS_NAZIONE_ORIGINE)")
        if missing:
            raise ValueError(
                "Spedizione extra-UE: campi doganali mancanti — "
                + ", ".join(missing)
            )


def _parcel_xml_parts(
    row: dict[str, object],
    config: GlsLabelServiceConfig,
    *,
    zone: str,
    colli_one: bool = True,
    for_close: bool = False,
) -> list[str]:
    """Tag ``<Parcel>`` per AddParcel (``for_close=False``) o CloseWorkDay."""

    def _s(key: str) -> str:
        v = row.get(key)
        return "" if v is None else str(v).strip()

    from tiktok_shopify_reconcile.shipping import (
        GLS_ZONE_CEE,
        GLS_ZONE_EXTRA_CEE,
        GLS_ZONE_NATIONAL,
        gls_country_code_for_provincia,
    )

    international = zone != GLS_ZONE_NATIONAL
    try:
        peso = float(str(row.get("peso_reale_kg") or "1").replace(",", "."))
    except ValueError:
        peso = 1.0
    try:
        peso_vol = float(str(row.get("peso_volume") or peso).replace(",", "."))
    except ValueError:
        peso_vol = peso
    try:
        colli = 1 if colli_one else max(1, int(str(row.get("colli") or 1)))
    except ValueError:
        colli = 1

    bda = _normalize_bda(_s("bda_ddt") or _s("order_name"))
    ref_cliente = (_s("bda_ddt") or _s("order_name"))[:600]
    note = _s("note")[:40]
    email = _s("recipient_email")[:80]
    country_code = gls_country_code_for_provincia(_s("country"), _s("province"))

    parts = [
        "<Parcel>",
        f"<CodiceContrattoGls>{_xml_escape(config.codice_contratto)}</CodiceContrattoGls>",
        f"<RagioneSociale>{_xml_escape(_s('recipient_name'))}</RagioneSociale>",
        f"<Indirizzo>{_xml_escape(_s('address'))}</Indirizzo>",
        f"<Localita>{_xml_escape(_s('city'))}</Localita>",
        f"<Zipcode>{_xml_escape(_normalize_zip(_s('zip'), international=international))}</Zipcode>",
    ]
    if international:
        parts.append(f"<Provincia>{_xml_escape(country_code)}</Provincia>")
    else:
        parts.append(
            f"<Provincia>{_xml_escape(_normalize_province(_s('province'), international=False))}</Provincia>"
        )
    parts.extend(
        [
            f"<Bda>{_xml_escape(bda)}</Bda>",
            f"<Colli>{colli}</Colli>",
        ]
    )

    parts.append(f"<PesoReale>{_format_weight_kg(peso)}</PesoReale>")
    parts.append(f"<TipoPorto>{_xml_escape(config.tipo_porto)}</TipoPorto>")

    if for_close:
        if international:
            parts.append("<TipoSpedizione>P</TipoSpedizione>")
        else:
            parts.append("<TipoSpedizione>N</TipoSpedizione>")
        parts.append("</Parcel>")
        return parts

    incoterm = _s("incoterm") or ("0" if zone == GLS_ZONE_NATIONAL else "")
    if incoterm:
        parts.append(f"<Incoterm>{_xml_escape(incoterm)}</Incoterm>")
    elif zone == GLS_ZONE_NATIONAL:
        parts.append("<Incoterm>0</Incoterm>")
    note_incoterm = _s("note_incoterm")
    if international and note_incoterm:
        parts.append(f"<NoteIncoterm>{_xml_escape(note_incoterm[:100])}</NoteIncoterm>")

    parts.extend(
        [
            f"<NoteSpedizione>{_xml_escape(note)}</NoteSpedizione>",
            f"<PesoVolume>{_format_weight_kg(peso_vol)}</PesoVolume>",
            f"<RiferimentoCliente>{_xml_escape(ref_cliente)}</RiferimentoCliente>",
            "<TipoCollo>0</TipoCollo>",
            f"<GeneraPdf>{_xml_escape(config.genera_pdf)}</GeneraPdf>",
        ]
    )

    if international:
        parts.append("<TipoSpedizione>P</TipoSpedizione>")
        persona = _s("persona_riferimento")[:50]
        phone = _normalize_phone(_s("recipient_phone"))
        parts.append(f"<PersonaRiferimento>{_xml_escape(persona)}</PersonaRiferimento>")
        parts.append(f"<TelefonoDestinatario>{_xml_escape(phone)}</TelefonoDestinatario>")
        if row.get("declared_value") is not None:
            try:
                val = float(str(row["declared_value"]).replace(",", "."))
                parts.append(f"<ValoreDichiarato>{_format_euro(val)}</ValoreDichiarato>")
            except ValueError:
                pass
        contenuto = _s("contenuto")
        if contenuto:
            parts.append(f"<Contenuto>{_xml_escape(contenuto[:30])}</Contenuto>")
        if zone == GLS_ZONE_EXTRA_CEE:
            parts.append(
                f"<CategoriaMerceologica>{_xml_escape(_s('categoria_merceologica'))}</CategoriaMerceologica>"
            )
            parts.append(
                f"<FatturaDoganale>{_xml_escape(_s('customs_invoice')[:20])}</FatturaDoganale>"
            )
            parts.append(
                f"<DataFatturaDoganale>{_xml_escape(_format_date_aammgg(row.get('customs_invoice_date')))}</DataFatturaDoganale>"
            )
            parts.append(
                f"<PezziDichiarati>{_xml_escape(str(row.get('declared_pieces') or colli))}</PezziDichiarati>"
            )
            nazione = _s("nazione_origine")
            if not nazione and country_code:
                nazione = _ISO_NUMERIC.get(country_code, "")
            parts.append(f"<NazioneOrigine>{_xml_escape(nazione)}</NazioneOrigine>")
    else:
        parts.append("<TipoSpedizione>N</TipoSpedizione>")

    if email:
        parts.append(f"<Email>{_xml_escape(email)}</Email>")
    phone = _normalize_phone(_s("recipient_phone"))
    if phone:
        if international:
            pass  # già inviato come TelefonoDestinatario
        else:
            parts.append(f"<Cellulare1>{_xml_escape(phone)}</Cellulare1>")
    parts.append("</Parcel>")
    return parts


def _normalize_zip(zip_code: str | None, *, international: bool) -> str:
    z = re.sub(r"\s+", "", (zip_code or "").strip())
    if international:
        return z[:7]
    digits = re.sub(r"\D", "", z)
    return digits[:5]


def _local_tag(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


def _find_text(root: ET.Element, name: str) -> str | None:
    for el in root.iter():
        if _local_tag(el.tag) == name and el.text and el.text.strip():
            return el.text.strip()
    return None


def _find_all_text(root: ET.Element, name: str) -> list[str]:
    out: list[str] = []
    for el in root.iter():
        if _local_tag(el.tag) == name and el.text and el.text.strip():
            out.append(el.text.strip())
    return out


def build_add_parcel_xml(
    row: dict[str, object],
    config: GlsLabelServiceConfig,
    *,
    detailed_result: bool = True,
) -> str:
    """Costruisce l'XML ``<Info>`` per ``AddParcel`` (nazionale, CEE o extra-CEE)."""

    enriched = enrich_row_for_gls(row)
    zone = _shipping_zone(enriched)
    _validate_gls_row(enriched, zone)

    try:
        colli = max(1, int(str(enriched.get("colli") or 1)))
    except ValueError:
        colli = 1

    header = [
        f"<SedeGls>{_xml_escape(config.sede)}</SedeGls>",
        f"<CodiceClienteGls>{_xml_escape(config.codice_cliente)}</CodiceClienteGls>",
        f"<PasswordClienteGls>{_xml_escape(config.password)}</PasswordClienteGls>",
    ]
    if detailed_result:
        header.append("<AddParcelResult>S</AddParcelResult>")

    parcels = [
        "".join(_parcel_xml_parts(enriched, config, zone=zone, colli_one=True))
        for _ in range(colli)
    ]

    body = "".join(header) + "".join(parcels)
    return '<?xml version="1.0" encoding="UTF-8"?><Info>' + body + "</Info>"


def _redact_gls_secrets(xml: str) -> str:
    return re.sub(
        r"(<PasswordClienteGls>)(.*?)(</PasswordClienteGls>)",
        r"\1********\3",
        xml,
        flags=re.DOTALL,
    )


def _format_gls_xml_preview(xml: str) -> str:
    redacted = _redact_gls_secrets(xml)
    try:
        import xml.dom.minidom

        dom = xml.dom.minidom.parseString(redacted)
        pretty = dom.toprettyxml(indent="  ")
        lines = [ln for ln in pretty.splitlines() if ln.strip()]
        return "\n".join(lines)
    except Exception:
        return redacted


def _preview_field(label: str, value: object) -> dict[str, str]:
    return {"label": label, "value": "" if value is None else str(value).strip()}


def build_gls_send_preview(
    row: dict[str, object],
    config: GlsLabelServiceConfig | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, object]:
    """Anteprima leggibile del payload MU162 ``AddParcel`` (senza inviare a GLS)."""
    from tiktok_shopify_reconcile.shipping import (
        GLS_ZONE_EXTRA_CEE,
        GLS_ZONE_NATIONAL,
        enrich_shipping_row_from_order,
        gls_country_code_for_provincia,
        gls_zone_label,
    )

    config = config or gls_labelservice_config_from_env()
    work_row = dict(row)
    if conn is not None:
        work_row = enrich_shipping_row_from_order(conn, work_row)
    enriched = enrich_row_for_gls(work_row)
    zone = _shipping_zone(enriched)

    def _s(key: str) -> str:
        return str(enriched.get(key) or "").strip()

    error: str | None = None
    xml_preview: str | None = None
    try:
        _validate_gls_row(enriched, zone)
        xml_preview = _format_gls_xml_preview(build_add_parcel_xml(enriched, config))
    except ValueError as exc:
        error = str(exc)

    try:
        colli = max(1, int(str(enriched.get("colli") or 1)))
    except ValueError:
        colli = 1

    international = zone != GLS_ZONE_NATIONAL
    country_code = gls_country_code_for_provincia(_s("country"), _s("province"))
    try:
        peso = float(str(enriched.get("peso_reale_kg") or "1").replace(",", "."))
    except ValueError:
        peso = 1.0
    try:
        peso_vol = float(str(enriched.get("peso_volume") or peso).replace(",", "."))
    except ValueError:
        peso_vol = peso

    fields: list[dict[str, str]] = [
        _preview_field("Metodo GLS", "AddParcel (Label Service MU162)"),
        _preview_field("Sede GLS", config.sede),
        _preview_field("Codice cliente", config.codice_cliente),
        _preview_field("Codice contratto", config.codice_contratto),
        _preview_field("Tipo porto", config.tipo_porto),
        _preview_field("Zona spedizione", gls_zone_label(zone)),
        _preview_field(
            "Tipo spedizione GLS",
            "N (nazionale)" if zone == GLS_ZONE_NATIONAL else "P (Parcel internazionale)",
        ),
        _preview_field("Ordine / BDA", _s("bda_ddt") or _s("order_name")),
        _preview_field("Riferimento cliente", (_s("bda_ddt") or _s("order_name"))[:600]),
        _preview_field("Destinatario", _s("recipient_name")),
        _preview_field("Indirizzo", _s("address")),
        _preview_field("Città", _s("city")),
        _preview_field(
            "CAP",
            _normalize_zip(_s("zip"), international=international),
        ),
        _preview_field(
            "Provincia / paese ISO",
            country_code if international else _normalize_province(_s("province"), international=False),
        ),
        _preview_field("Paese (origine dati)", _s("country")),
        _preview_field("Email", _s("recipient_email")),
        _preview_field("Telefono", _normalize_phone(_s("recipient_phone"))),
        _preview_field("Colli", colli),
        _preview_field("Peso reale (kg)", _format_weight_kg(peso)),
        _preview_field("Peso volume (kg)", _format_weight_kg(peso_vol)),
        _preview_field("Note spedizione", _s("note")[:40]),
    ]
    if international:
        fields.extend(
            [
                _preview_field("Persona di riferimento", _s("persona_riferimento")[:50]),
                _preview_field(
                    "Valore dichiarato (€)",
                    _format_euro(float(str(enriched["declared_value"]).replace(",", ".")))
                    if enriched.get("declared_value") is not None
                    else "",
                ),
                _preview_field("Contenuto", _s("contenuto")[:30]),
                _preview_field("Incoterm", _s("incoterm")),
                _preview_field("Note Incoterm", _s("note_incoterm")[:100]),
            ]
        )
    if zone == GLS_ZONE_EXTRA_CEE:
        fields.extend(
            [
                _preview_field("Categoria merceologica", _s("categoria_merceologica")),
                _preview_field("Fattura doganale", _s("customs_invoice")[:20]),
                _preview_field("Data fattura doganale", _format_date_aammgg(enriched.get("customs_invoice_date"))),
                _preview_field("Pezzi dichiarati", enriched.get("declared_pieces") or colli),
                _preview_field("Nazione origine merce", _s("nazione_origine")),
            ]
        )

    return {
        "shipping_id": enriched.get("id") or row.get("id"),
        "shopify_order_id": enriched.get("shopify_order_id") or row.get("shopify_order_id"),
        "order_name": _s("order_name") or _s("bda_ddt"),
        "zone": zone,
        "zone_label": gls_zone_label(zone),
        "colli": colli,
        "fields": [f for f in fields if f["value"]],
        "xml_preview": xml_preview,
        "error": error,
    }


def build_close_work_day_xml(
    rows: list[dict[str, object]],
    config: GlsLabelServiceConfig,
    *,
    detailed_result: bool = True,
) -> str:
    """XML per ``CloseWorkDay`` con gli stessi destinatari di AddParcel."""

    def _s(row: dict[str, object], key: str) -> str:
        v = row.get(key)
        return "" if v is None else str(v).strip()

    header = [
        f"<SedeGls>{_xml_escape(config.sede)}</SedeGls>",
        f"<CodiceClienteGls>{_xml_escape(config.codice_cliente)}</CodiceClienteGls>",
        f"<PasswordClienteGls>{_xml_escape(config.password)}</PasswordClienteGls>",
    ]
    if detailed_result:
        header.append("<CloseWorkDayResult>S</CloseWorkDayResult>")

    parcels: list[str] = []
    for row in rows:
        enriched = enrich_row_for_gls(row)
        zone = _shipping_zone(enriched)
        _validate_gls_row(enriched, zone)
        try:
            colli = max(1, int(str(enriched.get("colli") or 1)))
        except ValueError:
            colli = 1
        for _ in range(colli):
            parcels.append(
                "".join(
                    _parcel_xml_parts(
                        enriched,
                        config,
                        zone=zone,
                        colli_one=False,
                        for_close=True,
                    )
                )
            )

    body = "".join(header) + "".join(parcels)
    return '<?xml version="1.0" encoding="UTF-8"?><Info>' + body + "</Info>"


def _soap_envelope(method: str, inner: str) -> bytes:
    payload = f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
  xmlns:xsd="http://www.w3.org/2001/XMLSchema"
  xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <{method} xmlns="{NS_LS}">
      {inner}
    </{method}>
  </soap:Body>
</soap:Envelope>"""
    return payload.encode("utf-8")


def _soap_call(
    config: GlsLabelServiceConfig,
    *,
    method: str,
    param_name: str,
    param_value: str,
    timeout: float = 60.0,
) -> str:
    inner = f"<{param_name}>{_xml_escape(param_value)}</{param_name}>"
    body = _soap_envelope(method, inner)
    req = Request(
        config.service_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f"{NS_LS}{method}",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:800]
        raise RuntimeError(f"GLS HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"Errore di rete GLS: {e}") from e


def _soap_call_params(
    config: GlsLabelServiceConfig,
    *,
    method: str,
    params: dict[str, str],
    timeout: float = 60.0,
) -> str:
    parts = "".join(
        f"<{k}>{_xml_escape(v)}</{k}>" for k, v in params.items() if v is not None
    )
    body = _soap_envelope(method, parts)
    req = Request(
        config.service_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f"{NS_LS}{method}",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:800]
        raise RuntimeError(f"GLS HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"Errore di rete GLS: {e}") from e


def _extract_result_xml(soap_response: str, result_tag: str) -> str:
    try:
        root = ET.fromstring(soap_response)
    except ET.ParseError as e:
        raise RuntimeError(f"Risposta SOAP non valida: {soap_response[:400]}") from e

    for el in root.iter():
        if _local_tag(el.tag) == result_tag:
            text = (el.text or "").strip()
            if text:
                return text
            if len(el):
                return ET.tostring(el, encoding="unicode")
    raise RuntimeError(f"Tag {result_tag} assente nella risposta GLS.")


def _parse_infolabel(infolabel_xml: str) -> LabelServiceResult:
    warnings: list[str] = []
    try:
        root = ET.fromstring(infolabel_xml)
    except ET.ParseError:
        if "errore" in infolabel_xml.lower() or "error" in infolabel_xml.lower():
            return LabelServiceResult(success=False, error=infolabel_xml[:500], infolabel_xml=infolabel_xml)
        return LabelServiceResult(
            success=False,
            error="Risposta AddParcel non interpretabile.",
            infolabel_xml=infolabel_xml,
        )

    err = _find_text(root, "DescrizioneErrore") or _find_text(root, "InfoErrore")
    if err and "successo" not in err.lower():
        return LabelServiceResult(success=False, error=err, infolabel_xml=infolabel_xml)

    numero = _find_text(root, "NumeroSpedizione")
    contatore = _find_text(root, "ContatoreProgressivo")
    note = _find_text(root, "NoteSpedizione") or ""
    if note and "check" in note.lower():
        warnings.append(note)

    pdf_b64 = _find_text(root, "FilePdf")
    label_pdf: bytes | None = None
    if pdf_b64:
        try:
            label_pdf = base64.b64decode(pdf_b64, validate=False)
        except Exception:  # noqa: BLE001
            warnings.append("PDF in risposta non decodificabile.")

    if not numero and not contatore:
        parcels = _find_all_text(root, "NumeroSpedizione")
        if parcels:
            numero = parcels[0]
        if not numero:
            return LabelServiceResult(
                success=False,
                error=err or "Nessun numero spedizione in Infolabel.",
                infolabel_xml=infolabel_xml,
                warnings=warnings,
            )

    return LabelServiceResult(
        success=True,
        numero_spedizione=numero,
        contatore_progressivo=contatore,
        label_pdf=label_pdf,
        infolabel_xml=infolabel_xml,
        warnings=warnings,
    )


def add_parcel(
    row: dict[str, object],
    config: GlsLabelServiceConfig | None = None,
    *,
    timeout: float = 60.0,
) -> LabelServiceResult:
    config = config or gls_labelservice_config_from_env()
    if not config.is_ready:
        return LabelServiceResult(
            success=False,
            error="Configurazione MU162 incompleta (.env: GLS_SEDE, GLS_CODICE_CLIENTE/GLS_USER, "
            "GLS_PASSWORD, GLS_CODICE_CONTRATTO).",
        )
    try:
        xml_info = build_add_parcel_xml(row, config)
    except ValueError as e:
        return LabelServiceResult(success=False, error=str(e))

    try:
        soap = _soap_call(
            config,
            method="AddParcel",
            param_name="XMLInfoParcel",
            param_value=xml_info,
            timeout=timeout,
        )
        raw = _extract_result_xml(soap, "AddParcelResult")
        if raw.lstrip().startswith("<"):
            return _parse_infolabel(raw)
        return LabelServiceResult(success=False, error=raw[:500], infolabel_xml=raw)
    except Exception as e:  # noqa: BLE001
        _log.exception("AddParcel GLS fallito")
        return LabelServiceResult(success=False, error=str(e))


def get_pdf_by_sped(
    *,
    config: GlsLabelServiceConfig,
    numero_spedizione: str,
    bda: str,
    numero_collo: str = "1",
    timeout: float = 60.0,
) -> bytes | None:
    soap = _soap_call_params(
        config,
        method="GetPdfBySped",
        params={
            "SedeGls": config.sede,
            "CodiceCliente": config.codice_cliente,
            "Password": config.password,
            "CodiceContratto": config.codice_contratto,
            "NumeroSpedizione": numero_spedizione,
            "Bda": _normalize_bda(bda),
            "NumeroCollo": numero_collo,
            "TipoPorto": config.tipo_porto,
        },
        timeout=timeout,
    )
    root = ET.fromstring(soap)
    for el in root.iter():
        if _local_tag(el.tag) == "GetPdfBySpedResult" and el.text:
            return base64.b64decode(el.text.strip(), validate=False)
    return None


def delete_sped(
    config: GlsLabelServiceConfig,
    numero_spedizione: str,
    *,
    timeout: float = 30.0,
) -> tuple[bool, str]:
    """Annulla spedizione GLS (solo se ancora aperta, prima di CloseWorkDay)."""
    num = re.sub(r"\D", "", (numero_spedizione or "").strip())
    if not num:
        return False, "Numero spedizione mancante."
    try:
        soap = _soap_call_params(
            config,
            method="DeleteSped",
            params={
                "SedeGls": config.sede,
                "CodiceClienteGls": config.codice_cliente,
                "PasswordClienteGls": config.password,
                "NumSpedizione": num,
            },
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    try:
        root = ET.fromstring(soap)
        for el in root.iter():
            if _local_tag(el.tag) == "DeleteSpedResult" and el.text:
                txt = el.text.strip()
                low = txt.lower()
                if any(x in low for x in ("ok", "elimin", "cancell", "non presente")):
                    return True, txt
                return False, txt
    except ET.ParseError:
        pass
    low = soap.lower()
    if "ok" in low or "elimin" in low or "cancell" in low:
        return True, "OK"
    return False, soap[:300]


def close_work_day(
    rows: list[dict[str, object]],
    config: GlsLabelServiceConfig | None = None,
    *,
    timeout: float = 120.0,
) -> tuple[bool, str]:
    """Chiude la giornata GLS. Ritorna (ok, messaggio)."""
    config = config or gls_labelservice_config_from_env()
    if not config.is_ready:
        return False, "Configurazione MU162 incompleta."
    if not rows:
        return False, "Nessuna spedizione da chiudere."
    try:
        xml_info = build_close_work_day_xml(rows, config)
        soap = _soap_call(
            config,
            method="CloseWorkDay",
            param_name="XMLCloseInfoParcel",
            param_value=xml_info,
            timeout=timeout,
        )
        raw = _extract_result_xml(soap, "CloseWorkDayResult")
        if "errore" in raw.lower() and "successo" not in raw.lower():
            return False, raw[:500]
        return True, "CloseWorkDay inviato."
    except Exception as e:  # noqa: BLE001
        _log.exception("CloseWorkDay GLS fallito")
        return False, str(e)


def _parse_list_parcel_xml(xml_text: str) -> list[dict[str, str]]:
    """Estrae righe da ``ListSped`` / ``ListSpedByStato`` / ``ListSpedPeriod*``."""
    out: list[dict[str, str]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for parcel in root.iter():
        if _local_tag(parcel.tag) != "Parcel":
            continue
        fields = (
            "Data",
            "NumSpedizione",
            "RiferimentiCliente",
            "Ddt",
            "DenominazioneDestinatario",
            "CittaDestinatario",
            "ProvinciaDestinatario",
            "StatoSpedizione",
        )
        row = {name: (_find_text(parcel, name) or "").strip() for name in fields}
        if row.get("NumSpedizione"):
            out.append(row)
    return out


def list_sped_on_gls(
    config: GlsLabelServiceConfig | None = None,
    *,
    stato: str | None = "0",
    timeout: float = 60.0,
) -> list[dict[str, str]]:
    """
    Elenco spedizioni su GLS (ultimi ~4 mesi).

    ``stato`` come da doc GLS su ``ListSpedByStato``:
    ``0`` = solo in attesa di chiusura, ``1`` = solo chiuse, vuoto = tutte.
    """
    config = config or gls_labelservice_config_from_env()
    if not config.is_ready:
        return []
    params = {
        "SedeGls": config.sede,
        "CodiceClienteGls": config.codice_cliente,
        "PasswordClienteGls": config.password,
    }
    try:
        if stato is not None and str(stato).strip() != "":
            soap = _soap_call_params(
                config,
                method="ListSpedByStato",
                params={**params, "Stato": str(stato).strip()},
                timeout=timeout,
            )
            raw = _extract_result_xml(soap, "ListSpedByStatoResult")
        else:
            soap = _soap_call_params(
                config, method="ListSped", params=params, timeout=timeout
            )
            raw = _extract_result_xml(soap, "ListSpedResult")
    except Exception as e:  # noqa: BLE001
        _log.warning("list_sped_on_gls fallito: %s", e)
        return []
    return _parse_list_parcel_xml(raw)


def create_label_from_shipping(
    row: dict[str, object],
    config: GlsLabelServiceConfig | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    timeout: float = 60.0,
    fetch_pdf: Callable[..., bytes | None] | None = None,
) -> LabelServiceResult:
    """AddParcel + eventuale GetPdfBySped se il PDF non è in Infolabel."""
    config = config or gls_labelservice_config_from_env()
    fetch_pdf = fetch_pdf or get_pdf_by_sped
    work_row = dict(row)
    if conn is not None:
        from tiktok_shopify_reconcile.shipping import enrich_shipping_row_from_order

        work_row = enrich_shipping_row_from_order(conn, work_row)
    result = add_parcel(work_row, config, timeout=timeout)
    if not result.success:
        return result
    if result.label_pdf or not result.numero_spedizione:
        return result
    bda = str(work_row.get("bda_ddt") or work_row.get("order_name") or "")
    try:
        pdf = fetch_pdf(
            config=config,
            numero_spedizione=result.numero_spedizione,
            bda=bda,
            timeout=timeout,
        )
        if pdf:
            result.label_pdf = pdf
        else:
            result.warnings.append("PDF non recuperato (GetPdfBySped).")
    except Exception as e:  # noqa: BLE001
        result.warnings.append(f"GetPdfBySped: {e}")
    return result


def shipping_labels_dir() -> "Path":
    from pathlib import Path

    raw = (os.environ.get("SHIPPING_LABEL_DIR") or "data/shipping_labels").strip()
    return Path(raw)


def save_label_pdf(shipping_id: int, pdf: bytes) -> "Path":
    from pathlib import Path

    dest = shipping_labels_dir()
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / f"shipping_{shipping_id}.pdf"
    path.write_bytes(pdf)
    return path


def mark_label_created(
    conn: sqlite3.Connection,
    shipping_id: int,
    result: LabelServiceResult,
) -> None:
    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
    from tiktok_shopify_reconcile.shipping import STATUS_PRINTED, _now_iso

    ensure_extended_schema(conn)
    tracking = result.numero_spedizione or ""
    contatore = result.contatore_progressivo or ""
    conn.execute(
        """
        UPDATE shipping SET
          tracking_number = ?,
          gls_contatore_progressivo = ?,
          status = ?,
          updated_at = ?
        WHERE id = ?
        """,
        (tracking, contatore, STATUS_PRINTED, _now_iso(), shipping_id),
    )
