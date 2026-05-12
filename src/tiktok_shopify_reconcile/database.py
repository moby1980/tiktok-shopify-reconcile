from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import pandas as pd

from tiktok_shopify_reconcile.hashutil import stable_row_hash


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


@dataclass
class DedupeStats:
    inserted: int
    skipped: int


def ensure_shopify_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shopify_orders (
          shopify_order_id INTEGER PRIMARY KEY,
          order_name TEXT,
          customer_name TEXT,
          total_sales REAL,
          tags_concat TEXT,
          tiktok_order_id TEXT,
          imported_at TEXT NOT NULL
        );
        """
    )
    _ensure_extra_columns(
        conn,
        "shopify_orders",
        [
            "customer_email",
            "currency",
            "financial_status",
            "fulfillment_status",
            "order_source",
            "export_source",
            "order_label",
            "order_date",
            "order_created_at",
            "paid_at",
            "subtotal",
            "shipping_amount",
            "taxes",
            "discount_code",
            "discount_amount",
            "shipping_method",
            "payment_method",
        ],
        {"shopify_order_id"},
    )


def ensure_shopify_line_items_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shopify_order_line_items (
          row_hash TEXT NOT NULL PRIMARY KEY,
          shopify_order_id INTEGER NOT NULL,
          line_index INTEGER NOT NULL,
          lineitem_quantity TEXT,
          lineitem_name TEXT,
          lineitem_price TEXT,
          lineitem_compare_at_price TEXT,
          lineitem_sku TEXT,
          lineitem_fulfillment_status TEXT,
          vendor TEXT,
          created_at TEXT,
          export_source TEXT,
          imported_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_shopify_line_items_order
        ON shopify_order_line_items(shopify_order_id);
        """
    )


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    cur = conn.execute(f"PRAGMA table_info({quote_ident(table)})")
    return {row[1] for row in cur.fetchall()}


def _ensure_extra_columns(
    conn: sqlite3.Connection, table: str, columns: list[str], exclude: set[str]
) -> None:
    existing = _table_columns(conn, table)
    for c in columns:
        if c in exclude or c in existing:
            continue
        conn.execute(f"ALTER TABLE {quote_ident(table)} ADD COLUMN {quote_ident(c)} TEXT")


def ensure_tiktok_stub_tables(conn: sqlite3.Connection) -> None:
    """
    Crea tabelle TikTok minime se assenti, così le viste che le referenziano
    funzionano dopo un import solo-Shopify (righe ancora vuote).
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tiktok_order_details (
          row_hash TEXT NOT NULL PRIMARY KEY,
          imported_at TEXT NOT NULL,
          tiktok_order_id TEXT
        );
        CREATE TABLE IF NOT EXISTS tiktok_payments (
          row_hash TEXT NOT NULL PRIMARY KEY,
          imported_at TEXT NOT NULL,
          tiktok_order_id TEXT
        );
        """
    )


def clear_shopify_tables(conn: sqlite3.Connection) -> tuple[int, int]:
    """
    Elimina tutte le righe da shopify_order_line_items e shopify_orders.
    Restituisce (righe articolo eliminate, ordini eliminati).
    """
    n_lines = 0
    n_orders = 0
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        ("shopify_order_line_items",),
    )
    if cur.fetchone():
        n_lines = conn.execute(
            f"SELECT COUNT(*) FROM {quote_ident('shopify_order_line_items')}"
        ).fetchone()[0]
        conn.execute(f"DELETE FROM {quote_ident('shopify_order_line_items')}")
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        ("shopify_orders",),
    )
    if cur.fetchone():
        n_orders = conn.execute(
            f"SELECT COUNT(*) FROM {quote_ident('shopify_orders')}"
        ).fetchone()[0]
        conn.execute(f"DELETE FROM {quote_ident('shopify_orders')}")
    return (int(n_lines), int(n_orders))


def clear_tiktok_payments(conn: sqlite3.Connection) -> int:
    """Elimina tutte le righe da ``tiktok_payments``. Restituisce il numero di righe eliminate."""
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        ("tiktok_payments",),
    )
    if not cur.fetchone():
        return 0
    n = int(
        conn.execute(f"SELECT COUNT(*) FROM {quote_ident('tiktok_payments')}").fetchone()[0]
    )
    conn.execute(f"DELETE FROM {quote_ident('tiktok_payments')}")
    return n


