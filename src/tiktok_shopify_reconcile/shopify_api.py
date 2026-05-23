from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Versione Admin API (aggiornare se necessario).
SHOPIFY_API_VERSION = "2025-01"

RECEIPT_PROBE_QUERY = """
query ReceiptProbe($id: ID!) {
  order(id: $id) {
    legacyResourceId
    name
    createdAt
    taxesIncluded
    email
    phone
    displayFinancialStatus
    paymentGatewayNames
    totalPriceSet { shopMoney { amount currencyCode } }
    totalTaxSet { shopMoney { amount } }
    totalDiscountsSet { shopMoney { amount } }
    totalShippingPriceSet { shopMoney { amount } }
    billingAddress {
      name
      company
      address1
      address2
      city
      provinceCode
      zip
      countryCodeV2
      phone
    }
    shippingAddress {
      name
      company
      city
      provinceCode
      zip
      countryCodeV2
    }
    customer {
      legacyResourceId
    }
    lineItems(first: 20) {
      nodes {
        name
        quantity
        taxable
        originalUnitPriceSet { shopMoney { amount } }
        taxLines {
          title
          ratePercentage
          priceSet { shopMoney { amount } }
        }
      }
    }
    taxLines {
      title
      ratePercentage
      priceSet { shopMoney { amount } }
    }
    tags
  }
}
"""


@dataclass
class ShopifyCredentials:
    shop: str
    access_token: str


def load_env_file(path: Path | None = None) -> None:
    """
    Carica variabili da file .env nella root progetto (se esiste).
    Non sovrascrive variabili già impostate nella shell.
    """
    env_path = path or Path.cwd() / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def credentials_from_env() -> ShopifyCredentials:
    load_env_file()
    shop = (os.environ.get("SHOPIFY_SHOP") or "").strip()
    token = (os.environ.get("SHOPIFY_ACCESS_TOKEN") or "").strip()
    if not shop or not token:
        raise ValueError(
            "Impostare SHOPIFY_SHOP (es. mionegozio.myshopify.com) e "
            "SHOPIFY_ACCESS_TOKEN (Admin API access token)."
        )
    if not shop.endswith(".myshopify.com"):
        shop = f"{shop}.myshopify.com"
    return ShopifyCredentials(shop=shop, access_token=token)


def order_gid(shopify_order_id: int | str) -> str:
    return f"gid://shopify/Order/{int(shopify_order_id)}"


def admin_graphql(
    creds: ShopifyCredentials,
    query: str,
    variables: dict[str, Any] | None = None,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    url = f"https://{creds.shop}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    body: dict[str, Any] = {"query": query}
    if variables:
        body["variables"] = variables
    payload = json.dumps(body).encode("utf-8")
    req = Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": creds.access_token,
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Shopify HTTP {e.code}: {err_body[:500]}") from e
    except URLError as e:
        raise RuntimeError(f"Connessione Shopify fallita: {e}") from e

    if data.get("errors"):
        raise RuntimeError(f"Shopify GraphQL errors: {data['errors']}")
    return data


def probe_order_for_receipt(
    creds: ShopifyCredentials,
    shopify_order_id: int | str,
) -> dict[str, Any]:
    """Scarica un ordine (campi utili per ricevuta / mapping DB)."""
    data = admin_graphql(
        creds,
        RECEIPT_PROBE_QUERY,
        {"id": order_gid(shopify_order_id)},
    )
    order = (data.get("data") or {}).get("order")
    if order is None:
        raise ValueError(f"Ordine {shopify_order_id} non trovato su {creds.shop}")
    return order


def probe_connection(creds: ShopifyCredentials) -> dict[str, Any]:
    """Query minima per verificare token e shop."""
    q = "{ shop { name myshopifyDomain } }"
    return admin_graphql(creds, q)
