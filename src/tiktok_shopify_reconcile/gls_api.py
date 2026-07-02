"""Client per l'API ufficiale GLS (creazione spedizioni + etichette PDF).

Alternativa robusta all'automazione browser (``shipping_print.py``): l'API
restituisce direttamente il numero di tracking e l'etichetta in PDF, senza
dover passare dal portale Web Labeling.

API di riferimento: **GLS ShipIT API v1** (dev portal: ``ShipIT-Farm API v1``,
spec OpenAPI ``shipit-farm.yaml``).

Dettagli confermati dalla spec ufficiale:

* Base URL ShipIT:
    - Produzione: https://api.gls-group.net/shipit-farm/v1/backend
    - Sandbox:    https://api-sandbox.gls-group.net/shipit-farm/v1/backend
* Creazione colli: ``POST /rs/shipments`` con ``Content-Type:
  application/glsVersion1+json``
* Payload top-level ``ShipmentRequestData``: ``Shipment`` + ``PrintingOptions``
  (le opzioni di stampa NON vanno dentro ``Shipment``).
* Prodotto standard: ``PARCEL`` (enum OpenAPI).
* Autenticazione **OAuth2 client credentials** (Authentication API v2):
    - Produzione: https://api.gls-group.net/oauth2/v2/token
    - Sandbox:    https://api-sandbox.gls-group.net/oauth2/v2/token
* Risposta: ``CreateParcelsResponse.CreatedShipment`` con ``ParcelData[]``
  (tracking) e ``PrintData[]`` (etichette PDF base64).

PREREQUISITO: client_id/secret OAuth2 + ``GLS_API_CONTACT_ID`` (Shipper
obbligatorio) vanno richiesti al referente GLS Italia.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field

_log = logging.getLogger(__name__)

# ShipIT REST base (servers[] nella spec OpenAPI).
DEFAULT_SANDBOX_API_URL = "https://api-sandbox.gls-group.net/shipit-farm/v1/backend"
DEFAULT_PROD_API_URL = "https://api.gls-group.net/shipit-farm/v1/backend"

# Authentication API v2 (host radice, separato dal path ShipIT).
DEFAULT_SANDBOX_TOKEN_URL = "https://api-sandbox.gls-group.net/oauth2/v2/token"
DEFAULT_PROD_TOKEN_URL = "https://api.gls-group.net/oauth2/v2/token"

SHIPMENTS_PATH = "/rs/shipments"
GLS_MEDIA_TYPE = "application/glsVersion1+json"
PRODUCT_PARCEL = "PARCEL"

# Mappa nome paese -> ISO2 per i valori salvati in `shipping.country`.
_COUNTRY_TO_ISO2: dict[str, str] = {
    "italia": "IT",
    "italy": "IT",
    "it": "IT",
    "ita": "IT",
    "francia": "FR",
    "france": "FR",
    "fr": "FR",
    "germania": "DE",
    "germany": "DE",
    "deutschland": "DE",
    "de": "DE",
    "spagna": "ES",
    "spain": "ES",
    "españa": "ES",
    "es": "ES",
    "austria": "AT",
    "at": "AT",
    "belgio": "BE",
    "belgium": "BE",
    "be": "BE",
    "paesi bassi": "NL",
    "netherlands": "NL",
    "olanda": "NL",
    "nl": "NL",
    "svizzera": "CH",
    "switzerland": "CH",
    "ch": "CH",
}


@dataclass
class GlsApiConfig:
    """Credenziali e configurazione per la GLS ShipIT API (da ``.env``).

    L'autenticazione è OAuth2 client credentials: ``client_id``/``client_secret``
    sono forniti da GLS **solo per l'app ShipIT-Farm** sul dev portal (NON sono
    ``GLS_USER``/``GLS_PASSWORD`` del MU162/Web Labeling).
    """

    base_url: str
    client_id: str
    client_secret: str
    contact_id: str
    token_url: str = ""
    sandbox: bool = True

    @property
    def is_ready(self) -> bool:
        return bool(
            self.base_url and self.client_id and self.client_secret and self.contact_id
        )

    @property
    def resolved_token_url(self) -> str:
        if self.token_url:
            return self.token_url
        return DEFAULT_SANDBOX_TOKEN_URL if self.sandbox else DEFAULT_PROD_TOKEN_URL


def gls_api_config_from_env() -> GlsApiConfig:
    sandbox = (os.environ.get("GLS_API_SANDBOX") or "true").strip().lower() not in {
        "0",
        "false",
        "no",
    }
    base_url = (os.environ.get("GLS_API_BASE_URL") or "").strip()
    if not base_url:
        base_url = DEFAULT_SANDBOX_API_URL if sandbox else DEFAULT_PROD_API_URL

    # Solo credenziali OAuth2 dell'app ShipIT-Farm (dev-portal.gls-group.net).
    client_id = (os.environ.get("GLS_API_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("GLS_API_CLIENT_SECRET") or "").strip()
    return GlsApiConfig(
        base_url=base_url.rstrip("/"),
        client_id=client_id,
        client_secret=client_secret,
        contact_id=(os.environ.get("GLS_API_CONTACT_ID") or "").strip(),
        token_url=(os.environ.get("GLS_API_TOKEN_URL") or "").strip().rstrip("/"),
        sandbox=sandbox,
    )


@dataclass
class GlsApiResult:
    success: bool
    consignment_id: str | None = None
    tracking_numbers: list[str] = field(default_factory=list)
    label_pdf: bytes | None = None
    raw_response: dict | None = None
    error: str | None = None


def country_to_iso2(country: str | None) -> str:
    """Normalizza il nome del paese in codice ISO2 (default IT)."""
    c = (country or "").strip().lower()
    if not c:
        return "IT"
    if len(c) == 2:
        return c.upper()
    return _COUNTRY_TO_ISO2.get(c, c[:2].upper())


def build_shipment_request(row: dict[str, object], config: GlsApiConfig) -> dict:
    """Costruisce il payload ``ShipmentRequestData`` per ``POST /rs/shipments``."""

    def _s(key: str) -> str:
        v = row.get(key)
        return "" if v is None else str(v).strip()

    if not config.contact_id:
        raise ValueError("GLS_API_CONTACT_ID obbligatorio (Shipper.ContactID).")

    colli = int(row.get("colli") or 1)
    peso = float(row.get("peso_reale_kg") or 1.0)
    note = _s("note")

    # Un'unità di spedizione per collo, peso ripartito in modo uniforme.
    unit_weight = round(peso / colli, 2) if colli else peso
    shipment_units: list[dict] = []
    for i in range(max(colli, 1)):
        unit: dict = {"Weight": unit_weight}
        if note and i == 0:
            unit["Note1"] = note[:50]
        shipment_units.append(unit)

    consignee_address = {
        "Name1": _s("recipient_name"),
        "CountryCode": country_to_iso2(_s("country")),
        "Zipcode": _s("zip"),
        "City": _s("city"),
        "Street": _s("address"),
        "Province": _s("province"),
        "Email": _s("recipient_email"),
    }
    phone = re.sub(r"\D", "", _s("recipient_phone"))[:16]
    if phone:
        consignee_address["Phone"] = phone
    consignee_address = {k: v for k, v in consignee_address.items() if v}

    return {
        "Shipment": {
            "ShipmentReference": [_s("bda_ddt")] if _s("bda_ddt") else [],
            "Product": PRODUCT_PARCEL,
            "Shipper": {"ContactID": config.contact_id},
            "Consignee": {"Address": consignee_address},
            "ShipmentUnit": shipment_units,
        },
        "PrintingOptions": {
            "ReturnLabels": {"TemplateSet": "NONE", "LabelFormat": "PDF"},
        },
    }


def _decode_label_data(data_field: object) -> bytes | None:
    """Decodifica ``Document.Data`` (stringa o array di stringhe base64)."""
    if isinstance(data_field, list):
        for item in data_field:
            decoded = _decode_label_data(item)
            if decoded:
                return decoded
        return None
    if isinstance(data_field, str) and data_field:
        try:
            return base64.b64decode(data_field)
        except Exception:  # noqa: BLE001
            return None
    return None


def _parse_response(data: dict) -> GlsApiResult:
    """Estrae tracking + etichetta da ``CreateParcelsResponse``."""
    created = data.get("CreatedShipment")
    if not isinstance(created, dict):
        # Fallback tollerante per varianti non documentate.
        created = data

    consignment_id = created.get("CustomerID") or created.get("PickupLocation")
    tracking: list[str] = []
    label_pdf: bytes | None = None

    parcels = created.get("ParcelData") or data.get("ParcelData") or []
    for p in parcels:
        if not isinstance(p, dict):
            continue
        tid = p.get("TrackID") or p.get("trackId") or p.get("trackingId")
        if tid:
            tracking.append(str(tid))

    print_data = created.get("PrintData") or data.get("PrintData") or []
    for doc in print_data:
        if not isinstance(doc, dict):
            continue
        label_pdf = _decode_label_data(doc.get("Data"))
        if label_pdf:
            break
        # Variante legacy: PrintData annidato in ParcelData.
        label_pdf = _decode_label_data(doc.get("PrintData"))
        if label_pdf:
            break

    if label_pdf is None:
        for p in parcels:
            if not isinstance(p, dict):
                continue
            label_pdf = _decode_label_data(p.get("PrintData"))
            if label_pdf:
                break

    return GlsApiResult(
        success=bool(tracking) or consignment_id is not None,
        consignment_id=str(consignment_id) if consignment_id else None,
        tracking_numbers=tracking,
        label_pdf=label_pdf,
        raw_response=data,
    )


# Cache del token in memoria: { token_url|client_id: (access_token, scadenza_epoch) }
_token_cache: dict[str, tuple[str, float]] = {}
_token_lock = threading.Lock()

# Margine di sicurezza per rinnovare il token prima della scadenza effettiva.
_TOKEN_REFRESH_MARGIN_S = 60.0


def get_access_token(
    config: GlsApiConfig,
    *,
    timeout: float = 30.0,
    force_refresh: bool = False,
) -> str:
    """Ottiene un access token OAuth2 (client credentials), con cache.

    Il token GLS vale fino a 4 ore; lo riusiamo finché non è prossimo alla
    scadenza. Solleva ``RuntimeError`` se la richiesta fallisce.
    """
    import requests

    cache_key = f"{config.resolved_token_url}|{config.client_id}"
    now = time.time()
    if not force_refresh:
        with _token_lock:
            cached = _token_cache.get(cache_key)
            if cached and cached[1] - _TOKEN_REFRESH_MARGIN_S > now:
                return cached[0]

    resp = requests.post(
        config.resolved_token_url,
        data={"grant_type": "client_credentials"},
        auth=(config.client_id, config.client_secret),
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"OAuth2 token GLS fallito {resp.status_code}: {resp.text[:300]}"
        )
    data = resp.json()
    token = data.get("access_token")
    if not token:
        raise RuntimeError(f"Risposta token GLS priva di access_token: {data}")

    # expires_in in secondi (default prudenziale 4h come da doc GLS).
    expires_in = float(data.get("expires_in") or 4 * 3600)
    with _token_lock:
        _token_cache[cache_key] = (str(token), now + expires_in)
    return str(token)


def create_shipment(
    row: dict[str, object],
    config: GlsApiConfig | None = None,
    *,
    timeout: float = 30.0,
) -> GlsApiResult:
    """Crea una spedizione via API GLS e restituisce tracking + etichetta PDF."""
    config = config or gls_api_config_from_env()
    if not config.is_ready:
        return GlsApiResult(
            success=False,
            error="Configurazione API GLS mancante in .env (GLS_API_BASE_URL / "
            "GLS_API_CLIENT_ID / GLS_API_CLIENT_SECRET / GLS_API_CONTACT_ID).",
        )

    try:
        import requests
    except ImportError:
        return GlsApiResult(success=False, error="Modulo 'requests' non installato.")

    try:
        token = get_access_token(config, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        _log.exception("Autenticazione OAuth2 GLS fallita")
        return GlsApiResult(success=False, error=f"Autenticazione GLS fallita: {e}")

    try:
        payload = build_shipment_request(row, config)
    except ValueError as e:
        return GlsApiResult(success=False, error=str(e))

    url = f"{config.base_url.rstrip('/')}{SHIPMENTS_PATH}"

    try:
        resp = requests.post(
            url,
            json=payload,
            headers={
                "Accept": GLS_MEDIA_TYPE,
                "Content-Type": GLS_MEDIA_TYPE,
                "Authorization": f"Bearer {token}",
            },
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        _log.exception("Chiamata API GLS fallita")
        return GlsApiResult(success=False, error=f"Errore di rete: {e}")

    if resp.status_code >= 400:
        return GlsApiResult(
            success=False,
            error=f"GLS ha risposto {resp.status_code}: {resp.text[:500]}",
        )

    try:
        data = resp.json()
    except ValueError:
        return GlsApiResult(
            success=False, error=f"Risposta non JSON: {resp.text[:500]}"
        )

    return _parse_response(data)