def ensure_import_meta_columns(conn: sqlite3.Connection, columns: list[str]) -> None:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_meta'",
    )
    if cur.fetchone() is None:
        return
    _ensure_extra_columns(conn, "import_meta", columns, set())


def ensure_tiktok_like_table(conn: sqlite3.Connection, table: str, df_columns: list[str]) -> None:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    )
    base_cols = ["row_hash", "imported_at"]
    exclude_create = set(base_cols)
    if cur.fetchone() is None:
        parts = [
            f"{quote_ident('row_hash')} TEXT NOT NULL PRIMARY KEY",
            f"{quote_ident('imported_at')} TEXT NOT NULL",
        ]
        for c in df_columns:
            if c in exclude_create:
                continue
            parts.append(f"{quote_ident(c)} TEXT")
        conn.execute(f"CREATE TABLE {quote_ident(table)} ({', '.join(parts)})")
    else:
        _ensure_extra_columns(conn, table, df_columns, exclude_create)


def import_shopify_deduped(conn: sqlite3.Connection, df: pd.DataFrame, imported_at: str) -> DedupeStats:
    ensure_shopify_table(conn)
    if df.empty:
        return DedupeStats(0, 0)
    existing = pd.read_sql("SELECT shopify_order_id FROM shopify_orders", conn)
    have = set(existing["shopify_order_id"].astype(int)) if not existing.empty else set()
    df = df.copy()
    df["imported_at"] = imported_at
    mask = ~df["shopify_order_id"].isin(have)
    new_df = df.loc[mask]
    skipped = int((~mask).sum())
    if not new_df.empty:
        table_cols = _table_columns(conn, "shopify_orders")
        for c in new_df.columns:
            if c not in table_cols:
                conn.execute(
                    f"ALTER TABLE {quote_ident('shopify_orders')} "
                    f"ADD COLUMN {quote_ident(c)} TEXT"
                )
                table_cols.add(c)
        new_df.to_sql("shopify_orders", conn, if_exists="append", index=False)
    return DedupeStats(inserted=len(new_df), skipped=skipped)


def import_shopify_line_items_deduped(
    conn: sqlite3.Connection, df: pd.DataFrame, imported_at: str
) -> DedupeStats:
    ensure_shopify_line_items_table(conn)
    if df.empty:
        return DedupeStats(0, 0)
    df = df.copy()
    df["imported_at"] = imported_at
    df["row_hash"] = df.apply(
        lambda r: stable_row_hash(r, exclude=frozenset({"row_hash", "imported_at"})),
        axis=1,
    )
    existing = pd.read_sql("SELECT row_hash FROM shopify_order_line_items", conn)
    have = set(existing["row_hash"]) if not existing.empty else set()
    mask = ~df["row_hash"].isin(have)
    new_df = df.loc[mask]
    skipped = int((~mask).sum())
    if not new_df.empty:
        new_df.to_sql("shopify_order_line_items", conn, if_exists="append", index=False)
    return DedupeStats(inserted=len(new_df), skipped=skipped)


def import_tiktok_deduped(
    conn: sqlite3.Connection, table: str, df: pd.DataFrame, imported_at: str
) -> DedupeStats:
    if df.empty:
        return DedupeStats(0, 0)
    df = df.copy()
    df["row_hash"] = df.apply(lambda r: stable_row_hash(r, exclude=frozenset({"row_hash"})), axis=1)
    ensure_tiktok_like_table(conn, table, [c for c in df.columns if c not in {"row_hash", "imported_at"}])

    _ensure_extra_columns(
        conn,
        table,
        list(df.columns),
        {"row_hash", "imported_at"},
    )

    existing = pd.read_sql(f"SELECT row_hash FROM {quote_ident(table)}", conn)
    have = set(existing["row_hash"]) if not existing.empty else set()
    df["imported_at"] = imported_at
    mask = ~df["row_hash"].isin(have)
    new_df = df.loc[mask]
    skipped = int((~mask).sum())
    if not new_df.empty:
        cols = _table_columns(conn, table)
        for c in new_df.columns:
            if c not in cols:
                conn.execute(f"ALTER TABLE {quote_ident(table)} ADD COLUMN {quote_ident(c)} TEXT")
                cols.add(c)
        new_df.to_sql(table, conn, if_exists="append", index=False)
    return DedupeStats(inserted=len(new_df), skipped=skipped)
