from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.database import (
    DedupeStats,
    clear_shopify_tables,
    clear_tiktok_payments,
    ensure_import_meta_columns,
    ensure_tiktok_stub_tables,
    enrich_shopify_orders_from_export,
    import_shopify_deduped,
    import_shopify_line_items_deduped,
    import_tiktok_deduped,
    quote_ident,
)
from tiktok_shopify_reconcile.shopify import (
    load_shopify_export,
    merge_shopify_line_item_frames,
    merge_shopify_order_frames,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view
from tiktok_shopify_reconcile.tiktok import load_tiktok_income


@dataclass
class ImportResult:
    shopify: DedupeStats
    shopify_lines: DedupeStats
    tiktok_orders: DedupeStats
    tiktok_payments: DedupeStats
    shopify_enriched: int
    db_path: Path
    imported_at: str


def _require_shopify_schema(conn: sqlite3.Connection) -> None:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
    )
    if cur.fetchone() is None:
        return
    cur = conn.execute("PRAGMA table_info(shopify_orders)")
    cols = {row[1] for row in cur.fetchall()}
    if "imported_at" not in cols:
        raise RuntimeError(
            'Table "shopify_orders" exists without "imported_at" (older schema). '
            "Backup if needed, delete the database or drop the table, then import again."
        )


def _require_tiktok_row_hash_schema(conn: sqlite3.Connection, table: str) -> None:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    )
    if cur.fetchone() is None:
        return
    cur = conn.execute(f"PRAGMA table_info({quote_ident(table)})")
    cols = {row[1] for row in cur.fetchall()}
    if "row_hash" not in cols:
        raise RuntimeError(
            f'Table {table!r} exists without column "row_hash" (schema from an older version). '
            "Backup if needed, delete the database file or drop the table, then import again."
        )


def run_import(
    *,
    shopify_csv: Path | Sequence[Path] | None = None,
    tiktok_xlsx: Path | None = None,
    db_path: Path,
    order_details_sheet: str | None = None,
    payments_sheet: str | None = None,
    payments_date_column: str | None = None,
    payments_amount_column: str | None = None,
    payments_order_id_column: str | None = None,
    replace_tiktok_payments: bool = False,
    shopify_order_year: int | None = None,
) -> ImportResult:
    if shopify_csv is None:
        paths: list[Path] = []
    elif isinstance(shopify_csv, Path):
        paths = [shopify_csv]
    else:
        paths = [Path(p) for p in shopify_csv]
    enrich_n = 0
    if not paths and tiktok_xlsx is None:
        raise ValueError(
            "Serve almeno un export Shopify (--shopify) o un file TikTok (--tiktok)."
        )
    if replace_tiktok_payments and tiktok_xlsx is None:
        raise ValueError("replace_tiktok_payments richiede un file TikTok (--tiktok).")

    order_parts: list[pd.DataFrame] = []
    line_parts: list[pd.DataFrame] = []
    for p in paths:
        o, li = load_shopify_export(p, order_year=shopify_order_year)
        order_parts.append(o)
        line_parts.append(li)
    shopify_df = merge_shopify_order_frames(order_parts)
    shopify_lines_df = merge_shopify_line_item_frames(line_parts)
    if tiktok_xlsx is not None:
        (
            tiktok_orders,
            tiktok_payments,
            sheet_o,
            sheet_p,
            oid_o,
            oid_p,
            pay_date_src,
            pay_amt_src,
        ) = load_tiktok_income(
            tiktok_xlsx,
            order_details_sheet=order_details_sheet,
            payments_sheet=payments_sheet,
            payments_date_column=payments_date_column,
            payments_amount_column=payments_amount_column,
            payments_order_id_column=payments_order_id_column,
        )
    else:
        tiktok_orders = pd.DataFrame()
        tiktok_payments = pd.DataFrame()
        sheet_o = sheet_p = oid_o = oid_p = pay_date_src = pay_amt_src = None

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        _require_shopify_schema(conn)
        if tiktok_xlsx is not None:
            _require_tiktok_row_hash_schema(conn, "tiktok_order_details")
            _require_tiktok_row_hash_schema(conn, "tiktok_payments")
            if replace_tiktok_payments:
                clear_tiktok_payments(conn)
        else:
            ensure_tiktok_stub_tables(conn)

        imported_at = datetime.now(timezone.utc).isoformat()

        shopify_stats = import_shopify_deduped(conn, shopify_df, imported_at)
        enrich_n = enrich_shopify_orders_from_export(conn, shopify_df)
        shopify_lines_stats = import_shopify_line_items_deduped(
            conn, shopify_lines_df, imported_at
        )
        tiktok_o_stats = import_tiktok_deduped(conn, "tiktok_order_details", tiktok_orders, imported_at)
        tiktok_p_stats = import_tiktok_deduped(conn, "tiktok_payments", tiktok_payments, imported_at)

        shopify_paths_str = ";".join(str(p.resolve()) for p in paths)
        tiktok_path_meta = str(tiktok_xlsx.resolve()) if tiktok_xlsx is not None else ""
        meta = pd.DataFrame(
            [
                {
                    "imported_at": imported_at,
                    "shopify_csv": shopify_paths_str,
                    "tiktok_xlsx": tiktok_path_meta,
                    "tiktok_order_details_sheet": sheet_o,
                    "tiktok_payments_sheet": sheet_p,
                    "tiktok_order_id_column_orders": oid_o,
                    "tiktok_order_id_column_payments": oid_p,
                    "tiktok_payment_date_column_guess": pay_date_src,
                    "tiktok_payment_amount_column_guess": pay_amt_src,
                    "shopify_inserted": shopify_stats.inserted,
                    "shopify_skipped": shopify_stats.skipped,
                    "shopify_line_items_inserted": shopify_lines_stats.inserted,
                    "shopify_line_items_skipped": shopify_lines_stats.skipped,
                    "tiktok_orders_inserted": tiktok_o_stats.inserted,
                    "tiktok_orders_skipped": tiktok_o_stats.skipped,
                    "tiktok_payments_inserted": tiktok_p_stats.inserted,
                    "tiktok_payments_skipped": tiktok_p_stats.skipped,
                }
            ]
        )
        ensure_import_meta_columns(
            conn,
            list(meta.columns),
        )
        meta.to_sql("import_meta", conn, if_exists="append", index=False)

        _build_reconciliation_view(conn)
        rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    return ImportResult(
        shopify=shopify_stats,
        shopify_lines=shopify_lines_stats,
        tiktok_orders=tiktok_o_stats,
        tiktok_payments=tiktok_p_stats,
        shopify_enriched=enrich_n,
        db_path=db_path,
        imported_at=imported_at,
    )


