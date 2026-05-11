from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

import pandas as pd
from urllib.parse import quote, unquote, urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from tiktok_shopify_reconcile.database import ensure_shopify_table, quote_ident
from tiktok_shopify_reconcile.pipeline import (
    BROWSE_OMIT_COLUMNS,
    fetch_table_page,
    reconciliation_summary,
    run_import,
    table_counts,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

PKG_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(PKG_DIR / "templates"))
_log = logging.getLogger(__name__)

# Anno di lavoro condiviso (cookie): usato dai browse con filtri data/anno, non dal caricamento file.
WORK_YEAR_COOKIE_NAME = "tsr_work_year"
WORK_YEAR_COOKIE_MAX_AGE = 400 * 24 * 3600


def _db_path() -> Path:
    raw = os.environ.get("TSR_DB", "data/reconcile.db")
    return Path(raw)


app = FastAPI(title="TikTok–Shopify reconcile")


def _format_iso_date_to_it(value: object) -> object:
    if isinstance(value, str) and len(value) == 10 and value[4] == "-" and value[7] == "-":
        try:
            dt = datetime.strptime(value, "%Y-%m-%d")
            return dt.strftime("%d/%m/%Y")
        except ValueError:
            return value
    return value


def _browse_datetime_cell_to_it(val: object) -> object:
    """Qualsiasi data/ora parsabile → solo gg/mm/aaaa (IT)."""
    if val is None:
        return None
    s0 = str(val).strip()
    if not s0:
        return None
    if len(s0) >= 10 and s0[4] == "-" and s0[7] == "-":
        return _format_iso_date_to_it(s0[:10])
    dt = pd.to_datetime(s0, errors="coerce", utc=False, dayfirst=False, format="mixed")
    if pd.notna(dt):
        return _format_iso_date_to_it(dt.strftime("%Y-%m-%d"))
    return s0


def _normalize_order_search_pattern(order_search: str) -> str:
    """Rimuove spazi/tab per match affidabile su ID lunghi (TikTok, Shopify, tag)."""
    compact = re.sub(r"[\s\t]+", "", order_search.strip())
    return f"%{compact}%"


# Campi Shopify salvati con ora/timezone (CSV / ISO): in UI solo gg/mm/aaaa.
SHOPIFY_UI_DATE_KEYS: frozenset[str] = frozenset(
    {"order_date", "paid_at", "order_created_at", "imported_at"}
)


def _shopify_date_only_display(value: object) -> object:
    """Es. 2026-05-09 16:35:38 +0200 o ISO completo → 09/05/2026."""
    if value is None:
        return None
    s = str(value).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return _format_iso_date_to_it(s[:10])
    return value


def get_work_year_from_request(request: Request) -> int | None:
    raw = (request.cookies.get(WORK_YEAR_COOKIE_NAME) or "").strip()
    if not raw:
        return None
    try:
        y = int(raw)
        if 1990 <= y <= 2100:
            return y
    except ValueError:
        pass
    return None


def browse_skip_work_year_cookie(request: Request) -> bool:
    return (request.query_params.get("nocookie") or "").strip() == "1"


def _parse_optional_float(s: str) -> float | None:
    t = (s or "").strip().replace(",", ".")
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        return None


# Intestazioni tabella browse Shopify (compatte)
# Colonne DB da non mostrare nel browse (nome/link già in prima colonna o ridondanti).
SHOPIFY_BROWSE_HIDE_COLS: frozenset[str] = frozenset(
    {"order_name", "order_label", "export_source"}
)

SHOPIFY_BROWSE_COL_LABELS: dict[str, str] = {
    "payment_method": "Pagam.",
    "paid_at": "Pagato",
    "total_sales": "Tot.€",
    "subtotal": "Subtot.",
    "shipping_amount": "Sped.",
    "taxes": "Tasse",
    "discount_code": "Sconto cod.",
    "discount_amount": "Sconto €",
    "shipping_method": "Corrisp.",
    "financial_status": "St. pag.",
    "fulfillment_status": "Evad.",
    "currency": "Val.",
    "customer_email": "Email",
    "customer_name": "Cliente",
    "tags_concat": "Tag",
    "tiktok_order_id": "ID TikTok",
    "export_source": "Store",
    "order_source": "Canale",
}


def _shopify_browse_col_label(col: str) -> str:
    return SHOPIFY_BROWSE_COL_LABELS.get(col, col.replace("_", " ")[:12])


TIKTOK_BROWSE_HIDE_COLS: frozenset[str] = frozenset({"export_source"})

TIKTOK_UI_DATE_KEYS: frozenset[str] = frozenset(
    {
        "recon_order_date",
        "paid_time",
        "created_time",
        "ship_by_date",
        "delivery_time",
        "rts_time",
        "cancelled_time",
        "imported_at",
    }
)


def _tiktok_column_is_datetimeish(col: str) -> bool:
    if col in TIKTOK_UI_DATE_KEYS:
        return True
    cl = col.lower()
    return cl.endswith("_time") or cl.endswith("_date") or cl.endswith("_at")


TIKTOK_BROWSE_COL_LABELS: dict[str, str] = {
    "order_amount": "Imp. ord.",
    "order_status": "Stato",
    "order_type": "Tipo",
    "currency": "Val.",
    "payment_method": "Pagam.",
    "quantity": "Qtà",
    "sku_id": "SKU ID",
    "seller_sku": "SKU vend.",
    "product_name": "Prodotto",
    "product_title": "Titolo",
    "recipient": "Destinat.",
    "buyer_email": "Email",
    "order_id": "ID ordine",
}


def _tiktok_browse_col_label(col: str) -> str:
    return TIKTOK_BROWSE_COL_LABELS.get(col, col.replace("_", " ")[:12])


def _tiktok_browse_pick_date_column(col_idx: dict[str, int]) -> str | None:
    for c in ("recon_order_date", "order_date"):
        if c in col_idx:
            return c
    return None


