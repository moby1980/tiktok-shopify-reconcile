"""Numerazione REGIVA annuale: sequenza contabile + rango cronologico ordini."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from tiktok_shopify_reconcile.receipt_build import order_year_and_iso
from tiktok_shopify_reconcile.shopify_order_incasso import (
    shopify_order_eligible_for_receipt_sql,
)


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
        FROM shopify_orders o
        WHERE substr({date_expr}, 1, 4) = ?
          AND {date_expr} IS NOT NULL
          AND TRIM({date_expr}) != ''
          AND {shopify_order_eligible_for_receipt_sql("o")}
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


def max_regiva_number_in_receipts(conn: sqlite3.Connection, year: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(MAX(regiva_number), 0)
        FROM receipts WHERE regiva_year = ?
        """,
        (year,),
    ).fetchone()
    return int(row[0]) if row else 0


def get_regiva_sequence_last(conn: sqlite3.Connection, year: int) -> int | None:
    row = conn.execute(
        "SELECT last_number FROM regiva_sequence WHERE year = ?",
        (year,),
    ).fetchone()
    return int(row[0]) if row else None


def peek_next_regiva_number(conn: sqlite3.Connection, year: int) -> int:
    """Prossimo numero che verrebbe allocato (senza incrementare)."""
    last = get_regiva_sequence_last(conn, year)
    if last is None:
        last = max_regiva_number_in_receipts(conn, year)
    return last + 1


@dataclass
class RegivaSequenceStatus:
    year: int
    sequence_last: int | None
    next_number: int
    receipts_max: int
    receipts_count: int
    receipts_at_or_above_next: int


def inspect_regiva_sequence(conn: sqlite3.Connection, year: int) -> RegivaSequenceStatus:
    receipts_max = max_regiva_number_in_receipts(conn, year)
    row = conn.execute(
        "SELECT COUNT(*) FROM receipts WHERE regiva_year = ?",
        (year,),
    ).fetchone()
    receipts_count = int(row[0]) if row else 0
    sequence_last = get_regiva_sequence_last(conn, year)
    next_number = peek_next_regiva_number(conn, year)
    row2 = conn.execute(
        """
        SELECT COUNT(*) FROM receipts
        WHERE regiva_year = ? AND regiva_number >= ?
        """,
        (year, next_number),
    ).fetchone()
    at_or_above = int(row2[0]) if row2 else 0
    return RegivaSequenceStatus(
        year=year,
        sequence_last=sequence_last,
        next_number=next_number,
        receipts_max=receipts_max,
        receipts_count=receipts_count,
        receipts_at_or_above_next=at_or_above,
    )


def set_regiva_sequence(
    conn: sqlite3.Connection,
    year: int,
    next_number: int,
) -> list[str]:
    """
    Imposta la sequenza contabile: il prossimo ``allocate_regiva_number`` restituirà
    ``next_number`` (salva ``last_number = next_number - 1``).
    """
    if next_number < 1:
        raise ValueError(f"next_number deve essere >= 1, ricevuto {next_number}")
    last = next_number - 1
    warnings: list[str] = []
    row = conn.execute(
        """
        SELECT COUNT(*), MAX(regiva_number)
        FROM receipts
        WHERE regiva_year = ? AND regiva_number >= ?
        """,
        (year, next_number),
    ).fetchone()
    count_at_or_above = int(row[0]) if row else 0
    max_at_or_above = int(row[1]) if row and row[1] is not None else None
    if count_at_or_above > 0:
        max_part = f" (max {max_at_or_above})" if max_at_or_above is not None else ""
        warnings.append(
            f"Attenzione: esistono già {count_at_or_above} ricevute "
            f"con numero >= {next_number}{max_part}. "
            "La prossima generazione potrebbe fallire per vincolo UNIQUE "
            "se il numero è già occupato."
        )
    conn.execute(
        "INSERT INTO regiva_sequence (year, last_number) VALUES (?, ?) "
        "ON CONFLICT(year) DO UPDATE SET last_number = excluded.last_number",
        (year, last),
    )
    return warnings


def ensure_regiva_sequence_initialized(conn: sqlite3.Connection, year: int) -> int:
    """Crea la riga sequenza se manca, partendo dal max già presente in receipts."""
    last = get_regiva_sequence_last(conn, year)
    if last is not None:
        return last
    last = max_regiva_number_in_receipts(conn, year)
    conn.execute(
        "INSERT INTO regiva_sequence (year, last_number) VALUES (?, ?)",
        (year, last),
    )
    return last


def allocate_regiva_number(conn: sqlite3.Connection, year: int) -> int:
    """Alloca il prossimo progressivo REGIVA dall'anno (sequenza contabile)."""
    ensure_regiva_sequence_initialized(conn, year)
    conn.execute(
        """
        UPDATE regiva_sequence
        SET last_number = last_number + 1
        WHERE year = ?
        """,
        (year,),
    )
    row = conn.execute(
        "SELECT last_number FROM regiva_sequence WHERE year = ?",
        (year,),
    ).fetchone()
    if not row:
        raise RuntimeError(f"regiva_sequence mancante per l'anno {year}")
    return int(row[0])


def align_regiva_sequence_to_receipts(conn: sqlite3.Connection, year: int) -> bool:
    """
    Se la sequenza punta oltre l'ultima ricevuta emessa e non ci sono ricevute nel gap,
    riallinea al prossimo numero libero (``max(receipts) + 1``).

    Copre purge parziale / eliminazione batch: evita che ``allocate_regiva_number``
    riparta da un contatore obsoleto (es. 469 invece di 399).
    """
    receipts_max = max_regiva_number_in_receipts(conn, year)
    next_from_receipts = receipts_max + 1
    current_next = peek_next_regiva_number(conn, year)
    if current_next <= next_from_receipts:
        return False
    row = conn.execute(
        """
        SELECT COUNT(*) FROM receipts
        WHERE regiva_year = ? AND regiva_number > ?
        """,
        (year, receipts_max),
    ).fetchone()
    gap_count = int(row[0]) if row else 0
    if gap_count > 0:
        return False
    set_regiva_sequence(conn, year, next_from_receipts)
    return True


def update_regiva_sequence_year(conn: sqlite3.Connection, year: int) -> int:
    """Allinea ``regiva_sequence.last_number`` al max tra sequenza e ricevute esistenti."""
    receipts_max = max_regiva_number_in_receipts(conn, year)
    seq_last = get_regiva_sequence_last(conn, year)
    last = max(receipts_max, seq_last if seq_last is not None else 0)
    conn.execute(
        "INSERT INTO regiva_sequence (year, last_number) VALUES (?, ?) "
        "ON CONFLICT(year) DO UPDATE SET last_number = excluded.last_number",
        (year, last),
    )
    return last


def count_orders_in_year(conn: sqlite3.Connection, year: int) -> int:
    return len(list_orders_ranked_for_year(conn, year))
