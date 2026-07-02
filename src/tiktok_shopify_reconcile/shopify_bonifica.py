from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from tiktok_shopify_reconcile.database import (
    ensure_shopify_table,
    import_shopify_deduped,
    replace_shopify_order_line_items,
    update_shopify_orders_from_api,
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
      note
      phone
      taxesIncluded
      displayFinancialStatus
      paymentGatewayNames
      totalPriceSet { shopMoney { amount } }
      currentTotalPriceSet { shopMoney { amount } }
      totalRefundedSet { shopMoney { amount } }
      totalTaxSet { shopMoney { amount } }
      currentTotalTaxSet { shopMoney { amount } }
      totalDiscountsSet { shopMoney { amount } }
      totalShippingPriceSet { shopMoney { amount } }
      currentShippingPriceSet { shopMoney { amount } }
      discountCodes
      shippingLines(first: 3) {
        nodes {
          title
          originalPriceSet { shopMoney { amount } }
        }
      }
      refunds {
        refundLineItems(first: 50) {
          nodes {
            quantity
            lineItem { id }
          }
        }
      }
      lineItems(first: 100) {
        nodes {
          id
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
    lines_replaced: int
    receipts_regenerated: int = 0
    receipts_regen_errors: int = 0
    dry_run: bool = False

    @property
    def lines_inserted(self) -> int:
        return self.lines_replaced

    @property
    def lines_skipped(self) -> int:
        return 0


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


def _financial_status(order: dict[str, Any]) -> str | None:
    raw = order.get("displayFinancialStatus")
    if raw is None:
        return None
    s = str(raw).strip().lower()
    return s if s else None


def _order_total_sales(order: dict[str, Any]) -> float | None:
    """Totale attuale (post-resi); fallback al totale originale."""
    current = _money((order.get("currentTotalPriceSet") or {}).get("shopMoney"))
    if current is not None:
        return current
    return _money((order.get("totalPriceSet") or {}).get("shopMoney"))


def _refunded_quantities_by_line_id(order: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for refund in order.get("refunds") or []:
        if not refund:
            continue
        for rli in (refund.get("refundLineItems") or {}).get("nodes") or []:
            if not rli:
                continue
            line = rli.get("lineItem") or {}
            lid = line.get("id")
            if not lid:
                continue
            try:
                q = int(rli.get("quantity") or 0)
            except (TypeError, ValueError):
                q = 0
            if q <= 0:
                continue
            out[str(lid)] = out.get(str(lid), 0) + q
    return out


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

    shipping_amount = _money((order.get("currentShippingPriceSet") or {}).get("shopMoney"))
    if shipping_amount is None:
        shipping_amount = _money((order.get("totalShippingPriceSet") or {}).get("shopMoney"))
    taxes = _money((order.get("currentTotalTaxSet") or {}).get("shopMoney"))
    if taxes is None:
        taxes = _money((order.get("totalTaxSet") or {}).get("shopMoney"))

    patch: dict[str, Any] = {
        "shopify_order_id": int(oid),
        "order_name": order.get("name"),
        "customer_name": customer_name,
        "customer_email": order.get("email"),
        "order_date": _iso_date_from_api(order.get("processedAt") or order.get("createdAt")),
        "paid_at": order.get("processedAt") or order.get("createdAt"),
        "order_created_at": order.get("createdAt"),
        "total_sales": _order_total_sales(order),
        "subtotal": None,
        "shipping_amount": shipping_amount,
        "taxes": taxes,
        "discount_code": discount_code,
        "discount_amount": _money((order.get("totalDiscountsSet") or {}).get("shopMoney")),
        "shipping_method": shipping_method,
        "payment_method": payment_method,
        "financial_status": _financial_status(order),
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
        "customer_note": (str(order.get("note") or "").strip() or None),
    }
    return patch


def api_order_line_rows(order: dict[str, Any], *, export_source: str | None = None) -> list[dict[str, Any]]:
    oid = order.get("legacyResourceId")
    if oid is None:
        return []
    oid_i = int(oid)
    src = export_source or "API"
    nodes = (order.get("lineItems") or {}).get("nodes") or []
    refunded = _refunded_quantities_by_line_id(order)
    rows: list[dict[str, Any]] = []
    out_index = 0
    for ln in nodes:
        if not ln:
            continue
        lid = ln.get("id")
        try:
            qty = int(ln.get("quantity") or 0)
        except (TypeError, ValueError):
            qty = 0
        rq = refunded.get(str(lid), 0) if lid else 0
        net_qty = qty - rq
        if net_qty <= 0:
            continue
        price = _money((ln.get("originalUnitPriceSet") or {}).get("shopMoney"))
        rows.append(
            {
                "shopify_order_id": oid_i,
                "line_index": out_index,
                "lineitem_quantity": str(net_qty),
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
        out_index += 1
    return rows


def run_shopify_api_sync(
    db_path: Path,
    creds: ShopifyCredentials,
    *,
    since_date: str = "2026-01-01",
    dry_run: bool = False,
    export_source: str | None = None,
    data_dir: Path | None = None,
    regenerate_receipts: bool = True,
) -> ShopifyApiSyncSummary:
    """
    Scarica ordini da Admin API: inserisce i nuovi, aggiorna totali/anagrafica su ordini
    esistenti (inclusi resi e riaccrediti), sostituisce le righe articolo per ogni ordine sincronizzato.
    """
    from datetime import datetime, timezone

    import pandas as pd

    from tiktok_shopify_reconcile.pipeline import _build_reconciliation_view
    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view

    search_query = f"created_at:>={since_date}"
    synced_oids: set[int] = set()
    fetched = 0
    orders_inserted = orders_updated = orders_skipped = lines_replaced = 0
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
        to_insert: list[dict[str, Any]] = []
        to_update: list[dict[str, Any]] = []
        lines_by_order: dict[int, list[dict[str, Any]]] = {}

        for order in iter_orders_from_api(creds, search_query=search_query):
            fetched += 1
            patch = api_order_to_db_patch(order, export_source=export_source)
            oid = int(patch["shopify_order_id"])
            synced_oids.add(oid)
            lines_by_order[oid] = api_order_line_rows(order, export_source=export_source)
            if oid in existing:
                to_update.append(patch)
            else:
                to_insert.append(patch)

        orders_skipped = len(to_update)

        if dry_run:
            return ShopifyApiSyncSummary(
                fetched=fetched,
                orders_inserted=len(to_insert),
                orders_skipped=orders_skipped,
                orders_enriched=orders_skipped,
                lines_replaced=sum(len(v) for v in lines_by_order.values()),
                dry_run=True,
            )

        imported_at = datetime.now(timezone.utc).isoformat()
        if to_insert:
            ins_df = pd.DataFrame(to_insert)
            ins_df["imported_at"] = imported_at
            st = import_shopify_deduped(conn, ins_df, imported_at)
            orders_inserted = st.inserted

        if to_update:
            orders_updated = update_shopify_orders_from_api(conn, to_update)

        for oid in synced_oids:
            lines_replaced += replace_shopify_order_line_items(
                conn,
                oid,
                lines_by_order.get(oid, []),
                imported_at,
            )

        _build_reconciliation_view(conn)
        rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    receipts_regenerated = 0
    receipts_regen_errors = 0
    if regenerate_receipts and not dry_run and synced_oids:
        from tiktok_shopify_reconcile.receipts import regenerate_receipts_after_order_sync

        receipts_regenerated, regen_err = regenerate_receipts_after_order_sync(
            db_path=db_path,
            shopify_order_ids=synced_oids,
            data_dir=data_dir or Path("data"),
        )
        receipts_regen_errors = len(regen_err)

    return ShopifyApiSyncSummary(
        fetched=fetched,
        orders_inserted=orders_inserted,
        orders_skipped=orders_skipped,
        orders_enriched=orders_updated,
        lines_replaced=lines_replaced,
        receipts_regenerated=receipts_regenerated,
        receipts_regen_errors=receipts_regen_errors,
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