def _tiktok_browse_pick_amount_column(col_idx: dict[str, int]) -> str | None:
    for c in (
        "order_amount",
        "total_amount",
        "total_settlement_amount",
        "settlement_amount",
        "order_settlement_amount",
    ):
        if c in col_idx:
            return c
    return None


def _tiktok_sql_try_amount_real(col: str) -> str:
    """Espressione SQLite → REAL da celle tipo ``22,03 EUR``."""
    q = quote_ident(col)
    cleaned = (
        f"NULLIF(TRIM(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE({q}, ''), 'EUR', ''), "
        f"'€', ''), ' ', ''), ',', '.')), '')"
    )
    return f"CASE WHEN {cleaned} IS NULL THEN NULL ELSE CAST({cleaned} AS REAL) END"


def _fetch_tiktok_orders_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    order_search: str | None,
    total_min: float | None,
    total_max: float | None,
    omit_columns: frozenset[str],
) -> tuple[list[str], list[tuple[object, object, object, tuple]], bool]:
    """
    Stessa idea della browse Shopify: Ordine, Data, resto colonne; filtri data / testo / importo.
    """
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_order_details'",
        )
        if cur.fetchone() is None:
            return ["ID ordine", "Data"], [], False
        cols_all = [r[1] for r in conn.execute("PRAGMA table_info(tiktok_order_details)").fetchall()]
        col_idx = {c: i for i, c in enumerate(cols_all)}
        if "tiktok_order_id" not in col_idx:
            return ["ID ordine", "Data"], [], False

        date_col = _tiktok_browse_pick_date_column(col_idx)
        amt_col = _tiktok_browse_pick_amount_column(col_idx)

        rest = [
            c
            for c in cols_all
            if c not in omit_columns
            and c != date_col
            and c not in TIKTOK_BROWSE_HIDE_COLS
        ]
        if date_col == "recon_order_date":
            rest = [c for c in rest if c != "order_date"]
        elif date_col == "order_date":
            rest = [c for c in rest if c != "recon_order_date"]
        priority = (
            "order_status",
            "order_type",
            "order_amount",
            "currency",
            "payment_method",
            "quantity",
            "sku_id",
            "seller_sku",
            "product_name",
            "product_title",
            "recipient",
            "buyer_email",
        )
        rest_set = set(rest)
        pref = [c for c in priority if c in rest_set]
        pref.extend([c for c in rest if c not in pref])
        rest = pref
        rest = [c for c in rest if c not in ("tiktok_order_id", "order_id")]

        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        if date_col and from_date and from_date.strip():
            where_parts.append(f"{quote_ident(date_col)} >= ?")
            params.append(from_date.strip()[:10])
        if date_col and to_date and to_date.strip():
            where_parts.append(f"{quote_ident(date_col)} <= ?")
            params.append(to_date.strip()[:10])
        if order_search and order_search.strip():
            qpat = _normalize_order_search_pattern(order_search)
            compact = re.sub(r"[\s\t]+", "", order_search.strip())
            search_keys = (
                "tiktok_order_id",
                "order_id",
                "product_name",
                "product_title",
                "seller_sku",
                "sku_id",
                "buyer_email",
                "recipient",
            )
            or_parts: list[str] = []
            for k in search_keys:
                if k in col_idx:
                    or_parts.append(
                        "REPLACE(REPLACE(CAST("
                        f"{quote_ident(k)} AS TEXT), char(9), ''), ' ', '') LIKE ?"
                    )
                    params.append(qpat)
            if compact.isdigit():
                for k in ("tiktok_order_id", "order_id"):
                    if k in col_idx:
                        or_parts.append(
                            "TRIM(REPLACE(REPLACE(CAST("
                            f"{quote_ident(k)} AS TEXT), char(9), ''), ' ', '')) = ?"
                        )
                        params.append(compact)
            if or_parts:
                where_parts.append("(" + " OR ".join(or_parts) + ")")
        if total_min is not None and amt_col:
            ax = _tiktok_sql_try_amount_real(amt_col)
            where_parts.append(f"({ax} IS NOT NULL AND {ax} >= ?)")
            params.append(total_min)
        if total_max is not None and amt_col:
            ax = _tiktok_sql_try_amount_real(amt_col)
            where_parts.append(f"({ax} IS NOT NULL AND {ax} <= ?)")
            params.append(total_max)
        tid_c = quote_ident("tiktok_order_id")
        if date_col:
            dc = quote_ident(date_col)
            order_clause = (
                f"ORDER BY (ranked.{dc} IS NULL), ranked.{dc} DESC, ranked.{tid_c} DESC"
            )
        else:
            order_clause = f"ORDER BY ranked.{tid_c} DESC"
        where_sql = " AND ".join(where_parts)
        t_tab = quote_ident("tiktok_order_details")
        row_rank_key = quote_ident("row_hash") if "row_hash" in col_idx else "rowid"
        inner_cols = ", ".join(f"base.{quote_ident(c)}" for c in cols_all)
        outer_cols = ", ".join(f"ranked.{quote_ident(c)}" for c in cols_all)
        sql = (
            f"WITH base AS (SELECT * FROM {t_tab} WHERE {where_sql}), "
            f"ranked AS (SELECT {inner_cols}, "
            f"ROW_NUMBER() OVER (PARTITION BY base.{tid_c} ORDER BY base.{row_rank_key}) AS __rn "
            f"FROM base) "
            f"SELECT {outer_cols} FROM ranked WHERE ranked.__rn = 1 "
            f"{order_clause} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]

        def label_for(r: tuple) -> object:
            if "order_id" in col_idx:
                v = r[col_idx["order_id"]]
                if v is not None and str(v).strip():
                    return v
            for k in ("product_name", "product_title", "seller_sku"):
                if k in col_idx:
                    v = r[col_idx[k]]
                    if v is not None and str(v).strip():
                        return v
            return r[col_idx["tiktok_order_id"]]

        out: list[tuple[object, object, object, tuple]] = []
        for r in raw_rows:
            oid = r[col_idx["tiktok_order_id"]]
            label = label_for(r)
            d_disp = ""
            if date_col and r[col_idx[date_col]] is not None:
                raw_d = _browse_datetime_cell_to_it(r[col_idx[date_col]])
                d_disp = str(raw_d) if raw_d is not None else ""
            if not d_disp and "paid_time" in col_idx and r[col_idx["paid_time"]]:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["paid_time"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            if not d_disp and "created_time" in col_idx and r[col_idx["created_time"]]:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["created_time"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            rest_vals_list: list[object] = []
            for c in rest:
                val = r[col_idx[c]]
                if _tiktok_column_is_datetimeish(c):
                    val = _browse_datetime_cell_to_it(val)
                elif amt_col and c == amt_col and val is not None:
                    p = _parse_optional_float(str(val).replace("EUR", "").replace("€", ""))
                    if p is not None:
                        val = round(p, 2)
                rest_vals_list.append(val)
            out.append((oid, label, d_disp if d_disp else "—", tuple(rest_vals_list)))
        header_rest = [_tiktok_browse_col_label(c) for c in rest]
        header = ["ID ordine", "Data"] + header_rest
        return header, out, has_next
    finally:
        conn.close()


def _fetch_bank_transactions_page(
    db_path: Path, *, limit: int, offset: int, query: str = ""
) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where = ""
        params: list[object] = []
        if query:
            q = f"%{query}%"
            where = """
            WHERE (
              booking_date LIKE ? OR
              value_date LIKE ? OR
              COALESCE(statement_period, '') LIKE ? OR
              COALESCE(description, '') LIKE ? OR
              COALESCE(reconcile_ref, '') LIKE ? OR
              CAST(COALESCE(debit, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(credit, '') AS TEXT) LIKE ?
            )
            """
            params = [q, q, q, q, q, q, q]
        cur = conn.execute(
            f"""
            WITH ordered AS (
              SELECT
                ROW_NUMBER() OVER (
                  ORDER BY booking_date ASC, value_date ASC, id ASC
                ) AS progressivo,
                id,
                booking_date,
                value_date,
                statement_period,
                description,
                debit,
                credit,
                COALESCE(reconcile_ref, '') AS reconcile_ref
              FROM bank_transactions
              {where}
            )
            SELECT
              progressivo,
              id,
              booking_date,
              value_date,
              statement_period,
              description,
              debit,
              credit,
              reconcile_ref
            FROM ordered
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
    finally:
        conn.close()
    return cols, rows


def _fetch_shopify_orders_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    order_search: str | None,
    total_min: float | None,
    total_max: float | None,
    omit_columns: frozenset[str],
) -> tuple[list[str], list[tuple[object, object, object, tuple]], bool]:
    """
    Colonne: Dettaglio (link), Data ordine, poi il resto della tabella.
    Ogni riga: (shopify_order_id, etichetta link, data_it o —, tuple altre celle).
    """
    conn = sqlite3.connect(db_path)
    try:
        ensure_shopify_table(conn)
        conn.commit()
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
        )
        if cur.fetchone() is None:
            return ["Ordine", "Data"], [], False
        cols_all = [r[1] for r in conn.execute("PRAGMA table_info(shopify_orders)").fetchall()]
        col_idx = {c: i for i, c in enumerate(cols_all)}
        rest = [
            c
            for c in cols_all
            if c not in omit_columns
            and c not in ("order_date", "order_created_at")
            and c not in SHOPIFY_BROWSE_HIDE_COLS
        ]
        priority = (
            "payment_method",
            "paid_at",
            "total_sales",
            "subtotal",
            "shipping_amount",
            "taxes",
            "discount_code",
            "discount_amount",
            "shipping_method",
            "financial_status",
            "fulfillment_status",
            "currency",
        )
        rest_set = set(rest)
        pref = [c for c in priority if c in rest_set]
        pref.extend([c for c in rest if c not in pref])
        rest = pref
        select_list = ", ".join(quote_ident(c) for c in cols_all)
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        if from_date and from_date.strip() and "order_date" in col_idx:
            where_parts.append(f"{quote_ident('order_date')} >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip() and "order_date" in col_idx:
            where_parts.append(f"{quote_ident('order_date')} <= ?")
            params.append(to_date.strip()[:10])
        if order_search and order_search.strip():
            qpat = _normalize_order_search_pattern(order_search)
            search_specs: list[tuple[str, bool]] = [
                ("shopify_order_id", True),
                ("order_label", False),
                ("order_name", False),
                ("tiktok_order_id", False),
                ("tags_concat", False),
                ("customer_email", False),
                ("note", False),
            ]
            or_sql: list[str] = []
            for col_name, as_cast_int in search_specs:
                if col_name not in col_idx:
                    continue
                qc = quote_ident(col_name)
                if as_cast_int:
                    or_sql.append(
                        "REPLACE(REPLACE(CAST(" + qc + " AS TEXT), char(9), ''), ' ', '') LIKE ?"
                    )
                else:
                    or_sql.append(
                        "REPLACE(REPLACE(COALESCE(" + qc + ", ''), char(9), ''), ' ', '') LIKE ?"
                    )
                params.append(qpat)
            compact = re.sub(r"[\s\t]+", "", order_search.strip())
            if compact.isdigit():
                if "tiktok_order_id" in col_idx:
                    qc = quote_ident("tiktok_order_id")
                    or_sql.append(
                        f"TRIM(REPLACE(REPLACE(COALESCE({qc}, ''), char(9), ''), ' ', '')) = ?"
                    )
                    params.append(compact)
                if "shopify_order_id" in col_idx and len(compact) <= 12:
                    try:
                        sid = int(compact)
                        or_sql.append(f"{quote_ident('shopify_order_id')} = ?")
                        params.append(sid)
                    except ValueError:
                        pass
            if or_sql:
                where_parts.append("(" + " OR ".join(or_sql) + ")")
        if total_min is not None and "total_sales" in col_idx:
            where_parts.append(
                f"({quote_ident('total_sales')} IS NOT NULL AND "
                f"{quote_ident('total_sales')} >= ?)"
            )
            params.append(total_min)
        if total_max is not None and "total_sales" in col_idx:
            where_parts.append(
                f"({quote_ident('total_sales')} IS NOT NULL AND "
                f"{quote_ident('total_sales')} <= ?)"
            )
            params.append(total_max)
        if "order_date" in col_idx:
            order_clause = (
                f"ORDER BY ({quote_ident('order_date')} IS NULL), "
                f"{quote_ident('order_date')} DESC, {quote_ident('shopify_order_id')} DESC"
            )
        else:
            order_clause = f"ORDER BY {quote_ident('shopify_order_id')} DESC"
        where_sql = " AND ".join(where_parts)
        sql = (
            f"SELECT {select_list} FROM {quote_ident('shopify_orders')} "
            f"WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]

        def label_for(r: tuple) -> object:
            for k in ("order_label", "order_name"):
                if k in col_idx:
                    v = r[col_idx[k]]
                    if v is not None and str(v).strip():
                        return v
            return r[col_idx["shopify_order_id"]]

        out: list[tuple[object, object, object, tuple]] = []
        for r in raw_rows:
            oid = r[col_idx["shopify_order_id"]]
            label = label_for(r)
            d_disp = ""
            if "order_date" in col_idx and r[col_idx["order_date"]] is not None:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["order_date"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            if not d_disp and "order_created_at" in col_idx and r[col_idx["order_created_at"]]:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["order_created_at"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            rest_vals_list: list[object] = []
            for c in rest:
                val = r[col_idx[c]]
                if c in SHOPIFY_UI_DATE_KEYS:
                    val = _browse_datetime_cell_to_it(val)
                elif c == "total_sales" and val is not None:
                    try:
                        val = round(float(val), 2)
                    except (TypeError, ValueError):
                        pass
                rest_vals_list.append(val)
            rest_vals = tuple(rest_vals_list)
            out.append((oid, label, d_disp if d_disp else "—", rest_vals))
        header_rest = [_shopify_browse_col_label(c) for c in rest]
        header = ["Ordine", "Data"] + header_rest
        return header, out, has_next
    finally:
        conn.close()


def _fetch_shopify_line_items_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    order_search: str | None,
    omit_columns: frozenset[str],
) -> tuple[list[str], list[tuple], bool]:
    """
    Righe articolo: ricerca su campi riga e sull'ordine padre (ID Shopify, TikTok da tag, nome, email).
    """
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_order_line_items'",
        )
        if cur.fetchone() is None:
            return [], [], False
        cols_all = [r[1] for r in conn.execute("PRAGMA table_info(shopify_order_line_items)").fetchall()]
        col_idx = {c: i for i, c in enumerate(cols_all)}
        join_col = quote_ident("shopify_order_id")
        select_list = ", ".join(f"li.{quote_ident(c)}" for c in cols_all)
        from_sql = f"{quote_ident('shopify_order_line_items')} AS li"
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        if order_search and order_search.strip():
            qpat = _normalize_order_search_pattern(order_search)
            or_blocks: list[str] = []
            for k in ("shopify_order_id", "lineitem_sku", "lineitem_name", "vendor"):
                if k not in col_idx:
                    continue
                qk = quote_ident(k)
                if k == "shopify_order_id":
                    or_blocks.append(
                        "REPLACE(REPLACE(CAST(li." + qk + " AS TEXT), char(9), ''), ' ', '') LIKE ?"
                    )
                else:
                    or_blocks.append(
                        "REPLACE(REPLACE(COALESCE(li." + qk + ", ''), char(9), ''), ' ', '') LIKE ?"
                    )
                params.append(qpat)
            compact_li = re.sub(r"[\s\t]+", "", order_search.strip())
            if compact_li.isdigit():
                if "shopify_order_id" in col_idx:
                    qk = quote_ident("shopify_order_id")
                    or_blocks.append(
                        f"TRIM(REPLACE(REPLACE(CAST(li.{qk} AS TEXT), char(9), ''), ' ', '')) = ?"
                    )
                    params.append(compact_li)
            cur_o = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
            )
            if cur_o.fetchone():
                ocols = {r[1] for r in conn.execute("PRAGMA table_info(shopify_orders)").fetchall()}
                exists_parts: list[str] = []
                for col_name, as_cast in (
                    ("shopify_order_id", True),
                    ("order_name", False),
                    ("order_label", False),
                    ("tiktok_order_id", False),
                    ("tags_concat", False),
                    ("customer_email", False),
                ):
                    if col_name not in ocols:
                        continue
                    oc = quote_ident(col_name)
                    if as_cast:
                        exists_parts.append(
                            "REPLACE(REPLACE(CAST(o." + oc + " AS TEXT), char(9), ''), ' ', '') LIKE ?"
                        )
                    else:
                        exists_parts.append(
                            "REPLACE(REPLACE(COALESCE(o." + oc + ", ''), char(9), ''), ' ', '') LIKE ?"
                        )
                    params.append(qpat)
                if compact_li.isdigit() and "tiktok_order_id" in ocols:
                    oc = quote_ident("tiktok_order_id")
                    exists_parts.append(
                        f"TRIM(REPLACE(REPLACE(COALESCE(o.{oc}, ''), char(9), ''), ' ', '')) = ?"
                    )
                    params.append(compact_li)
                if exists_parts:
                    or_blocks.append(
                        "EXISTS (SELECT 1 FROM "
                        f"{quote_ident('shopify_orders')} AS o WHERE "
                        f"o.{join_col} = li.{join_col} AND ("
                        + " OR ".join(exists_parts)
                        + "))"
                    )
            if or_blocks:
                where_parts.append("(" + " OR ".join(or_blocks) + ")")
        if "line_index" in col_idx:
            order_clause = f"ORDER BY li.{join_col} DESC, li.{quote_ident('line_index')} ASC"
        else:
            order_clause = f"ORDER BY li.{join_col} DESC"
        where_sql = " AND ".join(where_parts)
        sql = f"SELECT {select_list} FROM {from_sql} WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]
        keep = [i for i, c in enumerate(cols_all) if c not in omit_columns]
        cols = [cols_all[i] for i in keep]
        dt_j = [j for j, c in enumerate(cols) if _tiktok_column_is_datetimeish(c)]
        rows: list[tuple] = []
        for tup in raw_rows:
            slim = tuple(tup[i] for i in keep)
            if dt_j:
                lst = list(slim)
                for j in dt_j:
                    lst[j] = _browse_datetime_cell_to_it(lst[j])
                slim = tuple(lst)
            rows.append(slim)
        return cols, rows, has_next
    finally:
        conn.close()


RECON_BROWSE_COL_LABELS: dict[str, str] = {
    "shopify_order_id": "ID Shopify",
    "shopify_order_name": "Ordine",
    "order_date": "Data ord.",
    "shopify_total_sales": "Tot.€",
    "shopify_tiktok_tag_id": "Tag TikTok",
    "tiktok_principal_payment_date": "Pag. TT",
    "tiktok_principal_payment_amount": "Imp. TT",
    "match_status": "Stato",
}

RECON_BROWSE_DATE_COLS: frozenset[str] = frozenset(
    {"order_date", "tiktok_principal_payment_date"}
)


def _recon_browse_col_label(col: str) -> str:
    return RECON_BROWSE_COL_LABELS.get(col, col.replace("_", " ")[:14])


def _fetch_reconciliation_orders_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    order_year: int | None,
) -> tuple[list[str], list[tuple], bool]:
    """Vista riconciliazione: ordine per data ordine decrescente; filtri anno e intervallo date."""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'",
        )
        if not cur.fetchone():
            return [], [], False
        cur = conn.execute("PRAGMA table_info(reconciliation_orders)")
        pragma_rows = cur.fetchall()
        cols_all = [r[1] for r in pragma_rows] if pragma_rows else []
        if not cols_all:
            cur = conn.execute("SELECT * FROM reconciliation_orders LIMIT 0")
            cols_all = [d[0] for d in cur.description] if cur.description else []
        if not cols_all:
            return [], [], False
        col_idx = {c: i for i, c in enumerate(cols_all)}
        select_list = ", ".join(quote_ident(c) for c in cols_all)
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        od = "order_date"
        if od in col_idx:
            if order_year is not None:
                where_parts.append(
                    f"({quote_ident(od)} >= ? AND {quote_ident(od)} <= ?)"
                )
                params.extend([f"{order_year:04d}-01-01", f"{order_year:04d}-12-31"])
            if from_date and from_date.strip():
                where_parts.append(f"{quote_ident(od)} >= ?")
                params.append(from_date.strip()[:10])
            if to_date and to_date.strip():
                where_parts.append(f"{quote_ident(od)} <= ?")
                params.append(to_date.strip()[:10])
        if od in col_idx:
            order_clause = (
                f"ORDER BY (CASE WHEN {quote_ident(od)} IS NULL OR "
                f"TRIM(CAST({quote_ident(od)} AS TEXT)) = '' THEN 1 ELSE 0 END), "
                f"{quote_ident(od)} DESC, {quote_ident('shopify_order_id')} DESC"
            )
        else:
            order_clause = f"ORDER BY {quote_ident('shopify_order_id')} DESC"
        where_sql = " AND ".join(where_parts)
        sql = (
            f"SELECT {select_list} FROM {quote_ident('reconciliation_orders')} "
            f"WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]

        headers = [_recon_browse_col_label(c) for c in cols_all]
        out_rows: list[tuple] = []
        for r in raw_rows:
            cells: list[object] = []
            for i, c in enumerate(cols_all):
                val = r[i]
                if c in RECON_BROWSE_DATE_COLS:
                    val = _shopify_date_only_display(val)
                elif c in ("shopify_total_sales", "tiktok_principal_payment_amount") and val is not None:
                    try:
                        val = round(float(val), 2)
                    except (TypeError, ValueError):
                        pass
                cells.append(val)
            out_rows.append(tuple(cells))
        return headers, out_rows, has_next
    finally:
        conn.close()


def _fetch_bank_transactions_print(db_path: Path, *, query: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        where = ""
        params: list[object] = []
        if query:
            q = f"%{query}%"
            where = """
            WHERE (
              booking_date LIKE ? OR
              value_date LIKE ? OR
              COALESCE(statement_period, '') LIKE ? OR
              COALESCE(description, '') LIKE ? OR
              COALESCE(reconcile_ref, '') LIKE ? OR
              CAST(COALESCE(debit, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(credit, '') AS TEXT) LIKE ?
            )
            """
            params = [q, q, q, q, q, q, q]
        cur = conn.execute(
            f"""
            SELECT
              ROW_NUMBER() OVER (ORDER BY booking_date ASC, value_date ASC, id ASC) AS progressivo,
              id,
              booking_date,
              value_date,
              statement_period,
              description,
              debit,
              credit,
              COALESCE(reconcile_ref, '') AS reconcile_ref
            FROM bank_transactions
            {where}
            ORDER BY booking_date ASC, value_date ASC, id ASC
            """,
            params,
        )
        return cur.fetchall()
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    db = _db_path()
    counts: dict[str, int] = {}
    summary = None
    if db.exists():
        try:
            counts = table_counts(db)
        except Exception:
            _log.exception("table_counts failed for %s", db)
            counts = {}
        try:
            summary = reconciliation_summary(db)
        except Exception:
            _log.exception("reconciliation_summary failed for %s", db)
            summary = None
    err_q = request.query_params.get("err")
    work_year = get_work_year_from_request(request)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "db_path": str(db.resolve()) if db.exists() else str(db),
            "db_exists": db.exists(),
            "counts": counts,
            "summary": summary,
            "flash_err": unquote(err_q) if err_q else None,
            "flash_ok": request.query_params.get("ok"),
            "flash_si": request.query_params.get("si"),
            "flash_ss": request.query_params.get("ss"),
            "flash_oi": request.query_params.get("oi"),
            "flash_os": request.query_params.get("os"),
            "flash_pi": request.query_params.get("pi"),
            "flash_ps": request.query_params.get("ps"),
            "flash_sli": request.query_params.get("sli"),
            "flash_sls": request.query_params.get("sls"),
            "work_year": work_year,
            "work_year_str": str(work_year) if work_year is not None else "",
        },
    )


@app.post("/set-work-year")
async def set_work_year(request: Request, year: str = Form("")):
    """Imposta o rimuove l'anno di lavoro globale (cookie). Non influenza /upload."""
    resp = RedirectResponse(url="/", status_code=303)
    t = (year or "").strip()
    if not t:
        resp.delete_cookie(WORK_YEAR_COOKIE_NAME, path="/")
    else:
        try:
            y = int(t)
            if 1990 <= y <= 2100:
                resp.set_cookie(
                    WORK_YEAR_COOKIE_NAME,
                    str(y),
                    max_age=WORK_YEAR_COOKIE_MAX_AGE,
                    path="/",
                    httponly=False,
                    samesite="lax",
                )
        except ValueError:
            pass
    return resp


@app.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request):
    return templates.TemplateResponse(request, "upload.html", {})


@app.post("/upload")
async def upload_post(
    request: Request,
    shopify: UploadFile | None = File(None),
    tiktok: UploadFile | None = File(None),
    order_sheet: str | None = Form(None),
    payments_sheet: str | None = Form(None),
    order_year: str | None = Form("0"),
):
    db = _db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        shop_path: Path | None = None
        if shopify is not None:
            sname = (shopify.filename or "").strip()
            sbytes = await shopify.read()
            if sname and sbytes:
                suffix_csv = Path(sname).suffix or ".csv"
                shop_path = tdir / f"shopify{suffix_csv}"
                shop_path.write_bytes(sbytes)
        ttk_path: Path | None = None
        if tiktok is not None:
            ttk_name = (tiktok.filename or "").strip()
            ttk_bytes = await tiktok.read()
            if ttk_name and ttk_bytes:
                suffix_xlsx = Path(ttk_name).suffix or ".xlsx"
                ttk_path = tdir / f"tiktok{suffix_xlsx}"
                ttk_path.write_bytes(ttk_bytes)
        if shop_path is None and ttk_path is None:
            return RedirectResponse(
                url="/?err="
                + quote(
                    "Carica almeno un file: export ordini Shopify (CSV) o TikTok (.xlsx / CSV ordini).",
                    safe="",
                ),
                status_code=303,
            )
        oy_raw = (order_year or "").strip()
        try:
            y = int(oy_raw) if oy_raw != "" else 0
            shopify_order_year = None if y == 0 else y
        except ValueError:
            shopify_order_year = None
        try:
            res = run_import(
                shopify_csv=shop_path,
                tiktok_xlsx=ttk_path,
                db_path=db,
                order_details_sheet=(order_sheet or None) if (order_sheet or "").strip() else None,
                payments_sheet=(payments_sheet or None) if (payments_sheet or "").strip() else None,
                shopify_order_year=shopify_order_year,
            )
        except Exception as e:
            msg = quote(str(e), safe="")
            return RedirectResponse(url=f"/?err={msg}", status_code=303)
    q = (
        f"ok=1&si={res.shopify.inserted}&ss={res.shopify.skipped}"
        f"&sli={res.shopify_lines.inserted}&sls={res.shopify_lines.skipped}"
        f"&oi={res.tiktok_orders.inserted}&os={res.tiktok_orders.skipped}"
        f"&pi={res.tiktok_payments.inserted}&ps={res.tiktok_payments.skipped}"
    )
    return RedirectResponse(url=f"/?{q}", status_code=303)


@app.get("/shopify/order/{shopify_order_id:int}", response_class=HTMLResponse)
def shopify_order_detail(request: Request, shopify_order_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    line_columns: list[str] = []
    line_rows: list[tuple] = []
    order: dict[str, object] = {}
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
        )
        if cur.fetchone() is None:
            return RedirectResponse("/", status_code=302)
        cur = conn.execute(
            "SELECT * FROM shopify_orders WHERE shopify_order_id = ?",
            (shopify_order_id,),
        )
        row = cur.fetchone()
        if not row or cur.description is None:
            return RedirectResponse("/", status_code=302)
        cols = [d[0] for d in cur.description]
        order = dict(zip(cols, row, strict=True))
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_order_line_items'",
        )
        if cur.fetchone() is not None:
            cur = conn.execute(
                """
                SELECT line_index, lineitem_quantity, lineitem_name, lineitem_price,
                  lineitem_compare_at_price, lineitem_sku, lineitem_fulfillment_status,
                  vendor, created_at, export_source
                FROM shopify_order_line_items
                WHERE shopify_order_id = ?
                ORDER BY line_index
                """,
                (shopify_order_id,),
            )
            line_columns = [d[0] for d in cur.description] if cur.description else []
            line_rows = cur.fetchall()
    finally:
        conn.close()
    display = order.get("order_label") or order.get("order_name") or str(shopify_order_id)
    order_fields: list[tuple[str, object]] = []
    for k, v in sorted(order.items(), key=lambda kv: kv[0]):
        if k in SHOPIFY_UI_DATE_KEYS:
            order_fields.append((k, _shopify_date_only_display(v)))
        else:
            order_fields.append((k, v))
    line_rows_fmt = line_rows
    if line_columns and line_rows and "created_at" in line_columns:
        ci = line_columns.index("created_at")
        line_rows_fmt = [
            tuple(_shopify_date_only_display(row[i]) if i == ci else row[i] for i in range(len(row)))
            for row in line_rows
        ]
    return templates.TemplateResponse(
        request,
        "shopify_order_detail.html",
        {
            "shopify_order_id": shopify_order_id,
            "display_name": display,
            "order_fields": order_fields,
            "line_columns": line_columns,
            "line_rows": line_rows_fmt,
        },
    )


@app.get("/browse/{table}", response_class=HTMLResponse)
def browse(request: Request, table: str, page: int = 1, page_size: int = 50):
    allowed = {
        "shopify_orders",
        "shopify_order_line_items",
        "tiktok_order_details",
        "tiktok_payments",
        "reconciliation_orders",
        "reconciliation_detail",
        "bank_transactions",
        "receipts",
    }
    if table not in allowed:
        return RedirectResponse("/", status_code=302)
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    page = max(1, page)
    page_size = min(200, max(10, page_size))
    offset = (page - 1) * page_size
    query = (request.query_params.get("q") or "").strip()
    shopify_has_next: bool | None = None
    line_items_has_next: bool | None = None
    tiktok_has_next: bool | None = None
    recon_has_next: bool | None = None
    try:
        if table == "bank_transactions":
            cols, rows = _fetch_bank_transactions_page(
                db, limit=page_size, offset=offset, query=query
            )
        elif table == "shopify_orders":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            order_q = (request.query_params.get("order_q") or "").strip()
            total_min_raw = (request.query_params.get("total_min") or "").strip()
            total_max_raw = (request.query_params.get("total_max") or "").strip()
            wy = get_work_year_from_request(request)
            if (
                not browse_skip_work_year_cookie(request)
                and wy is not None
                and not from_date
                and not to_date
                and not order_q
                and not total_min_raw
                and not total_max_raw
            ):
                from_date = f"{wy:04d}-01-01"
                to_date = f"{wy:04d}-12-31"
            t_min = _parse_optional_float(total_min_raw)
            t_max = _parse_optional_float(total_max_raw)
            if t_min is not None and t_max is not None and t_min > t_max:
                t_min, t_max = t_max, t_min
            cols, rows, shopify_has_next = _fetch_shopify_orders_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_search=order_q or None,
                total_min=t_min,
                total_max=t_max,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        elif table == "shopify_order_line_items":
            order_q_li = (request.query_params.get("order_q") or "").strip()
            cols, rows, line_items_has_next = _fetch_shopify_line_items_browse(
                db,
                limit=page_size,
                offset=offset,
                order_search=order_q_li or None,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        elif table == "tiktok_order_details":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            order_q = (request.query_params.get("order_q") or "").strip()
            total_min_raw = (request.query_params.get("total_min") or "").strip()
            total_max_raw = (request.query_params.get("total_max") or "").strip()
            wy = get_work_year_from_request(request)
            if (
                not browse_skip_work_year_cookie(request)
                and wy is not None
                and not from_date
                and not to_date
                and not order_q
                and not total_min_raw
                and not total_max_raw
            ):
                from_date = f"{wy:04d}-01-01"
                to_date = f"{wy:04d}-12-31"
            t_min = _parse_optional_float(total_min_raw)
            t_max = _parse_optional_float(total_max_raw)
            if t_min is not None and t_max is not None and t_min > t_max:
                t_min, t_max = t_max, t_min
            cols, rows, tiktok_has_next = _fetch_tiktok_orders_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_search=order_q or None,
                total_min=t_min,
                total_max=t_max,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        elif table == "reconciliation_orders":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            order_year: int | None = None
            oy_raw = (request.query_params.get("order_year") or "").strip()
            if oy_raw:
                try:
                    y = int(oy_raw)
                    if 1990 <= y <= 2100:
                        order_year = y
                except ValueError:
                    pass
            wy = get_work_year_from_request(request)
            if (
                not browse_skip_work_year_cookie(request)
                and wy is not None
                and order_year is None
                and not from_date
                and not to_date
            ):
                order_year = wy
            cols, rows, recon_has_next = _fetch_reconciliation_orders_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_year=order_year,
            )
        else:
            cols, rows = fetch_table_page(
                db,
                table,
                limit=page_size,
                offset=offset,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        if table == "bank_transactions":
            rename_map = {
                "booking_date": "data_contabile",
                "value_date": "data_valuta",
            }
            original_cols = list(cols)
            cols = [rename_map.get(c, c) for c in cols]
            date_indexes = [i for i, c in enumerate(original_cols) if c in {"booking_date", "value_date"}]
            if date_indexes:
                rows = [
                    tuple(_format_iso_date_to_it(cell) if i in date_indexes else cell for i, cell in enumerate(row))
                    for row in rows
                ]
    except Exception as e:
        _log.exception("fetch_table_page failed table=%s", table)
        msg = quote(str(e), safe="")
        return RedirectResponse(url=f"/?err={msg}", status_code=303)
    if table == "bank_transactions":
        bank_rows: list[dict[str, object]] = []
        for row in rows:
            rec = dict(zip(cols, row))
            bank_rows.append(
                {
                    "progressivo": rec.get("progressivo"),
                    "id": rec.get("id"),
                    "data_contabile": rec.get("data_contabile"),
                    "data_valuta": rec.get("data_valuta"),
                    "statement_period": rec.get("statement_period"),
                    "description": rec.get("description"),
                    "debit": rec.get("debit"),
                    "credit": rec.get("credit"),
                    "reconcile_ref": rec.get("reconcile_ref") or "",
                }
            )
        return templates.TemplateResponse(
            request,
            "bank_transactions.html",
            {
                "rows": bank_rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": len(rows) >= page_size,
                "q": query,
            },
        )
    if table == "shopify_orders":
        wy = get_work_year_from_request(request)
        from_date_q = (request.query_params.get("from_date") or "").strip()
        to_date_q = (request.query_params.get("to_date") or "").strip()
        order_q = (request.query_params.get("order_q") or "").strip()
        total_min_q = (request.query_params.get("total_min") or "").strip()
        total_max_q = (request.query_params.get("total_max") or "").strip()
        if (
            not browse_skip_work_year_cookie(request)
            and wy is not None
            and not from_date_q
            and not to_date_q
            and not order_q
            and not total_min_q
            and not total_max_q
        ):
            from_date_q = f"{wy:04d}-01-01"
            to_date_q = f"{wy:04d}-12-31"
        fp: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp["from_date"] = from_date_q
        if to_date_q:
            fp["to_date"] = to_date_q
        if order_q:
            fp["order_q"] = order_q
        if total_min_q:
            fp["total_min"] = total_min_q
        if total_max_q:
            fp["total_max"] = total_max_q
        shopify_filter_qs = urlencode(fp)
        has_filters = bool(
            from_date_q or to_date_q or order_q or total_min_q or total_max_q
        )
        return templates.TemplateResponse(
            request,
            "shopify_orders_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": shopify_has_next if shopify_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "order_q": order_q,
                "total_min": total_min_q,
                "total_max": total_max_q,
                "shopify_filter_qs": shopify_filter_qs,
                "has_filters": has_filters,
                "work_year": wy,
            },
        )
    if table == "shopify_order_line_items":
        order_q_li = (request.query_params.get("order_q") or "").strip()
        fp_li: dict[str, str] = {"page_size": str(page_size)}
        if order_q_li:
            fp_li["order_q"] = order_q_li
        line_filter_qs = urlencode(fp_li)
        has_li_filters = bool(order_q_li)
        return templates.TemplateResponse(
            request,
            "shopify_line_items_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": line_items_has_next if line_items_has_next is not None else False,
                "order_q": order_q_li,
                "line_filter_qs": line_filter_qs,
                "has_filters": has_li_filters,
            },
        )
    if table == "tiktok_order_details":
        wy = get_work_year_from_request(request)
        from_date_q = (request.query_params.get("from_date") or "").strip()
        to_date_q = (request.query_params.get("to_date") or "").strip()
        order_q = (request.query_params.get("order_q") or "").strip()
        total_min_q = (request.query_params.get("total_min") or "").strip()
        total_max_q = (request.query_params.get("total_max") or "").strip()
        if (
            not browse_skip_work_year_cookie(request)
            and wy is not None
            and not from_date_q
            and not to_date_q
            and not order_q
            and not total_min_q
            and not total_max_q
        ):
            from_date_q = f"{wy:04d}-01-01"
            to_date_q = f"{wy:04d}-12-31"
        fp_tt: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp_tt["from_date"] = from_date_q
        if to_date_q:
            fp_tt["to_date"] = to_date_q
        if order_q:
            fp_tt["order_q"] = order_q
        if total_min_q:
            fp_tt["total_min"] = total_min_q
        if total_max_q:
            fp_tt["total_max"] = total_max_q
        tiktok_filter_qs = urlencode(fp_tt)
        has_tt_filters = bool(
            from_date_q or to_date_q or order_q or total_min_q or total_max_q
        )
        return templates.TemplateResponse(
            request,
            "tiktok_order_details_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": tiktok_has_next if tiktok_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "order_q": order_q,
                "total_min": total_min_q,
                "total_max": total_max_q,
                "tiktok_filter_qs": tiktok_filter_qs,
                "has_filters": has_tt_filters,
                "work_year": wy,
            },
        )
    if table == "reconciliation_orders":
        wy = get_work_year_from_request(request)
        from_date_q = (request.query_params.get("from_date") or "").strip()
        to_date_q = (request.query_params.get("to_date") or "").strip()
        order_year_q = (request.query_params.get("order_year") or "").strip()
        if (
            not browse_skip_work_year_cookie(request)
            and wy is not None
            and not order_year_q
            and not from_date_q
            and not to_date_q
        ):
            order_year_q = str(wy)
        fp2: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp2["from_date"] = from_date_q
        if to_date_q:
            fp2["to_date"] = to_date_q
        if order_year_q:
            fp2["order_year"] = order_year_q
        recon_filter_qs = urlencode(fp2)
        has_recon_filters = bool(from_date_q or to_date_q or order_year_q)
        return templates.TemplateResponse(
            request,
            "reconciliation_orders_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": recon_has_next if recon_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "order_year": order_year_q,
                "recon_filter_qs": recon_filter_qs,
                "has_filters": has_recon_filters,
                "work_year": wy,
            },
        )
    return templates.TemplateResponse(
        request,
        "browse.html",
        {
            "table": table,
            "columns": cols,
            "rows": rows,
            "page": page,
            "page_size": page_size,
            "has_prev": page > 1,
            "has_next": len(rows) >= page_size,
        },
    )


