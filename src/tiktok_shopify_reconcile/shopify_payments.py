from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from tiktok_shopify_reconcile.database import (
    import_shopify_payments_upsert,
    import_shopify_payout_transactions_upsert,
)
from tiktok_shopify_reconcile.hashutil import stable_row_hash
from tiktok_shopify_reconcile.shopify_api import (
    PAYOUTS_SYNC_QUERY,
    ShopifyCredentials,
    admin_graphql,
    legacy_from_gid,
)

PAGE_SIZE = 50
BALANCE_PAGE_SIZE = 100

BALANCE_TRANSACTIONS_FOR_PAYOUT_QUERY = """
query ShopifyBalanceTxForPayout($first: Int!, $after: String, $query: String) {
  shopifyPaymentsAccount {
    balanceTransactions(first: $first, after: $after, sortKey: PROCESSED_AT, query: $query) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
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
      }
    }
  }
}
"""


@dataclass
class ShopifyPaymentsSyncSummary:
    pages: int
    fetched: int
    inserted: int
    updated: int
    skipped: int
    lines_fetched: int
    lines_inserted: int
    lines_updated: int
    lines_skipped: int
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


def _str_or_none(val: object) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _payout_search_query(since_date: str) -> str:
    since = since_date.strip()
    if not since:
        since = "2026-01-01"
    return f"issued_at:>={since}"


def _payout_balance_search_query(payout_id: str) -> str:
    return f"payments_transfer_id:{payout_id.strip()}"


def iter_payouts_from_api(
    creds: ShopifyCredentials,
    *,
    since_date: str,
) -> Iterator[dict[str, Any]]:
    """Pagina payout via GraphQL Admin (``shopifyPaymentsAccount.payouts``)."""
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


def iter_balance_transactions_for_payout(
    creds: ShopifyCredentials,
    *,
    payout_id: str,
) -> Iterator[dict[str, Any]]:
    """GraphQL Admin: righe ledger per payout (filtro ``payments_transfer_id``)."""
    if not payout_id.strip():
        return
    search_q = _payout_balance_search_query(payout_id)
    after: str | None = None
    while True:
        data = admin_graphql(
            creds,
            BALANCE_TRANSACTIONS_FOR_PAYOUT_QUERY,
            {"first": BALANCE_PAGE_SIZE, "after": after, "query": search_q},
            timeout=60.0,
        )
        account = (data.get("data") or {}).get("shopifyPaymentsAccount")
        if account is None:
            break
        balance = account.get("balanceTransactions") or {}
        nodes = balance.get("nodes") or []
        for node in nodes:
            yield node
        page_info = balance.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")
        if not after:
            break
        time.sleep(0.25)


def payout_node_to_row(node: dict[str, Any], *, export_source: str | None) -> dict[str, object]:
    payout_id = str(node.get("legacyResourceId") or "").strip()
    if not payout_id:
        payout_id = legacy_from_gid(node.get("id")) or ""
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


def balance_node_to_row(
    node: dict[str, Any],
    *,
    export_source: str | None,
    payout_id: str | None = None,
) -> dict[str, object]:
    bt_id = legacy_from_gid(node.get("id"))
    if not bt_id:
        return {}
    associated_order = node.get("associatedOrder") or {}
    associated_payout = node.get("associatedPayout") or {}
    amount = node.get("amount") or {}
    fee = node.get("fee") or {}
    net = node.get("net") or {}
    tx_date = str(node.get("transactionDate") or "").strip() or None
    resolved_payout_id = payout_id or legacy_from_gid(associated_payout.get("id"))
    row: dict[str, object] = {
        "balance_transaction_id": bt_id,
        "shopify_payout_id": resolved_payout_id,
        "source_order_transaction_id": _str_or_none(node.get("sourceOrderTransactionId")),
        "shopify_order_id": legacy_from_gid(associated_order.get("id")),
        "order_name": _str_or_none(associated_order.get("name")),
        "transaction_type": _str_or_none(node.get("type")),
        "source_type": _str_or_none(node.get("sourceType")),
        "source_id": _str_or_none(node.get("sourceId")),
        "amount": _float_or_none(amount.get("amount")),
        "fee_amount": _float_or_none(fee.get("amount")),
        "net_amount": _float_or_none(net.get("amount")),
        "currency": _str_or_none(amount.get("currencyCode") or net.get("currencyCode")),
        "transaction_date": tx_date,
        "adjustment_reason": _str_or_none(node.get("adjustmentReason")),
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
    """Importa payout + righe balance transaction via GraphQL Admin API."""
    payout_rows: list[dict[str, object]] = []
    line_rows: list[dict[str, object]] = []
    seen_line_ids: set[str] = set()

    for node in iter_payouts_from_api(creds, since_date=since_date):
        payout_row = payout_node_to_row(node, export_source=export_source)
        payout_id = str(payout_row.get("shopify_payout_id") or "").strip()
        if not payout_id:
            continue
        payout_rows.append(payout_row)
        for bt_node in iter_balance_transactions_for_payout(creds, payout_id=payout_id):
            line_row = balance_node_to_row(
                bt_node,
                export_source=export_source,
                payout_id=payout_id,
            )
            bt_id = str(line_row.get("balance_transaction_id") or "")
            if not bt_id or bt_id in seen_line_ids:
                continue
            seen_line_ids.add(bt_id)
            line_rows.append(line_row)

    fetched = len(payout_rows)
    lines_fetched = len(line_rows)
    pages = max(1, (fetched + PAGE_SIZE - 1) // PAGE_SIZE) if fetched else 0
    if dry_run:
        return ShopifyPaymentsSyncSummary(
            pages=pages,
            fetched=fetched,
            inserted=0,
            updated=0,
            skipped=0,
            lines_fetched=lines_fetched,
            lines_inserted=0,
            lines_updated=0,
            lines_skipped=0,
            dry_run=True,
        )

    imported_at = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        payout_stats = import_shopify_payments_upsert(conn, payout_rows, imported_at)
        line_stats = import_shopify_payout_transactions_upsert(conn, line_rows, imported_at)
        conn.commit()
    finally:
        conn.close()

    return ShopifyPaymentsSyncSummary(
        pages=pages,
        fetched=fetched,
        inserted=payout_stats.inserted,
        updated=payout_stats.updated,
        skipped=payout_stats.skipped,
        lines_fetched=lines_fetched,
        lines_inserted=line_stats.inserted,
        lines_updated=line_stats.updated,
        lines_skipped=line_stats.skipped,
        dry_run=False,
    )