def clear_shopify_data(db_path: Path) -> tuple[int, int]:
    """
    Elimina tutte le righe da shopify_orders e shopify_order_line_items,
    poi ricostruisce le viste di riconciliazione.
    Restituisce (righe articolo eliminate, ordini eliminati).
    """
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        n_lines, n_orders = clear_shopify_tables(conn)
        _build_reconciliation_view(conn)
        rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()
    return (n_lines, n_orders)


def clear_tiktok_payments_data(db_path: Path) -> int:
    """
    Svuota ``tiktok_payments`` e ricostruisce le viste di riconciliazione.
    Restituisce il numero di righe eliminate.
    """
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        n = clear_tiktok_payments(conn)
        _build_reconciliation_view(conn)
        rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()
    return n


def _tiktok_payments_columns(conn: sqlite3.Connection) -> set[str]:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_payments'",
    )
    if not cur.fetchone():
        return set()
    return {row[1] for row in conn.execute("PRAGMA table_info(tiktok_payments)").fetchall()}


def _build_reconciliation_view(conn: sqlite3.Connection) -> None:
    cols = _tiktok_payments_columns(conn)
    if (
        not cols
        or "tiktok_order_id" not in cols
        or "recon_payment_date" not in cols
        or "recon_payment_amount" not in cols
    ):
        pay_cte = """
        pay AS (
          SELECT CAST(NULL AS TEXT) AS tiktok_order_id,
                 CAST(NULL AS TEXT) AS tiktok_principal_payment_date,
                 CAST(NULL AS REAL) AS tiktok_principal_payment_amount
          WHERE 0
        )"""
    else:
        pay_cte = """
        pay_ranked AS (
          SELECT
            tiktok_order_id,
            TRIM(CAST(recon_payment_date AS TEXT)) AS rdate,
            CASE
              WHEN recon_payment_amount IS NULL
                OR TRIM(CAST(recon_payment_amount AS TEXT)) = ''
              THEN NULL
              ELSE CAST(recon_payment_amount AS REAL)
            END AS ramt,
            ROW_NUMBER() OVER (
              PARTITION BY tiktok_order_id
              ORDER BY
                (CASE
                  WHEN recon_payment_amount IS NULL
                    OR TRIM(CAST(recon_payment_amount AS TEXT)) = ''
                  THEN NULL
                  ELSE CAST(recon_payment_amount AS REAL)
                END) DESC,
                TRIM(CAST(recon_payment_date AS TEXT)) DESC
            ) AS rn
          FROM tiktok_payments
          WHERE tiktok_order_id IS NOT NULL
            AND TRIM(CAST(tiktok_order_id AS TEXT)) != ''
        ),
        pay AS (
          SELECT
            tiktok_order_id,
            rdate AS tiktok_principal_payment_date,
            ramt AS tiktok_principal_payment_amount
          FROM pay_ranked
          WHERE rn = 1
        )"""

    sql = f"""
        DROP VIEW IF EXISTS reconciliation_orders;
        CREATE VIEW reconciliation_orders AS
        WITH {pay_cte}
        SELECT
          s.shopify_order_id,
          s.order_name AS shopify_order_name,
          s.total_sales AS shopify_total_sales,
          s.order_date AS order_date,
          s.tiktok_order_id AS shopify_tiktok_tag_id,
          pay.tiktok_principal_payment_date,
          pay.tiktok_principal_payment_amount,
          CASE
            WHEN s.tiktok_order_id IS NULL THEN 'shopify_missing_tiktok_tag'
            WHEN EXISTS (
              SELECT 1 FROM tiktok_order_details t
              WHERE t.tiktok_order_id = s.tiktok_order_id
            ) OR EXISTS (
              SELECT 1 FROM tiktok_payments p
              WHERE p.tiktok_order_id = s.tiktok_order_id
                AND p.tiktok_order_id IS NOT NULL
                AND TRIM(CAST(p.tiktok_order_id AS TEXT)) != ''
            ) THEN 'matched'
            ELSE 'tiktok_order_not_found'
          END AS match_status
        FROM shopify_orders s
        LEFT JOIN pay ON pay.tiktok_order_id = s.tiktok_order_id;
        """
    conn.executescript(sql)