@app.post("/bank/update-refs-bulk")
async def bank_update_refs_bulk(request: Request):
    form = await request.form()
    page = max(1, int(form.get("page") or 1))
    page_size = min(200, max(10, int(form.get("page_size") or 50)))
    q = str(form.get("q") or "")
    db = _db_path()
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            for key, value in form.items():
                if not isinstance(key, str) or not key.startswith("ref_"):
                    continue
                try:
                    tx_id = int(key[4:])
                except ValueError:
                    continue
                val = str(value).strip() if value is not None else ""
                conn.execute(
                    "UPDATE bank_transactions SET reconcile_ref = ? WHERE id = ?",
                    (val or None, tx_id),
                )
            conn.commit()
        finally:
            conn.close()
    q_enc = quote(q, safe="")
    return RedirectResponse(
        url=f"/browse/bank_transactions?page={page}&page_size={page_size}&q={q_enc}",
        status_code=303,
    )


@app.get("/bank/print", response_class=HTMLResponse)
def bank_print(request: Request, q: str = ""):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    raw_rows = _fetch_bank_transactions_print(db, query=q.strip())
    rows: list[dict[str, object]] = []
    for r in raw_rows:
        rows.append(
            {
                "progressivo": r["progressivo"],
                "data_contabile": _format_iso_date_to_it(r["booking_date"]),
                "data_valuta": _format_iso_date_to_it(r["value_date"]),
                "statement_period": r["statement_period"],
                "description": r["description"],
                "debit": r["debit"],
                "credit": r["credit"],
                "reconcile_ref": r["reconcile_ref"] or "",
            }
        )
    return templates.TemplateResponse(
        request,
        "bank_print.html",
        {
            "rows": rows,
            "q": q.strip(),
            "generated_at": datetime.now().strftime("%d/%m/%Y %H:%M"),
        },
    )
