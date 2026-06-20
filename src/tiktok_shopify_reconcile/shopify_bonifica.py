from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from tiktok_shopify_reconcile.database import (
    ensure_shopify_table,
    enrich_shopify_orders_from_export,
    import_shopify_deduped,
    import_shopify_line_items_deduped,
    quote_ident,
)
from tiktok_shopify_reconcile.shopify import extract_tiktok_id_from_tags_concat
from tiktok_shopify_reconcile.shopify_api import ShopifyCredentials, admin_graphql

# Paginazione ordini (Admin GraphQL). Richiede scope read_orders;
# per storico oltre 60 giorni anche read_all_orders sull'app.
ORDERS_BONIFICA_QUERY = """
query OrdersBonifica($first: Int!, $after: String, $query: String) {
  orders(first: $first, after: $after, query: $query, sortKey: CREATED_AT) {
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      legacyResourceId
      name
      createdAt
      processedAt
      email
      phone
      taxesIncluded
      displayFinancialStatus
      paymentGatewayNames
      totalPriceSet { shopMoney { amount } }
      totalTaxSet { shopMoney { amount } }
      totalDiscountsSet { shopMoney { amount } }
      totalShippingPriceSet { shopMoney { amount } }
      discountCodes
      shippingLines(first: 3) {
        nodes {
          title
          originalPriceSet { shopMoney { amount } }
        }
      }
      lineItems(first: 100) {
        nodes {
          name
          quantity
          sku
          originalUnitPriceSet { shopMoney { amount } }
        }
      }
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
        address1
        address2
        city
        provinceCode
        zip
        countryCodeV2
        phone
      }
      customer {
        legacyResourceId
      }
      tags
    }
  }
}
"""

PAGE_SIZE = 50


@dataclass
class BonificaSummary:
    pages: int
    fetched: int
    updated: int
    not_in_db: int
    dry_run: bool


@dataclass
class ShopifyApiSyncSummary:
    fetched: int
    orders_inserted: int
    orders_skipped: int
    orders_enriched: int
    lines_inserted: int
    lines_skipped: int
    dry_run: bool = False


def _money(amount_node: dict[str, Any] | None) -> float | None:
    if not amount_node:
        return None
    raw = amount_node.get("amount")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _addr_field(addr: dict[str, Any] | None, key: str) -> str | None:
    if not addr:
        return None
    val = addr.get(key)
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _iso_date_from_api(dt: str | None) -> str | None:
    if not dt or len(dt) < 10:
        return None
    return dt[:10]


def api_order_to_db_patch(order: dict[str, Any], *, export_source: str | None = None) -> dict[str, Any]:
    """Mappa un nodo Order GraphQL → colonne shopify_orders (patch parziale)."""
    billing = order.get("billingAddress") or {}
    shipping = order.get("shippingAddress") or {}
    customer = order.get("customer") or {}
    oid = order.get("legacyResourceId")
    if oid is None:
        raise ValueError("legacyResourceId mancante")

    billing_name = _addr_field(billing, "name")
    shipping_name = _addr_field(shipping, "name")
    customer_name = billing_name or shipping_name

    discount_codes = order.get("discountCodes") or []
    discount_code = discount_codes[0] if discount_codes else None

    tags = order.get("tags") or []
    tags_concat = "|".join(sorted({str(t).strip() for t in tags if str(t).strip()}))

    ship_lines = (order.get("shippingLines") or {}).get("nodes") or []
    shipping_method = ship_lines[0].get("title") if ship_lines else None

    payment_gw = order.get("paymentGatewayNames") or []
    payment_method = payment_gw[0] if payment_gw else None

    patch: dict[str, Any] = {
        "shopify_order_id": int(oid),
        "order_name": order.get("name"),
        "customer_name": customer_name,
        "customer_email": order.get("email"),
        "order_date": _iso_date_from_api(order.get("processedAt") or order.get("createdAt")),
        "paid_at": order.get("processedAt") or order.get("createdAt"),
        "order_created_at": order.get("createdAt"),
        "total_sales": _money((order.get("totalPriceSet") or {}).get("shopMoney")),
        "subtotal": None,
        "shipping_amount": _money((order.get("totalShippingPriceSet") or {}).get("shopMoney")),
        "taxes": _money((order.get("totalTaxSet") or {}).get("shopMoney")),
        "discount_code": discount_code,
        "discount_amount": _money((order.get("totalDiscountsSet") or {}).get("shopMoney")),
        "shipping_method": shipping_method,
        "payment_method": payment_method,
        "tags_concat": tags_concat if tags_concat else None,
        "tiktok_order_id": extract_tiktok_id_from_tags_concat(tags_concat or ""),
        "export_source": export_source,
        "shopify_customer_id": customer.get("legacyResourceId"),
        "billing_company": _addr_field(billing, "company"),
        "billing_address1": _addr_field(billing, "address1"),
        "billing_address2": _addr_field(billing, "address2"),
        "billing_city": _addr_field(billing, "city"),
        "billing_zip": _addr_field(billing, "zip"),
        "billing_province": _addr_field(billing, "provinceCode"),
        "billing_country": _addr_field(billing, "countryCodeV2"),
        "billing_phone": _addr_field(billing, "phone") or order.get("phone"),
        "shipping_name": shipping_name,
        "shipping_company": _addr_field(shipping, "company"),
        "shipping_address1": _addr_field(shipping, "address1"),
        "shipping_address2": _addr_field(shipping, "address2"),
        "shipping_city": _addr_field(shipping, "city"),
        "shipping_zip": _addr_field(shipping, "zip"),
        "shipping_province": _addr_field(shipping, "provinceCode"),
        "shipping_country": _addr_field(shipping, "countryCodeV2"),
        "shipping_phone": _addr_field(shipping, "phone"),
        "customer_note": None,
    }
    return patch