def reconciliation_summary(db_path: Path) -> pd.DataFrame:
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if cur.fetchone() is None:
            return pd.DataFrame(columns=["match_status", "n", "shopify_sales_sum"])
        df = pd.read_sql(
            """
            SELECT match_status, COUNT(*) AS n, SUM(shopify_total_sales) AS shopify_sales_sum
            FROM reconciliation_orders
            GROUP BY match_status
            ORDER BY n DESC
            """,
            conn,
        )
    finally:
        conn.close()
    return df


def _count_where(conn: sqlite3.Connection, table: str, where: str, params: tuple) -> int:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (table,),
    )
    if cur.fetchone() is None:
        return 0
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM {quote_ident(table)} WHERE {where}",
            params,
        ).fetchone()[0]
    )


_TIKTOK_ORDER_DATE_CANDIDATES: tuple[str, ...] = (
    "recon_order_date",
    "order_date",
    "order_created_date",
    "order_delivery_date",
    "statement_date",
    "created_time",
)

_TIKTOK_PAYMENT_DATE_CANDIDATES: tuple[str, ...] = (
    "recon_payment_date",
    "paid_time",
    "created_time",
    "payment_initiation_date",
)


def _pick_date_column_with_data(
    conn: sqlite3.Connection,
    table: str,
    candidates: tuple[str, ...],
) -> str | None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({quote_ident(table)})").fetchall()}
    t = quote_ident(table)
    for col in candidates:
        if col not in cols:
            continue
        q = quote_ident(col)
        cur = conn.execute(
            f"SELECT 1 FROM {t} "
            f"WHERE {q} IS NOT NULL AND TRIM(CAST({q} AS TEXT)) != '' LIMIT 1"
        )
        if cur.fetchone():
            return col
    return None


def _sql_normalized_date_expr(col: str) -> str:
    q = quote_ident(col)
    return (
        f"substr(REPLACE(REPLACE(COALESCE(CAST({q} AS TEXT), ''), '/', '-'), '.', '-'), 1, 10)"
    )


def _count_table_for_year(
    conn: sqlite3.Connection,
    table: str,
    candidates: tuple[str, ...],
    from_d: str,
    to_d: str,
) -> int:
    date_col = _pick_date_column_with_data(conn, table, candidates)
    if date_col is None:
        return _count_where(conn, table, "1=1", ())
    expr = _sql_normalized_date_expr(date_col)
    return _count_where(conn, table, f"{expr} >= ? AND {expr} <= ?", (from_d, to_d))


