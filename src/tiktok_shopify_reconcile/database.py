from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import pandas as pd

from tiktok_shopify_reconcile.hashutil import stable_row_hash
from tiktok_shopify_reconcile.shopify_fields import SHOPIFY_ENRICHMENT_COLUMNS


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
            "reg_iva",
            *SHOPIFY_ENRICHMENT_COLUMNS,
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
        CREATE TABLE IF NOT EXISTS shopify_payments (
          shopify_payout_id TEXT NOT NULL PRIMARY KEY,
          row_hash TEXT NOT NULL,
          imported_at TEXT NOT NULL,
          recon_payout_date TEXT,
          recon_payout_amount REAL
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


@dataclass
class ShopifyPaymentsImportStats:
    inserted: int
    updated: int
    skipped: int


def ensure_shopify_payments_table(conn: sqlite3.Connection) -> None:
    ensure_shopify_payout_transactions_table(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shopify_payments (
          shopify_payout_id TEXT NOT NULL PRIMARY KEY,
          row_hash TEXT NOT NULL,
          imported_at TEXT NOT NULL,
          issued_at TEXT,
          status TEXT,
          transaction_type TEXT,
          net_amount REAL,
          gross_amount REAL,
          currency TEXT,
          recon_payout_date TEXT,
          recon_payout_amount REAL,
          export_source TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_shopify_payments_recon_date
        ON shopify_payments(recon_payout_date);
        """
    )


def clear_shopify_payments(conn: sqlite3.Connection) -> int:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        ("shopify_payments",),
    )
    if not cur.fetchone():
        return 0
    n = int(conn.execute(f"SELECT COUNT(*) FROM {quote_ident('shopify_payments')}").fetchone()[0])
    conn.execute(f"DELETE FROM {quote_ident('shopify_payments')}")
    return n


@dataclass
class ShopifyPayoutTransactionsImportStats:
    inserted: int
    updated: int
    skipped: int


def ensure_shopify_payout_transactions_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shopify_payout_transactions (
          balance_transaction_id TEXT NOT NULL PRIMARY KEY,
          row_hash TEXT NOT NULL,
          imported_at TEXT NOT NULL,
          shopify_payout_id TEXT,
          source_order_transaction_id TEXT,
          shopify_order_id TEXT,
          order_name TEXT,
          transaction_type TEXT,
          source_type TEXT,
          source_id TEXT,
          amount REAL,
          fee_amount REAL,
          net_amount REAL,
          currency TEXT,
          transaction_date TEXT,
          adjustment_reason TEXT,
          export_source TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_shopify_payout_tx_payout
        ON shopify_payout_transactions(shopify_payout_id);
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_shopify_payout_tx_order
        ON shopify_payout_transactions(shopify_order_id);
        """
    )


def import_shopify_payout_transactions_upsert(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
    imported_at: str,
) -> ShopifyPayoutTransactionsImportStats:
    """Inserisce o aggiorna righe balance transaction (dedupe per ``balance_transaction_id``)."""
    ensure_shopify_payout_transactions_table(conn)
    if not rows:
        return ShopifyPayoutTransactionsImportStats(0, 0, 0)

    inserted = updated = skipped = 0
    for row in rows:
        bt_id = str(row.get("balance_transaction_id") or "").strip()
        if not bt_id:
            continue
        existing = conn.execute(
            f"SELECT row_hash FROM {quote_ident('shopify_payout_transactions')} "
            f"WHERE balance_transaction_id = ?",
            (bt_id,),
        ).fetchone()
        if existing is None:
            conn.execute(
                f"""
                INSERT INTO {quote_ident('shopify_payout_transactions')} (
                  balance_transaction_id, row_hash, imported_at, shopify_payout_id,
                  source_order_transaction_id, shopify_order_id, order_name,
                  transaction_type, source_type, source_id, amount, fee_amount,
                  net_amount, currency, transaction_date, adjustment_reason, export_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bt_id,
                    row.get("row_hash"),
                    imported_at,
                    row.get("shopify_payout_id"),
                    row.get("source_order_transaction_id"),
                    row.get("shopify_order_id"),
                    row.get("order_name"),
                    row.get("transaction_type"),
                    row.get("source_type"),
                    row.get("source_id"),
                    row.get("amount"),
                    row.get("fee_amount"),
                    row.get("net_amount"),
                    row.get("currency"),
                    row.get("transaction_date"),
                    row.get("adjustment_reason"),
                    row.get("export_source"),
                ),
            )
            inserted += 1
            continue

        if str(existing[0]) == str(row.get("row_hash")):
            skipped += 1
            continue

        conn.execute(
            f"""
            UPDATE {quote_ident('shopify_payout_transactions')}
            SET row_hash = ?, imported_at = ?, shopify_payout_id = ?,
                source_order_transaction_id = ?, shopify_order_id = ?, order_name = ?,
                transaction_type = ?, source_type = ?, source_id = ?, amount = ?,
                fee_amount = ?, net_amount = ?, currency = ?, transaction_date = ?,
                adjustment_reason = ?, export_source = ?
            WHERE balance_transaction_id = ?
            """,
            (
                row.get("row_hash"),
                imported_at,
                row.get("shopify_payout_id"),
                row.get("source_order_transaction_id"),
                row.get("shopify_order_id"),
                row.get("order_name"),
                row.get("transaction_type"),
                row.get("source_type"),
                row.get("source_id"),
                row.get("amount"),
                row.get("fee_amount"),
                row.get("net_amount"),
                row.get("currency"),
                row.get("transaction_date"),
                row.get("adjustment_reason"),
                row.get("export_source"),
                bt_id,
            ),
        )
        updated += 1

    return ShopifyPayoutTransactionsImportStats(
        inserted=inserted, updated=updated, skipped=skipped
    )


def import_shopify_payments_upsert(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
    imported_at: str,
) -> ShopifyPaymentsImportStats:
    """Inserisce o aggiorna payout per ``shopify_payout_id`` (nessun duplicato)."""
    ensure_shopify_payments_table(conn)
    if not rows:
        return ShopifyPaymentsImportStats(0, 0, 0)

    inserted = updated = skipped = 0
    for row in rows:
        pid = str(row.get("shopify_payout_id") or "").strip()
        if not pid:
            continue
        existing = conn.execute(
            f"SELECT row_hash FROM {quote_ident('shopify_payments')} WHERE shopify_payout_id = ?",
            (pid,),
        ).fetchone()
        if existing is None:
            conn.execute(
                f"""
                INSERT INTO {quote_ident('shopify_payments')} (
                  shopify_payout_id, row_hash, imported_at, issued_at, status,
                  transaction_type, net_amount, gross_amount, currency,
                  recon_payout_date, recon_payout_amount, export_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    row.get("row_hash"),
                    imported_at,
                    row.get("issued_at"),
                    row.get("status"),
                    row.get("transaction_type"),
                    row.get("net_amount"),
                    row.get("gross_amount"),
                    row.get("currency"),
                    row.get("recon_payout_date"),
                    row.get("recon_payout_amount"),
                    row.get("export_source"),
                ),
            )
            inserted += 1
            continue

        if str(existing[0]) == str(row.get("row_hash")):
            skipped += 1
            continue

        conn.execute(
            f"""
            UPDATE {quote_ident('shopify_payments')}
            SET row_hash = ?, imported_at = ?, issued_at = ?, status = ?,
                transaction_type = ?, net_amount = ?, gross_amount = ?, currency = ?,
                recon_payout_date = ?, recon_payout_amount = ?, export_source = ?
            WHERE shopify_payout_id = ?
            """,
            (
                row.get("row_hash"),
                imported_at,
                row.get("issued_at"),
                row.get("status"),
                row.get("transaction_type"),
                row.get("net_amount"),
                row.get("gross_amount"),
                row.get("currency"),
                row.get("recon_payout_date"),
                row.get("recon_payout_amount"),
                row.get("export_source"),
                pid,
            ),
        )
        updated += 1

    return ShopifyPaymentsImportStats(inserted=inserted, updated=updated, skipped=skipped)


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


def enrich_shopify_orders_from_export(conn: sqlite3.Connection, df: pd.DataFrame) -> int:
    """
    Aggiorna campi anagrafici su ordini già in DB (re-import export dettagliato).
    Sovrascrive solo colonne per cui il DataFrame ha valori non vuoti.
    """
    ensure_shopify_table(conn)
    if df.empty:
        return 0
    table_cols = _table_columns(conn, "shopify_orders")
    skip = {"shopify_order_id", "imported_at"}
    enrich_cols = [c for c in df.columns if c not in skip and c in table_cols]
    if not enrich_cols:
        return 0
    updated = 0
    for _, row in df.iterrows():
        try:
            oid = int(row["shopify_order_id"])
        except (TypeError, ValueError, KeyError):
            continue
        sets: list[str] = []
        vals: list[object] = []
        for col in enrich_cols:
            raw = row.get(col)
            if raw is None or (isinstance(raw, float) and pd.isna(raw)):
                continue
            s = str(raw).strip()
            if not s:
                continue
            sets.append(f"{quote_ident(col)} = ?")
            vals.append(s)
        if not sets:
            continue
        vals.append(oid)
        cur = conn.execute(
            f"UPDATE {quote_ident('shopify_orders')} SET {', '.join(sets)} "
            f"WHERE {quote_ident('shopify_order_id')} = ?",
            vals,
        )
        if cur.rowcount:
            updated += int(cur.rowcount)
    return updated


# Colonne aggiornate da sync API Shopify (totali, stato pagamento, anagrafica).
SHOPIFY_API_SYNC_COLUMNS: tuple[str, ...] = (
    "order_name",
    "customer_name",
    "customer_email",
    "order_date",
    "paid_at",
    "order_created_at",
    "total_sales",
    "subtotal",
    "shipping_amount",
    "taxes",
    "discount_code",
    "discount_amount",
    "shipping_method",
    "payment_method",
    "financial_status",
    "tags_concat",
    "tiktok_order_id",
    "export_source",
    "shopify_customer_id",
    "billing_company",
    "billing_address1",
    "billing_address2",
    "billing_city",
    "billing_zip",
    "billing_province",
    "billing_country",
    "billing_phone",
    "shipping_name",
    "shipping_company",
    "shipping_address1",
    "shipping_address2",
    "shipping_city",
    "shipping_zip",
    "shipping_province",
    "shipping_country",
    "shipping_phone",
    "customer_note",
)


def update_shopify_orders_from_api(
    conn: sqlite3.Connection, patches: list[dict[str, object]]
) -> int:
    """Aggiorna ordini esistenti con dati API (totali post-reso inclusi)."""
    ensure_shopify_table(conn)
    if not patches:
        return 0
    table_cols = _table_columns(conn, "shopify_orders")
    sync_cols = [c for c in SHOPIFY_API_SYNC_COLUMNS if c in table_cols]
    updated = 0
    for patch in patches:
        try:
            oid = int(patch["shopify_order_id"])
        except (TypeError, ValueError, KeyError):
            continue
        sets: list[str] = []
        vals: list[object] = []
        for col in sync_cols:
            if col not in patch:
                continue
            raw = patch[col]
            if raw is None or (isinstance(raw, float) and pd.isna(raw)):
                continue
            sets.append(f"{quote_ident(col)} = ?")
            vals.append(raw)
        if not sets:
            continue
        vals.append(oid)
        cur = conn.execute(
            f"UPDATE {quote_ident('shopify_orders')} SET {', '.join(sets)} "
            f"WHERE {quote_ident('shopify_order_id')} = ?",
            vals,
        )
        if cur.rowcount:
            updated += int(cur.rowcount)
    return updated


def replace_shopify_order_line_items(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    rows: list[dict[str, object]],
    imported_at: str,
) -> int:
    """Sostituisce tutte le righe articolo di un ordine (sync post-reso)."""
    ensure_shopify_line_items_table(conn)
    conn.execute(
        f"DELETE FROM {quote_ident('shopify_order_line_items')} "
        f"WHERE {quote_ident('shopify_order_id')} = ?",
        (int(shopify_order_id),),
    )
    if not rows:
        return 0
    df = pd.DataFrame(rows)
    df["imported_at"] = imported_at
    df["row_hash"] = df.apply(
        lambda r: stable_row_hash(r, exclude=frozenset({"row_hash", "imported_at"})),
        axis=1,
    )
    df.to_sql("shopify_order_line_items", conn, if_exists="append", index=False)
    return len(df)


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
