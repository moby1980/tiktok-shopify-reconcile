"""Numerazione REGIVA per data ordine (1 = primo ordine cronologico dell'anno)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tiktok_shopify_reconcile.receipt_build import order_year_and_iso


def order_date_sql_expr() -> str:
    return (
        "COALESCE(NULLIF(TRIM(order_date), ''), "
        "NULLIF(TRIM(paid_at), ''), NULLIF(TRIM(order_created_at), ''))"
    )


def list_orders_ranked_for_year(
    conn: sqlite3.Connection,
    year: int,
) -> list[tuple[int, str, str]]:
    """(shopify_order_id, order_date_iso, order_label) ordinati per data ordine."""
    date_expr = order_date_sql_expr()
    rows = conn.execute(
        f"""
        SELECT
          shopify_order_id,
          substr({date_expr}, 1, 10) AS odt,
          COALESCE(order_label, order_name, '#' || shopify_order_id) AS lbl
        FROM shopify_orders
        WHERE substr({date_expr}, 1, 4) = ?
          AND {date_expr} IS NOT NULL
          AND TRIM({date_expr}) != ''
        ORDER BY odt ASC, shopify_order_id ASC
        """,
        (f"{year:04d}",),
    ).fetchall()
    out: list[tuple[int, str, str]] = []
    for oid, odt, lbl in rows:
        if not odt or len(str(odt)) < 10:
            continue
        out.append((int(oid), str(odt)[:10], str(lbl or "")))
    return out


def build_regiva_rank_map(conn: sqlite3.Connection, year: int) -> dict[int, int]:
    """shopify_order_id -> progressivo REGIVA (1 = primo ordine dell'anno)."""
    ranked = list_orders_ranked_for_year(conn, year)
    return {oid: i for i, (oid, _, _) in enumerate(ranked, 1)}


def regiva_number_for_order(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    year: int,
) -> int:
    rank = build_regiva_rank_map(conn, year)
    n = rank.get(shopify_order_id)
    if n is None:
        row = conn.execute(
            f"""
            SELECT order_date, paid_at, order_created_at
            FROM shopify_orders WHERE shopify_order_id = ?
            """,
            (shopify_order_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Ordine Shopify {shopify_order_id} non trovato")
        order_y, _ = order_year_and_iso(row[0], row[1], row[2])
        if order_y != year:
            raise ValueError(
                f"L'ordine {shopify_order_id} è dell'anno {order_y}, non {year}"
            )
        raise ValueError(f"Ordine {shopify_order_id} senza data valida per l'anno {year}")
    return n


def update_regiva_sequence_year(conn: sqlite3.Connection, year: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(MAX(regiva_number), 0)
        FROM receipts WHERE regiva_year = ?
        """,
        (year,),
    ).fetchone()
    last = int(row[0]) if row else 0
    conn.execute(
        "INSERT INTO regiva_sequence (year, last_number) VALUES (?, ?) "
        "ON CONFLICT(year) DO UPDATE SET last_number = excluded.last_number",
        (year, last),
    )
    return last


def count_orders_in_year(conn: sqlite3.Connection, year: int) -> int:
    return len(list_orders_ranked_for_year(conn, year))
