"""Writeback tracking GLS su ordini Shopify (Admin GraphQL fulfillment)."""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from typing import Any

from tiktok_shopify_reconcile.shopify_api import (
    ShopifyCredentials,
    admin_graphql,
    admin_rest,
    credentials_from_env,
    order_gid,
)
from tiktok_shopify_reconcile.shipping import get_shipping_by_id

_log = logging.getLogger(__name__)

# Fulfillment order aperti o in lavorazione — idonei a fulfillmentCreate.
_FULFILLABLE_FO_STATUSES = frozenset({"OPEN", "SCHEDULED", "IN_PROGRESS"})

ORDER_FULFILLMENTS_LIGHT_QUERY = """
query ShippingOrderFulfillmentsLight($id: ID!) {
  order(id: $id) {
    id
    displayFulfillmentStatus
    fulfillments(first: 10) {
      id
      status
      trackingInfo {
        company
        number
        url
      }
    }
  }
}
"""

ORDER_FULFILLMENT_STATE_QUERY = """
query ShippingOrderFulfillmentState($id: ID!) {
  order(id: $id) {
    id
    displayFulfillmentStatus
    fulfillments(first: 10) {
      id
      status
      trackingInfo {
        company
        number
        url
      }
    }
    fulfillmentOrders(first: 20) {
      nodes {
        id
        status
        lineItems(first: 50) {
          nodes {
            id
            remainingQuantity
          }
        }
      }
    }
  }
}
"""

FULFILLMENT_CREATE_MUTATION = """
mutation ShippingFulfillmentCreate($fulfillment: FulfillmentInput!) {
  fulfillmentCreate(fulfillment: $fulfillment) {
    fulfillment {
      id
      status
    }
    userErrors {
      field
      message
    }
  }
}
"""