def api_order_line_rows(order: dict[str, Any], *, export_source: str | None = None) -> list[dict[str, Any]]:
    oid = order.get("legacyResourceId")
    if oid is None:
        return []
    oid_i = int(oid)
    src = export_source or "API"
    nodes = (order.get("lineItems") or {}).get("nodes") or []
    rows: list[dict[str, Any]] = []
    for i, ln in enumerate(nodes):
        if not ln:
            continue
        qty = ln.get("quantity", 1)
        price = _money((ln.get("originalUnitPriceSet") or {}).get("shopMoney"))
        rows.append(
            {
                "shopify_order_id": oid_i,
                "line_index": i,
                "lineitem_quantity": str(qty) if qty is not None else "1",
                "lineitem_name": ln.get("name"),
                "lineitem_price": f"{price:.2f}" if price is not None else None,
                "lineitem_compare_at_price": None,
                "lineitem_sku": ln.get("sku"),
                "lineitem_fulfillment_status": None,
                "vendor": None,
                "created_at": None,
                "export_source": src,
            }
        )
    return rows


def run_shopify_api_sync(
    db_path: Path,
    creds: ShopifyCredentials,
    *,
    since_date: str = "2026-01-01",
    dry_run: bool = False,
    export_source: str | None = None,
) -> ShopifyApiSyncSummary:
    """
    Scarica ordini da Admin API: inserisce i nuovi, salta i già presenti,
    aggiorna anagrafica su ordini esistenti, importa righe articolo (dedupe row_hash).
    """
    from datetime import datetime, timezone

    import pandas as pd

    from tiktok_shopify_reconcile.pipeline import _build_reconciliation_view
    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view

    search_query = f"created_at:>={since_date}"
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        existing = {
            int(r[0])
            for r in conn.execute(
                f"SELECT {quote_ident('shopify_order_id')} FROM {quote_ident('shopify_orders')}"
            ).fetchall()
        }
        fetched = 0
        to_insert: list[dict[str, Any]] = []
        to_enrich: list[dict[str, Any]] = []
        line_rows: list[dict[str, Any]] = []

        for order in iter_orders_from_api(creds, search_query=search_query):
            fetched += 1
            patch = api_order_to_db_patch(order, export_source=export_source)
            oid = int(patch["shopify_order_id"])
            line_rows.extend(api_order_line_rows(order, export_source=export_source))
            if oid in existing:
                to_enrich.append(patch)
            else:
                to_insert.append(patch)

        orders_inserted = orders_enriched = 0
        orders_skipped = len(to_enrich)
        lines_inserted = lines_skipped = 0

        if dry_run:
            return ShopifyApiSyncSummary(
                fetched=fetched,
                orders_inserted=len(to_insert),
                orders_skipped=orders_skipped,
                orders_enriched=orders_skipped,
                lines_inserted=len(line_rows),
                lines_skipped=0,
                dry_run=True,
            )

        imported_at = datetime.now(timezone.utc).isoformat()
        if to_insert:
            ins_df = pd.DataFrame(to_insert)
            ins_df["imported_at"] = imported_at
            st = import_shopify_deduped(conn, ins_df, imported_at)
            orders_inserted = st.inserted

        if to_enrich:
            enrich_df = pd.DataFrame(to_enrich)
            orders_enriched = enrich_shopify_orders_from_export(conn, enrich_df)

        if line_rows:
            lines_df = pd.DataFrame(line_rows)
            lst = import_shopify_line_items_deduped(conn, lines_df, imported_at)
            lines_inserted = lst.inserted
            lines_skipped = lst.skipped

        _build_reconciliation_view(conn)
        rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    return ShopifyApiSyncSummary(
        fetched=fetched,
        orders_inserted=orders_inserted,
        orders_skipped=orders_skipped,
        orders_enriched=orders_enriched,
        lines_inserted=lines_inserted,
        lines_skipped=lines_skipped,
        dry_run=False,
    )


def iter_orders_from_api(
    creds: ShopifyCredentials,
    *,
    search_query: str,
    page_size: int = PAGE_SIZE,
    pause_sec: float = 0.25,
) -> Iterator[dict[str, Any]]:
    """Scorre tutti gli ordini che matchano ``search_query`` (sintassi search Shopify)."""
    after: str | None = None
    while True:
        data = admin_graphql(
            creds,
            ORDERS_BONIFICA_QUERY,
            {"first": page_size, "after": after, "query": search_query},
        )
        block = (data.get("data") or {}).get("orders") or {}
        for node in block.get("nodes") or []:
            if node:
                yield node
        page_info = block.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")
        if pause_sec > 0:
            time.sleep(pause_sec)


def run_shopify_bonifica(
    db_path: Path,
    creds: ShopifyCredentials,
    *,
    since_date: str = "2026-01-01",
    dry_run: bool = False,
    export_source: str | None = None,
) -> BonificaSummary:
    """Compat CLI: esegue sync API e mappa il riepilogo."""
    s = run_shopify_api_sync(
        db_path,
        creds,
        since_date=since_date,
        dry_run=dry_run,
        export_source=export_source,
    )
    pages = max(1, (s.fetched + PAGE_SIZE - 1) // PAGE_SIZE) if s.fetched else 0
    return BonificaSummary(
        pages=pages,
        fetched=s.fetched,
        updated=s.orders_enriched,
        not_in_db=s.orders_inserted if dry_run else 0,
        dry_run=s.dry_run,
    )
