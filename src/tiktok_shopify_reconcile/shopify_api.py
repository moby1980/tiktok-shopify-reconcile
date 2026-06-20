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


BALANCE_TRANSACTION_FIELDS = """
  id
  type
  transactionDate
  sourceType
  sourceId
  sourceOrderTransactionId
  adjustmentReason
  amount { amount currencyCode }
  fee { amount currencyCode }
  net { amount currencyCode }
  associatedOrder {
    id
    name
  }
  associatedPayout {
    id
  }
"""

PAYOUTS_SYNC_QUERY = """
query ShopifyPayoutsSync($first: Int!, $after: String, $query: String) {
  shopifyPaymentsAccount {
    payouts(first: $first, after: $after, sortKey: ISSUED_AT, query: $query) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        id
        legacyResourceId
        issuedAt
        status
        transactionType
        net { amount currencyCode }
        gross { amount currencyCode }
      }
    }
  }
}
"""

BALANCE_TRANSACTIONS_SYNC_QUERY = f"""
query ShopifyBalanceTxSync($first: Int!, $after: String, $query: String) {{
  shopifyPaymentsAccount {{
    balanceTransactions(first: $first, after: $after, sortKey: PROCESSED_AT, query: $query) {{
      pageInfo {{
        hasNextPage
        endCursor
      }}
      nodes {{
        {BALANCE_TRANSACTION_FIELDS}
      }}
    }}
  }}
}}
"""


def legacy_from_gid(gid: object) -> str | None:
    if gid is None:
        return None
    s = str(gid).strip()
    if not s:
        return None
    tail = s.rsplit("/", 1)[-1]
    return tail if tail.isdigit() else None


def payout_gid(payout_id: int | str) -> str:
    return f"gid://shopify/ShopifyPaymentsPayout/{int(payout_id)}"


def probe_payout_balance_transactions(
    creds: ShopifyCredentials,
    payout_id: int | str,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """GraphQL Admin: righe balance transaction per un payout (``payments_transfer_id``)."""
    search_q = f"payments_transfer_id:{int(payout_id)}"
    data = admin_graphql(
        creds,
        BALANCE_TRANSACTIONS_SYNC_QUERY,
        {"first": limit, "after": None, "query": search_q},
        timeout=60.0,
    )
    account = (data.get("data") or {}).get("shopifyPaymentsAccount")
    if not account:
        return []
    return (account.get("balanceTransactions") or {}).get("nodes") or []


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


def admin_rest(
    creds: ShopifyCredentials,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Chiamata REST Admin (es. fulfillments quando mancano scope GraphQL FO)."""
    path = path.lstrip("/")
    url = f"https://{creds.shop}/admin/api/{SHOPIFY_API_VERSION}/{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": creds.access_token,
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Shopify REST HTTP {e.code}: {err_body[:500]}") from e
    except URLError as e:
        raise RuntimeError(f"Connessione Shopify fallita: {e}") from e
