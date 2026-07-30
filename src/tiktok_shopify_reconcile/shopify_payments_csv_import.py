"""Import export CSV Shopify Payments (payout + transazioni) — es. Vanille Shop."""

from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.database import (
    import_shopify_payments_upsert,
    import_shopify_payout_transactions_upsert,
)
from tiktok_shopify_reconcile.hashutil import stable_row_hash


@dataclass
class ShopifyPaymentsCsvImportSummary:
    payouts_seen: int = 0
    payouts_inserted: int = 0
    payouts_updated: int = 0
    payouts_skipped: int = 0
    lines_seen: int = 0
    lines_inserted: int = 0
    lines_updated: int = 0
    lines_skipped: int = 0
    errors: list[str] = field(default_factory=list)


def _float_val(value: object) -> float | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def _iso_date(value: object) -> str | None:
    s = str(value or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _normalize_status(value: object) -> str | None:
    s = str(value or "").strip().upper()
    return s if s else None


def _checkout_id(value: object) -> str | None:
    s = str(value or "").strip().lstrip("#")
    return s if s else None


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _require_columns(row: dict[str, str], required: set[str], label: str) -> None:
    missing = required - set(row.keys())
    if missing:
        raise ValueError(f"{label}: colonne mancanti: {', '.join(sorted(missing))}")


def parse_shopify_payouts_export_csv(path: Path) -> list[dict[str, object]]:
    """Export riepilogo payout (Payout Date, Total, Bank Reference, …)."""
    raw = _read_csv_rows(path)
    if not raw:
        return []
    _require_columns(
        raw[0],
        {"Payout Date", "Status", "Total", "Currency"},
        path.name,
    )
    out: list[dict[str, object]] = []
    for row in raw:
        payout_date = _iso_date(row.get("Payout Date"))
        total = _float_val(row.get("Total"))
        if not payout_date or total is None:
            continue
        charges = _float_val(row.get("Charges"))
        out.append(
            {
                "payout_date": payout_date,
                "status": _normalize_status(row.get("Status")),
                "total": round(total, 2),
                "currency": str(row.get("Currency") or "").strip() or None,
                "charges": charges,
                "fees": _float_val(row.get("Fees")),
                "bank_reference": str(row.get("Bank Reference") or "").strip() or None,
            }
        )
    return out


def parse_shopify_payment_transactions_export_csv(path: Path) -> list[dict[str, object]]:
    """Export transazioni (Order, Payout ID, Checkout, Amount, Fee, Net, …)."""
    raw = _read_csv_rows(path)
    if not raw:
        return []
    _require_columns(
        raw[0],
        {
            "Transaction Date",
            "Type",
            "Order",
            "Payout Date",
            "Payout ID",
            "Amount",
            "Fee",
            "Net",
            "Checkout",
            "Currency",
        },
        path.name,
    )
    out: list[dict[str, object]] = []
    for row in raw:
        pid = str(row.get("Payout ID") or "").strip()
        checkout = _checkout_id(row.get("Checkout"))
        if not pid or not checkout:
            continue
        tx_type = str(row.get("Type") or "").strip().lower() or None
        out.append(
            {
                "transaction_date": str(row.get("Transaction Date") or "").strip() or None,
                "transaction_type": tx_type,
                "order_name": str(row.get("Order") or "").strip() or None,
                "payout_status": _normalize_status(row.get("Payout Status")),
                "payout_date": _iso_date(row.get("Payout Date")),
                "shopify_payout_id": pid,
                "amount": _float_val(row.get("Amount")),
                "fee_amount": _float_val(row.get("Fee")),
                "net_amount": _float_val(row.get("Net")),
                "checkout_id": checkout,
                "currency": str(row.get("Currency") or "").strip() or None,
                "payment_method": str(row.get("Payment Method Name") or "").strip() or None,
            }
        )
    return out


def _balance_transaction_id(tx: dict[str, object], seen: set[str]) -> str:
    base = str(tx["checkout_id"])
    tx_type = str(tx.get("transaction_type") or "tx")
    bt_id = base
    if bt_id in seen:
        bt_id = f"{base}:{tx_type}"
    if bt_id in seen:
        bt_id = f"{base}:{tx_type}:{tx.get('transaction_date')}"
    seen.add(bt_id)
    return bt_id


def build_shopify_payments_import_rows(
    *,
    payout_summaries: list[dict[str, object]],
    transactions: list[dict[str, object]],
    export_source: str | None,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Unisce riepilogo payout e transazioni in righe DB ``shopify_payments`` / ``shopify_payout_transactions``."""
    by_pid: dict[str, dict[str, object]] = {}
    for tx in transactions:
        pid = str(tx["shopify_payout_id"])
        bucket = by_pid.setdefault(
            pid,
            {
                "shopify_payout_id": pid,
                "net_sum": 0.0,
                "gross_sum": 0.0,
                "payout_date": tx.get("payout_date"),
                "status": tx.get("payout_status"),
                "currency": tx.get("currency"),
            },
        )
        bucket["net_sum"] = round(float(bucket["net_sum"]) + float(tx.get("net_amount") or 0), 2)
        bucket["gross_sum"] = round(float(bucket["gross_sum"]) + float(tx.get("amount") or 0), 2)
        if tx.get("payout_date"):
            bucket["payout_date"] = tx["payout_date"]
        if tx.get("payout_status"):
            bucket["status"] = tx["payout_status"]

    summary_index: dict[tuple[str, float], dict[str, object]] = {}
    for summary in payout_summaries:
        key = (str(summary["payout_date"]), float(summary["total"]))
        summary_index[key] = summary

    payout_rows: list[dict[str, object]] = []
    for pid, agg in by_pid.items():
        payout_date = str(agg.get("payout_date") or "")
        net_sum = float(agg["net_sum"])
        summary = summary_index.get((payout_date, round(net_sum, 2)))
        if summary is None:
            for (d, total), cand in summary_index.items():
                if d == payout_date and abs(total - net_sum) < 0.02:
                    summary = cand
                    break
        net_amount = float(summary["total"]) if summary else net_sum
        gross_amount = (
            float(summary["charges"])
            if summary and summary.get("charges") is not None
            else float(agg["gross_sum"])
        )
        status = str(
            (summary.get("status") if summary else None)
            or agg.get("status")
            or "PAID"
        ).upper()
        issued_at = f"{payout_date}T00:00:00Z" if payout_date else None
        row: dict[str, object] = {
            "shopify_payout_id": pid,
            "issued_at": issued_at,
            "status": status,
            "transaction_type": "DEPOSIT" if net_amount >= 0 else "WITHDRAWAL",
            "net_amount": net_amount,
            "gross_amount": gross_amount,
            "currency": agg.get("currency") or (summary.get("currency") if summary else None),
            "recon_payout_date": payout_date or None,
            "recon_payout_amount": net_amount,
            "export_source": export_source,
        }
        row["row_hash"] = stable_row_hash(
            pd.Series(row),
            exclude=frozenset({"row_hash"}),
        )
        payout_rows.append(row)

    seen_bt: set[str] = set()
    line_rows: list[dict[str, object]] = []
    for tx in transactions:
        bt_id = _balance_transaction_id(tx, seen_bt)
        line: dict[str, object] = {
            "balance_transaction_id": bt_id,
            "shopify_payout_id": tx["shopify_payout_id"],
            "source_order_transaction_id": tx["checkout_id"],
            "shopify_order_id": None,
            "order_name": tx.get("order_name"),
            "transaction_type": str(tx.get("transaction_type") or "").upper() or None,
            "source_type": tx.get("transaction_type"),
            "source_id": tx.get("checkout_id"),
            "amount": tx.get("amount"),
            "fee_amount": tx.get("fee_amount"),
            "net_amount": tx.get("net_amount"),
            "currency": tx.get("currency"),
            "transaction_date": tx.get("transaction_date"),
            "adjustment_reason": None,
            "export_source": export_source,
        }
        line["row_hash"] = stable_row_hash(
            pd.Series(line),
            exclude=frozenset({"row_hash"}),
        )
        line_rows.append(line)

    return payout_rows, line_rows


def import_shopify_payments_csv_exports(
    db_path: Path,
    *,
    transactions_csv: Path,
    payouts_csv: Path | None = None,
    export_source: str = "VS",
) -> ShopifyPaymentsCsvImportSummary:
    """Importa coppia CSV Shopify Payments (transazioni obbligatorie, riepilogo payout opzionale)."""
    summary = ShopifyPaymentsCsvImportSummary()
    txs = parse_shopify_payment_transactions_export_csv(transactions_csv)
    summary.lines_seen = len(txs)
    if not txs:
        summary.errors.append("Nessuna transazione nel CSV.")
        return summary

    payout_summaries: list[dict[str, object]] = []
    if payouts_csv is not None and payouts_csv.is_file():
        payout_summaries = parse_shopify_payouts_export_csv(payouts_csv)
        summary.payouts_seen = len(payout_summaries)

    payout_rows, line_rows = build_shopify_payments_import_rows(
        payout_summaries=payout_summaries,
        transactions=txs,
        export_source=export_source.strip() or None,
    )
    if not payout_rows:
        summary.errors.append("Impossibile costruire payout dalle transazioni.")
        return summary

    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        ps = import_shopify_payments_upsert(conn, payout_rows, imported_at)
        summary.payouts_inserted = ps.inserted
        summary.payouts_updated = ps.updated
        summary.payouts_skipped = ps.skipped
        ls = import_shopify_payout_transactions_upsert(conn, line_rows, imported_at)
        summary.lines_inserted = ls.inserted
        summary.lines_updated = ls.updated
        summary.lines_skipped = ls.skipped
        conn.commit()
    finally:
        conn.close()
    return summary
