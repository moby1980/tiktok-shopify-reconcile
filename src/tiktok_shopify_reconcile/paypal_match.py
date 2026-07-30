from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


@dataclass
class PayPalMatchSummary:
    matched: int
    ambiguous: int
    skipped_no_paypal_credit: int
    skipped_no_order_same_day_amount: int
    paypal_credits_total: int
    paypal_orders_pool: int
    matched_by_invoice: int
    updated_rows: int


def _iso_date(val: object) -> str | None:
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


def _max_gap_for_amount(base: float, max_commission_gap: float | None) -> float:
    if max_commission_gap is not None:
        return max_commission_gap
    return max(5.0, 0.20 * base)


def _amount_matches(
    order_amount: float,
    paypal_credit: float,
    *,
    amount_tolerance: float,
    max_commission_gap: float | None,
) -> bool:
    max_gap = _max_gap_for_amount(order_amount, max_commission_gap)
    diff = order_amount - paypal_credit
    if abs(diff) <= amount_tolerance:
        return True
    if 0 < diff <= max_gap:
        return True
    return False


def _select_orders_for_paypal_credit(
    orders: list[dict[str, object]],
    paypal_credit: float,
    *,
    amount_tolerance: float,
    max_commission_gap: float | None,
) -> list[int]:
    """
    Sceglie gli ordini compatibili con un credit PayPal.

    Se c'è un match esatto (entro tolleranza), restituisce solo quelli;
    altrimenti quelli con differenza plausibile da commissione PayPal.
    """
    exact: list[int] = []
    commission: list[int] = []
    for o in orders:
        try:
            amt = float(o["amount"])
        except (TypeError, ValueError, KeyError):
            continue
        oid = int(o["shopify_order_id"])
        diff = amt - paypal_credit
        if abs(diff) <= amount_tolerance:
            exact.append(oid)
        elif _amount_matches(
            amt,
            paypal_credit,
            amount_tolerance=amount_tolerance,
            max_commission_gap=max_commission_gap,
        ):
            commission.append(oid)
    if exact:
        return exact
    return commission


def _is_auto_generated_reconcile_ref(ref: object) -> bool:
    s = str(ref).strip() if ref is not None else ""
    if not s:
        return True
    parts = [p.strip() for p in s.split("|") if p.strip()]
    if not parts:
        return True
    return all(p.startswith("SH:") and p[3:].isdigit() for p in parts)


def _order_date_sql_expr() -> str:
    return (
        "COALESCE(NULLIF(TRIM(paid_at), ''), NULLIF(TRIM(order_date), ''), "
        "NULLIF(TRIM(order_created_at), ''))"
    )


def _is_paypal_order(payment_method: object) -> bool:
    return "paypal" in str(payment_method or "").lower()


def _normalize_invoice(val: object) -> str | None:
    s = str(val or "").strip()
    if not s:
        return None
    if s.startswith("#"):
        return s
    if s.isdigit():
        return f"#{s}"
    return s


def _order_refs_from_paypal_row(
    invoice_id: object,
    custom_field: object,
    description: object,
) -> list[str]:
    """Riferimenti ordine Shopify (#NNNN) da campi PayPal e descrizione (es. T0011 modifica)."""
    seen: set[str] = set()
    out: list[str] = []

    def add(val: object) -> None:
        inv = _normalize_invoice(val)
        if inv and inv not in seen:
            seen.add(inv)
            out.append(inv)

    add(invoice_id)
    add(custom_field)
    for m in re.finditer(r"#(\d+)\b", str(description or "")):
        add(m.group(0))
    return out


def _shopify_order_labels_text(conn: sqlite3.Connection, order_ids: list[int]) -> str | None:
    if not order_ids:
        return None
    labels: list[str] = []
    for oid in order_ids:
        row = conn.execute(
            """
            SELECT COALESCE(order_label, order_name, '#' || shopify_order_id)
            FROM shopify_orders WHERE shopify_order_id = ?
            """,
            (oid,),
        ).fetchone()
        labels.append(str(row[0]) if row else f"#{oid}")
    return "|".join(labels)


def _load_shopify_orders(conn: sqlite3.Connection) -> list[dict[str, object]]:
    ensure_shopify_table(conn)
    date_expr = _order_date_sql_expr()
    rows = conn.execute(
        f"""
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS lbl,
               total_sales,
               payment_method,
               substr({date_expr}, 1, 10) AS odt,
               order_name
        FROM shopify_orders
        WHERE {date_expr} IS NOT NULL
          AND TRIM({date_expr}) != ''
        """
    ).fetchall()
    out: list[dict[str, object]] = []
    for r in rows:
        amt = _float_or_none(r[2])
        odt = _iso_date(r[4])
        if amt is None or not odt:
            continue
        out.append(
            {
                "shopify_order_id": int(r[0]),
                "label": str(r[1] or ""),
                "amount": amt,
                "order_date": odt,
                "order_name": str(r[5] or ""),
                "payment_method": str(r[3] or ""),
            }
        )
    return out


