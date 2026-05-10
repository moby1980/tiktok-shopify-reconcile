from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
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
            qpat = f"%{order_search.strip()}%"
            where_parts.append(
                "("
                f"CAST({quote_ident('shopify_order_id')} AS TEXT) LIKE ? OR "
                f"COALESCE({quote_ident('order_label')},'') LIKE ? OR "
                f"COALESCE({quote_ident('order_name')},'') LIKE ?"
                ")"
            )
            params.extend([qpat, qpat, qpat])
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
                sd = str(r[col_idx["order_date"]]).strip()
                if len(sd) >= 10 and sd[4] == "-" and sd[7] == "-":
                    d_disp = str(_format_iso_date_to_it(sd[:10]))
            if not d_disp and "order_created_at" in col_idx and r[col_idx["order_created_at"]]:
                s = str(r[col_idx["order_created_at"]]).strip()
                if len(s) >= 10 and s[4] == "-" and s[7] == "-":
                    d_disp = str(_format_iso_date_to_it(s[:10]))
            rest_vals_list: list[object] = []
            for c in rest:
                val = r[col_idx[c]]
                if c in SHOPIFY_UI_DATE_KEYS:
                    val = _shopify_date_only_display(val)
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
        },
    )


@app.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request):
    return templates.TemplateResponse(request, "upload.html", {})


@app.post("/upload")
async def upload_post(
    request: Request,
    shopify: UploadFile = File(...),
    tiktok: UploadFile | None = File(None),
    order_sheet: str | None = Form(None),
    payments_sheet: str | None = Form(None),
    order_year: str | None = Form("0"),
):
    db = _db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    suffix_csv = Path(shopify.filename or "shopify.csv").suffix or ".csv"
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        shop_path = tdir / f"shopify{suffix_csv}"
        shop_path.write_bytes(await shopify.read())
        ttk_path: Path | None = None
        if tiktok is not None:
            ttk_name = (tiktok.filename or "").strip()
            ttk_bytes = await tiktok.read()
            if ttk_name and ttk_bytes:
                suffix_xlsx = Path(ttk_name).suffix or ".xlsx"
                ttk_path = tdir / f"tiktok{suffix_xlsx}"
                ttk_path.write_bytes(ttk_bytes)
        oy_raw = (order_year or "").strip()
        try:
            y = int(oy_raw) if oy_raw != "" else 0
            shopify_order_year = None if y == 0 else y
        except ValueError:
            shopify_order_year = None
        try:
            res = run_import(
                shopify_csv=[shop_path],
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
        else:
            cols, rows = fetch_table_page(
                db,
                table,
                limit=page_size,
                offset=offset,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        if table == "shopify_order_line_items" and cols and rows:
            for i, col_name in enumerate(cols):
                if col_name == "created_at":
                    rows = [
                        tuple(
                            _shopify_date_only_display(row[j]) if j == i else row[j]
                            for j in range(len(row))
                        )
                        for row in rows
                    ]
                    break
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
        from_date_q = (request.query_params.get("from_date") or "").strip()
        to_date_q = (request.query_params.get("to_date") or "").strip()
        order_q = (request.query_params.get("order_q") or "").strip()
        total_min_q = (request.query_params.get("total_min") or "").strip()
        total_max_q = (request.query_params.get("total_max") or "").strip()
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