def table_counts_for_year(db_path: Path, year: int) -> dict[str, int]:
    """Conteggi righe con data nell'anno di lavoro (per dashboard)."""
    from_d, to_d = f"{year:04d}-01-01", f"{year:04d}-12-31"
    conn = sqlite3.connect(db_path)
    out: dict[str, int] = {}
    try:
        date_expr = (
            "COALESCE(NULLIF(TRIM(order_date), ''), NULLIF(TRIM(paid_at), ''), "
            "NULLIF(TRIM(order_created_at), ''))"
        )
        specs: list[tuple[str, str, tuple | None, tuple[str, ...] | None]] = [
            (
                "shopify_orders",
                f"substr({date_expr}, 1, 10) >= ? AND substr({date_expr}, 1, 10) <= ?",
                (from_d, to_d),
                None,
            ),
            ("tiktok_order_details", "", None, _TIKTOK_ORDER_DATE_CANDIDATES),
            ("tiktok_payments", "", None, _TIKTOK_PAYMENT_DATE_CANDIDATES),
            (
                "shopify_payments",
                "substr(COALESCE(recon_payout_date, ''), 1, 10) >= ? "
                "AND substr(COALESCE(recon_payout_date, ''), 1, 10) <= ?",
                (from_d, to_d),
                None,
            ),
            (
                "bank_transactions",
                "substr(booking_date, 1, 10) >= ? AND substr(booking_date, 1, 10) <= ?",
                (from_d, to_d),
                None,
            ),
            (
                "paypal_transactions",
                "substr(booking_date, 1, 10) >= ? AND substr(booking_date, 1, 10) <= ?",
                (from_d, to_d),
                None,
            ),
            (
                "credit_card_transactions",
                "substr(COALESCE(booking_date, operation_date), 1, 10) >= ? "
                "AND substr(COALESCE(booking_date, operation_date), 1, 10) <= ?",
                (from_d, to_d),
                None,
            ),
            (
                "klarna_settlements",
                "substr(payout_date, 1, 10) >= ? AND substr(payout_date, 1, 10) <= ?",
                (from_d, to_d),
                None,
            ),
            ("receipts", "regiva_year = ?", (year,), None),
            (
                "goodbarber_orders",
                "substr(order_date, 1, 10) >= ? AND substr(order_date, 1, 10) <= ?",
                (from_d, to_d),
                None,
            ),
        ]
        for table, where, params, date_candidates in specs:
            try:
                if date_candidates is not None:
                    out[table] = _count_table_for_year(
                        conn, table, date_candidates, from_d, to_d
                    )
                else:
                    out[table] = _count_where(conn, table, where, params or ())
            except Exception:
                out[table] = 0
    finally:
        conn.close()
    return out


def table_counts(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(db_path)
    out: dict[str, int] = {}
    try:
        for t in (
            "shopify_orders",
            "shopify_order_line_items",
            "tiktok_order_details",
            "tiktok_payments",
            "shopify_payments",
            "shopify_payout_transactions",
            "bank_transactions",
            "paypal_transactions",
            "credit_card_transactions",
            "klarna_settlements",
            "klarna_orders",
            "receipts",
            "reconciliation_matches",
            "goodbarber_orders",
        ):
            cur = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
                (t,),
            )
            if cur.fetchone() is None:
                out[t] = 0
                continue
            out[t] = conn.execute(f"SELECT COUNT(*) FROM {quote_ident(t)}").fetchone()[0]
    finally:
        conn.close()
    return out


# Colonne tecniche nascoste nella UI /browse (restano nel DB).
BROWSE_OMIT_COLUMNS: frozenset[str] = frozenset(
    {"row_hash", "source_pdf", "imported_at"}
)


def fetch_table_page(
    db_path: Path,
    table: str,
    *,
    limit: int = 50,
    offset: int = 0,
    omit_columns: frozenset[str] | None = None,
) -> tuple[list[str], list[tuple]]:
    allowed = {
        "shopify_orders",
        "shopify_order_line_items",
        "tiktok_order_details",
        "tiktok_payments",
        "shopify_payments",
        "reconciliation_orders",
        "reconciliation_detail",
        "bank_transactions",
        "paypal_transactions",
        "receipts",
        "reconciliation_matches",
    }
    if table not in allowed:
        raise ValueError("Invalid table")
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(f"SELECT * FROM {quote_ident(table)} LIMIT ? OFFSET ?", (limit, offset))
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
        if omit_columns:
            keep = [i for i, c in enumerate(cols) if c not in omit_columns]
            cols = [cols[i] for i in keep]
            rows = [tuple(row[i] for i in keep) for row in rows]
    finally:
        conn.close()
    return cols, rows
