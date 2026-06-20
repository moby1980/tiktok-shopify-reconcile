from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tiktok_shopify_reconcile.shopify_api import load_env_file


@dataclass
class PayPalCredentials:
    client_id: str
    client_secret: str
    mode: str  # sandbox | live

    @property
    def api_base(self) -> str:
        if self.mode == "sandbox":
            return "https://api-m.sandbox.paypal.com"
        return "https://api-m.paypal.com"


_token_cache: dict[str, tuple[str, float]] = {}

# Scope richiesto per GET /v1/reporting/transactions (Transaction Search).
REPORTING_SEARCH_SCOPE = "https://uri.paypal.com/services/reporting/search/read"


def credentials_from_env() -> PayPalCredentials:
    load_env_file()
    client_id = (os.environ.get("PAYPAL_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("PAYPAL_CLIENT_SECRET") or "").strip()
    mode = (os.environ.get("PAYPAL_MODE") or "live").strip().lower()
    if mode not in ("sandbox", "live"):
        mode = "live"
    if not client_id or not client_secret:
        raise ValueError(
            "Impostare PAYPAL_CLIENT_ID e PAYPAL_CLIENT_SECRET in .env "
            "(e opzionale PAYPAL_MODE=sandbox|live)."
        )
    return PayPalCredentials(client_id=client_id, client_secret=client_secret, mode=mode)


def _basic_auth_header(creds: PayPalCredentials) -> str:
    raw = f"{creds.client_id}:{creds.client_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def clear_token_cache(creds: PayPalCredentials | None = None) -> None:
    """Invalida token in cache (utile dopo aver abilitato Transaction Search in dashboard)."""
    if creds is None:
        _token_cache.clear()
        return
    cache_key = f"{creds.mode}:{creds.client_id}"
    _token_cache.pop(cache_key, None)


def fetch_oauth_token_response(
    creds: PayPalCredentials, *, timeout: float = 30.0, use_cache: bool = True
) -> dict[str, Any]:
    cache_key = f"{creds.mode}:{creds.client_id}"
    if use_cache:
        cached = _token_cache.get(cache_key)
        if cached and cached[1] > time.time() + 60:
            return {"access_token": cached[0], "scope": "", "from_cache": True}

    url = f"{creds.api_base}/v1/oauth2/token"
    body = urlencode(
        {
            "grant_type": "client_credentials",
            "scope": REPORTING_SEARCH_SCOPE,
        }
    ).encode("utf-8")
    req = Request(
        url,
        data=body,
        headers={
            "Authorization": _basic_auth_header(creds),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        hint = ""
        if e.code == 401 and "invalid_client" in err_body:
            other = "live" if creds.mode == "sandbox" else "sandbox"
            hint = (
                f"\nSuggerimento: stai usando PAYPAL_MODE={creds.mode} "
                f"({creds.api_base}). Le credenziali devono essere della scheda "
                f"'{creds.mode.capitalize()}' su developer.paypal.com (App -> "
                f"REST API credentials), non dalla scheda '{other.capitalize()}'. "
                f"Se le credenziali sono Live, imposta PAYPAL_MODE=live."
            )
        raise RuntimeError(f"PayPal OAuth HTTP {e.code}: {err_body[:500]}{hint}") from e
    except URLError as e:
        raise RuntimeError(f"Connessione PayPal fallita: {e}") from e

    token = str(data.get("access_token") or "").strip()
    if not token:
        raise RuntimeError(f"PayPal OAuth: risposta senza access_token: {data}")
    expires_in = int(data.get("expires_in") or 3600)
    _token_cache[cache_key] = (token, time.time() + expires_in)
    data["from_cache"] = False
    return data


def get_access_token(creds: PayPalCredentials, *, timeout: float = 30.0) -> str:
    data = fetch_oauth_token_response(creds, timeout=timeout)
    return str(data["access_token"])


def paypal_get(
    creds: PayPalCredentials,
    path: str,
    *,
    params: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    token = get_access_token(creds)
    q = f"?{urlencode(params)}" if params else ""
    url = f"{creds.api_base}{path}{q}"
    req = Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        hint = ""
        if e.code == 403 and "NOT_AUTHORIZED" in err_body and "reporting" in path:
            hint = (
                "\nSuggerimento: abilita «Transaction Search» nell'app REST su "
                "developer.paypal.com (My Apps & Credentials -> tua app Live -> "
                "spunta Transaction Search -> Save). Poi esegui di nuovo paypal-probe "
                "(oppure attendi fino a ~9h se il token era vecchio). "
                f"Scope atteso nel token: {REPORTING_SEARCH_SCOPE}"
            )
        raise RuntimeError(f"PayPal HTTP {e.code} {path}: {err_body[:800]}{hint}") from e
    except URLError as e:
        raise RuntimeError(f"Connessione PayPal fallita: {e}") from e


def paypal_datetime_iso(dt: datetime) -> str:
    """Formato richiesto da Transaction Search (secondi obbligatori, UTC)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class PayPalProbeResult:
    mode: str
    api_base: str
    oauth_ok: bool
    scope: str
    has_reporting_scope: bool
    transaction_search_ok: bool
    total_items: int | None
    error: str | None = None


def probe_connection(creds: PayPalCredentials, *, refresh_token: bool = False) -> PayPalProbeResult:
    """Verifica OAuth e permesso Transaction Search."""
    if refresh_token:
        clear_token_cache(creds)
    try:
        tok = fetch_oauth_token_response(creds, use_cache=not refresh_token)
    except RuntimeError as e:
        return PayPalProbeResult(
            mode=creds.mode,
            api_base=creds.api_base,
            oauth_ok=False,
            scope="",
            has_reporting_scope=False,
            transaction_search_ok=False,
            total_items=None,
            error=str(e),
        )

    scope = str(tok.get("scope") or "")
    has_scope = REPORTING_SEARCH_SCOPE in scope or "reporting/search/read" in scope
    end = datetime.now(timezone.utc)
    start = end.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        data = paypal_get(
            creds,
            "/v1/reporting/transactions",
            params={
                "start_date": paypal_datetime_iso(start),
                "end_date": paypal_datetime_iso(end),
                "fields": "transaction_info",
                "page_size": "1",
                "page": "1",
            },
        )
        total = int(data.get("total_items") or 0)
        return PayPalProbeResult(
            mode=creds.mode,
            api_base=creds.api_base,
            oauth_ok=True,
            scope=scope,
            has_reporting_scope=has_scope,
            transaction_search_ok=True,
            total_items=total,
        )
    except RuntimeError as e:
        return PayPalProbeResult(
            mode=creds.mode,
            api_base=creds.api_base,
            oauth_ok=True,
            scope=scope,
            has_reporting_scope=has_scope,
            transaction_search_ok=False,
            total_items=None,
            error=str(e),
        )