def _load_paypal_orders(
    conn: sqlite3.Connection,
) -> list[dict[str, object]]:
    return [o for o in _load_shopify_orders(conn) if _is_paypal_order(o.get("payment_method"))]


def _orders_by_invoice_index(
    orders: list[dict[str, object]],
) -> dict[str, list[dict[str, object]]]:
    index: dict[str, list[dict[str, object]]] = {}
    for o in orders:
        for key in (_normalize_invoice(o.get("order_name")), _normalize_invoice(o.get("label"))):
            if key:
                index.setdefault(key, []).append(o)
    return index


def run_paypal_order_match(
    db_path: Path,
    *,
    amount_tolerance: float = 0.02,
    max_commission_gap: float | None = None,
) -> PayPalMatchSummary:
    """
    Abbina ordini Shopify (pagati con PayPal) alle righe credit dell'estratto PayPal.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    matched = ambiguous = skipped_no_order = 0
    matched_by_invoice = 0
    updated_rows = 0
    paypal_credits_total = 0
    paypal_orders_pool = 0

    try:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)

        paypal_rows = conn.execute(
            """
            SELECT id, booking_date, credit, invoice_id, custom_field, description,
                   reconcile_ref, is_payout_transfer
            FROM paypal_transactions
            WHERE credit IS NOT NULL AND credit > 0
              AND COALESCE(is_payout_transfer, 0) = 0
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()
        paypal_credits_total = len(paypal_rows)

        all_orders = _load_shopify_orders(conn)
        orders = _load_paypal_orders(conn)
        paypal_orders_pool = len(orders)
        orders_by_date: dict[str, list[dict[str, object]]] = defaultdict(list)
        for o in orders:
            orders_by_date[str(o["order_date"])].append(o)
        orders_by_invoice = _orders_by_invoice_index(all_orders)

        for prow in paypal_rows:
            pid = int(prow["id"])
            piso = _iso_date(prow["booking_date"])
            try:
                pcredit = float(prow["credit"])
            except (TypeError, ValueError):
                continue
            if not piso or pcredit <= 0:
                continue

            hit_orders: list[int] = []
            for inv in _order_refs_from_paypal_row(
                prow["invoice_id"], prow["custom_field"], prow["description"]
            ):
                for o in orders_by_invoice.get(inv, []):
                    if _amount_matches(
                        float(o["amount"]),
                        pcredit,
                        amount_tolerance=amount_tolerance,
                        max_commission_gap=max_commission_gap,
                    ):
                        hit_orders.append(int(o["shopify_order_id"]))
                if hit_orders:
                    matched_by_invoice += 1
                    break

            if not hit_orders:
                pool = orders_by_date.get(piso, [])
                for o in pool:
                    if _amount_matches(
                        float(o["amount"]),
                        pcredit,
                        amount_tolerance=amount_tolerance,
                        max_commission_gap=max_commission_gap,
                    ):
                        hit_orders.append(int(o["shopify_order_id"]))

            if not hit_orders:
                skipped_no_order += 1
                continue

            seen: set[int] = set()
            unique_hits: list[int] = []
            for oid in hit_orders:
                if oid not in seen:
                    seen.add(oid)
                    unique_hits.append(oid)

            if len(unique_hits) > 1:
                ambiguous += 1

            ref_value = "|".join(f"SH:{sid}" for sid in sorted(unique_hits))
            labels_text = _shopify_order_labels_text(conn, unique_hits)
            order_ids_text = "|".join(str(x) for x in sorted(unique_hits))

            existing_ref = str(prow["reconcile_ref"] or "").strip()
            if _is_auto_generated_reconcile_ref(existing_ref):
                conn.execute(
                    """
                    UPDATE paypal_transactions
                    SET reconcile_ref = ?, shopify_order_ids = ?, shopify_order_labels = ?
                    WHERE id = ?
                    """,
                    (ref_value, order_ids_text, labels_text, pid),
                )
            else:
                conn.execute(
                    """
                    UPDATE paypal_transactions
                    SET shopify_order_ids = ?, shopify_order_labels = ?
                    WHERE id = ?
                    """,
                    (order_ids_text, labels_text, pid),
                )
            updated_rows += 1
            matched += 1

            now = datetime.now(timezone.utc).isoformat()
            for sid in unique_hits:
                conn.execute(
                    """
                    INSERT INTO reconciliation_matches (
                      shopify_order_id, paypal_transaction_id, updated_at
                    ) VALUES (?, ?, ?)
                    ON CONFLICT(shopify_order_id) DO UPDATE SET
                      paypal_transaction_id = excluded.paypal_transaction_id,
                      updated_at = excluded.updated_at
                    """,
                    (sid, pid, now),
                )

        curv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if curv.fetchone():
            rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    return PayPalMatchSummary(
        matched=matched,
        ambiguous=ambiguous,
        skipped_no_paypal_credit=0,
        skipped_no_order_same_day_amount=skipped_no_order,
        paypal_credits_total=paypal_credits_total,
        paypal_orders_pool=paypal_orders_pool,
        matched_by_invoice=matched_by_invoice,
        updated_rows=updated_rows,
    )
