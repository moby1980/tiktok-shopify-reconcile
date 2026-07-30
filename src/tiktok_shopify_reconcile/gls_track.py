"""GLS MU40 Track & Trace (XML infoweb)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tiktok_shopify_reconcile.gls_labelservice import GlsLabelServiceConfig, gls_labelservice_config_from_env

TRACK_BASE = "https://infoweb.gls-italy.com/XML/get_xml_track.php"

_DELIVERED = re.compile(r"CONSEGN|DELIVERED|CONSEGNATA", re.I)
_GIACENZA = re.compile(r"GIACEN|DEPOSIT|FERM", re.I)
_TRANSIT = re.compile(r"VIAGGIO|TRANSIT|PARTIT|IN CONSEGNA|IN LIVRAISON", re.I)
_PREPARATION = re.compile(r"DATI SPEDIZ|PRENOT|ATTESA|INSERIT", re.I)


@dataclass
class GlsTrackInfo:
    num_spedizione: str
    status: str
    status_code: str
    detail: str
    raw_xml: str = ""


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def classify_track_text(text: str) -> tuple[str, str]:
    t = (text or "").strip()
    if not t:
        return "unknown", ""
    if _DELIVERED.search(t):
        return "delivered", t
    if _GIACENZA.search(t):
        return "giacenza", t
    if _TRANSIT.search(t):
        return "in_transit", t
    if _PREPARATION.search(t):
        return "preparation", t
    return "in_transit", t


def parse_track_xml(xml_text: str, *, num_spedizione: str = "") -> GlsTrackInfo:
    detail_parts: list[str] = []
    status = "unknown"
    for chunk in re.findall(r"[^<>]+", xml_text or ""):
        s = chunk.strip()
        if s and len(s) > 2 and not s.startswith("?"):
            detail_parts.append(s)
    detail = " · ".join(detail_parts[:5])
    status, _ = classify_track_text(detail or xml_text)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return GlsTrackInfo(
            num_spedizione=num_spedizione,
            status=status,
            status_code=status,
            detail=detail or (xml_text[:200] if xml_text else ""),
            raw_xml=xml_text,
        )
    for el in root.iter():
        tag = _local_tag(el.tag).lower()
        text = (el.text or "").strip()
        if not text:
            continue
        if tag in ("stato", "status", "descrizione", "desc", "note", "evento"):
            st, _ = classify_track_text(text)
            if st != "unknown":
                status = st
            detail = text if not detail else detail
    return GlsTrackInfo(
        num_spedizione=num_spedizione,
        status=status,
        status_code=status,
        detail=detail,
        raw_xml=xml_text,
    )


def fetch_track_by_numsped(
    num_spedizione: str,
    config: GlsLabelServiceConfig | None = None,
    *,
    timeout: float = 30.0,
) -> GlsTrackInfo | None:
    config = config or gls_labelservice_config_from_env()
    if not config.is_ready or not num_spedizione.strip():
        return None
    params = {
        "NumSped": num_spedizione.strip(),
        "CodCli": config.codice_contratto,
    }
    url = f"{TRACK_BASE}?{urlencode(params)}"
    try:
        req = Request(url, headers={"User-Agent": "tiktok-shopify-reconcile/1.0"})
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except (HTTPError, URLError, TimeoutError, OSError):
        return None
    if not raw.strip():
        return None
    return parse_track_xml(raw, num_spedizione=num_spedizione.strip())