FULFILLMENT_TRACKING_UPDATE_MUTATION = """
mutation ShippingFulfillmentTrackingUpdate(
  $fulfillmentId: ID!
  $trackingInfoInput: FulfillmentTrackingInput!
  $notifyCustomer: Boolean
) {
  fulfillmentTrackingInfoUpdate(
    fulfillmentId: $fulfillmentId
    trackingInfoInput: $trackingInfoInput
    notifyCustomer: $notifyCustomer
  ) {
    fulfillment {
      id
      status
      trackingInfo {
        company
        number
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""


@dataclass(frozen=True)
class ShopifyPushResult:
    success: bool
    message: str
    already_pushed: bool = False


def tracking_company_from_env() -> str:
    return (os.environ.get("SHOPIFY_TRACKING_COMPANY") or "GLS").strip() or "GLS"


def notify_customer_from_env() -> bool:
    return (os.environ.get("SHOPIFY_FULFILLMENT_NOTIFY_CUSTOMER") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def build_tracking_info_input(tracking_number: str) -> dict[str, str]:
    company = tracking_company_from_env()
    info: dict[str, str] = {"company": company, "number": tracking_number}
    url_tpl = (os.environ.get("GLS_TRACKING_URL_TEMPLATE") or "").strip()
    if url_tpl and "{number}" in url_tpl:
        info["url"] = url_tpl.replace("{number}", tracking_number)
    return info


def _user_errors(payload: dict[str, Any], mutation_key: str) -> list[str]:
    block = (payload.get("data") or {}).get(mutation_key) or {}
    return [
        f"{e.get('field')}: {e.get('message')}"
        for e in block.get("userErrors") or []
        if e.get("message")
    ]


def _fetch_order_fulfillment_state(
    creds: ShopifyCredentials, shopify_order_id: int
) -> dict[str, Any] | None:
    """Legge ordine + FO; se manca scope su fulfillmentOrders usa query ridotta."""
    variables = {"id": order_gid(shopify_order_id)}
    try:
        data = admin_graphql(creds, ORDER_FULFILLMENT_STATE_QUERY, variables)
        order = (data.get("data") or {}).get("order")
        if order is not None:
            return order
    except RuntimeError as e:
        if not _graphql_fulfillment_orders_denied(e):
            raise
        _log.info("fulfillmentOrders non leggibile, uso query fulfillments-only")
    data = admin_graphql(creds, ORDER_FULFILLMENTS_LIGHT_QUERY, variables)
    return (data.get("data") or {}).get("order")


def _build_fulfillment_groups(order: dict[str, Any]) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for fo in (order.get("fulfillmentOrders") or {}).get("nodes") or []:
        status = (fo.get("status") or "").strip().upper()
        if status not in _FULFILLABLE_FO_STATUSES:
            continue
        line_items: list[dict[str, Any]] = []
        for li in (fo.get("lineItems") or {}).get("nodes") or []:
            try:
                remaining = int(li.get("remainingQuantity") or 0)
            except (TypeError, ValueError):
                remaining = 0
            if remaining > 0:
                line_items.append({"id": li["id"], "quantity": remaining})
        if line_items:
            groups.append(
                {
                    "fulfillmentOrderId": fo["id"],
                    "fulfillmentOrderLineItems": line_items,
                }
            )
        elif fo.get("id"):
            groups.append({"fulfillmentOrderId": fo["id"]})
    return groups


def _iter_fulfillments(order: dict[str, Any]) -> list[dict[str, Any]]:
    raw = order.get("fulfillments")
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return list(raw.get("nodes") or [])
    return []


def _tracking_already_on_order(order: dict[str, Any], tracking_number: str) -> bool:
    for ff in _iter_fulfillments(order):
        for ti in ff.get("trackingInfo") or []:
            if (ti.get("number") or "").strip() == tracking_number:
                return True
    return False


def _pick_fulfillment_for_tracking_update(
    order: dict[str, Any], tracking_number: str
) -> str | None:
    """Fulfillment esistente senza tracking o con tracking diverso."""
    target = tracking_number.strip()
    for ff in _iter_fulfillments(order):
        fid = ff.get("id")
        if not fid:
            continue
        infos = ff.get("trackingInfo") or []
        if not infos:
            return fid
        for ti in infos:
            num = (ti.get("number") or "").strip()
            if not num or num != target:
                return fid
    return None


SCOPE_HINT = (
    "Scope richiesti: read_orders, read_merchant_managed_fulfillment_orders, "
    "write_merchant_managed_fulfillment_orders (write_fulfillments da solo non basta). "
    "Reinstalla l'app, aggiorna SHOPIFY_ACCESS_TOKEN. "
    "L'utente Shopify deve avere permesso «Evasione ordini» (fulfill_and_ship_orders)."
)


def _graphql_fulfillment_orders_denied(exc: BaseException) -> bool:
    msg = str(exc)
    return "fulfillmentOrders" in msg and (
        "ACCESS_DENIED" in msg or "Access denied" in msg
    )


def _location_id_from_env() -> int | None:
    raw = (os.environ.get("SHOPIFY_LOCATION_ID") or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _primary_location_id(creds: ShopifyCredentials) -> int | None:
    env_loc = _location_id_from_env()
    if env_loc is not None:
        return env_loc
    try:
        data = admin_rest(creds, "locations.json?limit=1")
    except RuntimeError:
        return None
    locs = data.get("locations") or []
    if not locs:
        return None
    try:
        return int(locs[0]["id"])
    except (TypeError, ValueError, KeyError):
        return None


def _push_tracking_via_rest(
    creds: ShopifyCredentials,
    shopify_order_id: int,
    tracking_number: str,
) -> ShopifyPushResult:
    """Fallback REST per negozi senza scope GraphQL su fulfillmentOrders."""
    data = admin_rest(creds, f"orders/{shopify_order_id}.json?fields=id,line_items,location_id")
    order = data.get("order")
    if not order:
        return ShopifyPushResult(False, f"Ordine {shopify_order_id} non trovato (REST).")

    line_items = [
        {"id": li["id"], "quantity": li["quantity"]}
        for li in (order.get("line_items") or [])
        if li.get("fulfillable_quantity", li.get("quantity", 0)) > 0
    ]
    if not line_items:
        line_items = [
            {"id": li["id"], "quantity": li["quantity"]}
            for li in (order.get("line_items") or [])
        ]
    if not line_items:
        return ShopifyPushResult(False, "Ordine senza righe evadibili (REST).")

    location_id = order.get("location_id") or _primary_location_id(creds)
    if not location_id:
        return ShopifyPushResult(
            False,
            "location_id mancante: imposta SHOPIFY_LOCATION_ID in .env "
            "(ID sede da Shopify Admin) o aggiungi scope read_locations.",
        )

    payload = {
        "fulfillment": {
            "location_id": int(location_id),
            "tracking_number": tracking_number,
            "tracking_company": tracking_company_from_env(),
            "notify_customer": notify_customer_from_env(),
            "line_items": line_items,
        }
    }
    try:
        out = admin_rest(
            creds,
            f"orders/{shopify_order_id}/fulfillments.json",
            method="POST",
            body=payload,
        )
    except RuntimeError as e:
        if "403" in str(e) or "ACCESS" in str(e).upper():
            return ShopifyPushResult(
                False,
                "Permessi Shopify insufficienti: aggiungi scope "
                "write_fulfillments o write_merchant_managed_fulfillment_orders "
                "all'app Custom e reinstalla.",
            )
        return ShopifyPushResult(False, str(e))

    ff = out.get("fulfillment") or {}
    if ff.get("id"):
        return ShopifyPushResult(
            True,
            f"Fulfillment REST creato su Shopify ({tracking_number}).",
        )
    return ShopifyPushResult(False, f"Risposta REST inattesa: {str(out)[:200]}")


def push_tracking_to_shopify(
    shopify_order_id: int,
    tracking_number: str,
    *,
    creds: ShopifyCredentials | None = None,
) -> ShopifyPushResult:
    """Crea fulfillment o aggiorna tracking su Shopify Admin."""
    tracking_number = (tracking_number or "").strip()
    if not tracking_number:
        return ShopifyPushResult(False, "Numero tracking vuoto.")

    creds = creds or credentials_from_env()
    order = _fetch_order_fulfillment_state(creds, shopify_order_id)
    if order is None:
        return ShopifyPushResult(False, f"Ordine {shopify_order_id} non trovato su Shopify.")

    if _tracking_already_on_order(order, tracking_number):
        return ShopifyPushResult(
            True,
            f"Tracking {tracking_number} già presente su Shopify.",
            already_pushed=True,
        )

    groups = _build_fulfillment_groups(order)
    tracking_info = build_tracking_info_input(tracking_number)
    notify = notify_customer_from_env()

    if groups:
        variables = {
            "fulfillment": {
                "lineItemsByFulfillmentOrder": groups,
                "trackingInfo": tracking_info,
                "notifyCustomer": notify,
            }
        }
        data = admin_graphql(creds, FULFILLMENT_CREATE_MUTATION, variables)
        errors = _user_errors(data, "fulfillmentCreate")
        if errors:
            return ShopifyPushResult(False, "; ".join(errors))
        ff = (data.get("data") or {}).get("fulfillmentCreate", {}).get("fulfillment")
        if ff and ff.get("id"):
            return ShopifyPushResult(
                True,
                f"Fulfillment creato su Shopify ({tracking_number}).",
            )
        return ShopifyPushResult(False, "fulfillmentCreate senza fulfillment in risposta.")

    fid = _pick_fulfillment_for_tracking_update(order, tracking_number)
    if fid:
        try:
            data = admin_graphql(
                creds,
                FULFILLMENT_TRACKING_UPDATE_MUTATION,
                {
                    "fulfillmentId": fid,
                    "trackingInfoInput": tracking_info,
                    "notifyCustomer": notify,
                },
            )
        except RuntimeError as e:
            if "fulfillmentTrackingInfoUpdate" in str(e) and "ACCESS_DENIED" in str(e):
                return ShopifyPushResult(False, SCOPE_HINT)
            raise
        errors = _user_errors(data, "fulfillmentTrackingInfoUpdate")
        if errors:
            return ShopifyPushResult(False, "; ".join(errors))
        return ShopifyPushResult(
            True,
            f"Tracking aggiornato su fulfillment esistente ({tracking_number}).",
        )

    status = order.get("displayFulfillmentStatus") or "?"
    return ShopifyPushResult(
        False,
        f"Nessun fulfillment order evadibile e nessun fulfillment da aggiornare "
        f"(stato ordine: {status}).",
    )


def mark_pushed_to_shopify(conn: sqlite3.Connection, shipping_id: int) -> None:
    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
    from tiktok_shopify_reconcile.shipping import _now_iso

    ensure_extended_schema(conn)
    conn.execute(
        "UPDATE shipping SET pushed_to_shopify = 1, updated_at = ? WHERE id = ?",
        (_now_iso(), shipping_id),
    )


def push_shipping_tracking_to_shopify(
    conn: sqlite3.Connection,
    shipping_id: int,
    *,
    force: bool = False,
) -> ShopifyPushResult:
    """Invia tracking della riga ``shipping`` a Shopify e marca ``pushed_to_shopify``."""
    row = get_shipping_by_id(conn, shipping_id)
    if row is None:
        return ShopifyPushResult(False, "Spedizione non trovata.")
    if row.get("pushed_to_shopify") and not force:
        return ShopifyPushResult(
            True,
            "Tracking già inviato a Shopify (usa forza per reinviare).",
            already_pushed=True,
        )
    tracking = (row.get("tracking_number") or "").strip()
    if not tracking:
        return ShopifyPushResult(False, "Nessun tracking GLS salvato.")

    try:
        oid = int(row["shopify_order_id"])
    except (TypeError, ValueError, KeyError):
        return ShopifyPushResult(False, "shopify_order_id mancante.")

    try:
        result = push_tracking_to_shopify(oid, tracking)
    except (RuntimeError, ValueError) as e:
        _log.exception("push_shipping_tracking_to_shopify id=%s", shipping_id)
        return ShopifyPushResult(False, str(e))

    if result.success and not result.already_pushed:
        mark_pushed_to_shopify(conn, shipping_id)
    elif result.success and result.already_pushed:
        mark_pushed_to_shopify(conn, shipping_id)

    return result
