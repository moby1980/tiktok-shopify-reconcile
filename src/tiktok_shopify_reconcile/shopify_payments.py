from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from tiktok_shopify_reconcile.database import import_shopify_payments_upsert
from tiktok_shopify_reconcile.hashutil import stable_row_hash
from tiktok_shopify_reconcile.shopify_api import ShopifyCredentials, admin_graphql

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

PAGE_SIZE = 50


@dataclass
class ShopifyPaymentsSyncSummary:
    pages: int
    fetched: int
    inserted: int
    updated: int
    skipped: int
    dry_run: bool


def _iso_date_from_issued_at(val: object) -> str | None:
    s = str(val).strip() if val is not None else ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _float_or_none(val: object) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _payout_search_query(since_date: str) -> str:
    since = since_date.strip()
    if not since:
        since = "2026-01-01"
    return f"issued_at:>={since}"


def iter_payouts_from_api(
    creds: ShopifyCredentials,
    *,
    since_date: str,
) -> Iterator[dict[str, Any]]:
    """Pagina i payout Shopify Payments con filtro ``issued_at >= since_date``."""
    search_q = _payout_search_query(since_date)
    after: str | None = None
    while True:
        data = admin_graphql(
            creds,
            PAYOUTS_SYNC_QUERY,
            {"first": PAGE_SIZE, "after": after, "query": search_q},
            timeout=60.0,
        )
        account = (data.get("data") or {}).get("shopifyPaymentsAccount")
        if account is None:
            break
        payouts = account.get("payouts") or {}
        nodes = payouts.get("nodes") or []
        for node in nodes:
            yield node
        page_info = payouts.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")
        if not after:
            break
        time.sleep(0.25)


def payout_node_to_row(node: dict[str, Any], *, export_source: str | None) -> dict[str, object]:
    payout_id = str(node.get("legacyResourceId") or "").strip()
    if not payout_id:
        gid = str(node.get("id") or "")
        if gid.rsplit("/", 1)[-1].isdigit():
            payout_id = gid.rsplit("/", 1)[-1]
    net = node.get("net") or {}
    gross = node.get("gross") or {}
    net_amount = _float_or_none(net.get("amount"))
    gross_amount = _float_or_none(gross.get("amount"))
    issued_at = str(node.get("issuedAt") or "").strip() or None
    recon_date = _iso_date_from_issued_at(issued_at)
    row: dict[str, object] = {
        "shopify_payout_id": payout_id,
        "issued_at": issued_at,
        "status": str(node.get("status") or "").strip() or None,
        "transaction_type": str(node.get("transactionType") or "").strip() or None,
        "net_amount": net_amount,
        "gross_amount": gross_amount,
        "currency": str(net.get("currencyCode") or gross.get("currencyCode") or "").strip() or None,
        "recon_payout_date": recon_date,
        "recon_payout_amount": net_amount,
        "export_source": export_source,
    }
    row["row_hash"] = stable_row_hash(
        pd.Series(row),
        exclude=frozenset({"row_hash"}),
    )
    return row


def run_shopify_payments_sync(
    db_path: Path,
    creds: ShopifyCredentials,
    *,
    since_date: str = "2026-01-01",
    export_source: str | None = None,
    dry_run: bool = False,
) -> ShopifyPaymentsSyncSummary:
    """Importa payout Shopify Payments in ``shopify_payments`` (upsert per ``shopify_payout_id``)."""
    rows: list[dict[str, object]] = []
    for node in iter_payouts_from_api(creds, since_date=since_date):
        rows.append(payout_node_to_row(node, export_source=export_source))

    fetched = len(rows)
    pages = max(1, (fetched + PAGE_SIZE - 1) // PAGE_SIZE) if fetched else 0
    if dry_run:
        return ShopifyPaymentsSyncSummary(
            pages=pages,
            fetched=fetched,
            inserted=0,
            updated=0,
            skipped=0,
            dry_run=True,
        )

    imported_at = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        stats = import_shopify_payments_upsert(conn, rows, imported_at)
        conn.commit()
    finally:
        conn.close()

    return ShopifyPaymentsSyncSummary(
        pages=pages,
        fetched=fetched,
        inserted=stats.inserted,
        updated=stats.updated,
        skipped=stats.skipped,
        dry_run=False,
    )
