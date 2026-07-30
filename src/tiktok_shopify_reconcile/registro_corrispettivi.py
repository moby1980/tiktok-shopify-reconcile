"""Registro corrispettivi mensile (Excel) da ordini Shopify."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_build import _iso_to_display
from tiktok_shopify_reconcile.receipt_regiva import build_regiva_rank_map, order_date_sql_expr
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shopify_order_incasso import (
    ShopifyOrderIncassoIndex,
    is_shopify_order_cancelled,
    is_shopify_order_effectively_zero,
    is_shopify_zero_virtual_no_shipping,
)

VAT_RATE_22 = 1.22


class _RegistroColumn:
    __slots__ = (
        "header",
        "key",
        "preview_header",
        "amount",
        "optional_vat",
        "width",
        "always",
        "summary_key",
    )

    def __init__(
        self,
        header: str,
        key: str,
        *,
        preview_header: str | None = None,
        amount: bool = False,
        optional_vat: bool = False,
        width: int = 12,
        always: bool = False,
        summary_key: str | None = None,
    ) -> None:
        self.header = header
        self.key = key
        self.preview_header = preview_header
        self.amount = amount
        self.optional_vat = optional_vat
        self.width = width
        self.always = always
        self.summary_key = summary_key


REGISTRO_COLUMNS: tuple[_RegistroColumn, ...] = (
    _RegistroColumn("Data", "date_display", always=True),
    _RegistroColumn("N.Ordine", "order_label", always=True),
    _RegistroColumn("N. Ricevuta", "regiva_number", always=True),
    _RegistroColumn(
        "Corrispettivi imponibili",
        "imponibile",
        preview_header="Imponibile",
        amount=True,
        always=True,
        width=20,
        summary_key="total_imponibile",
    ),
    _RegistroColumn(
        "IVA 22%",
        "iva22",
        amount=True,
        optional_vat=True,
        summary_key="total_iva22",
    ),
    _RegistroColumn("IVA 10%", "iva10", amount=True, optional_vat=True),
    _RegistroColumn("IVA 5%", "iva5", amount=True, optional_vat=True),
    _RegistroColumn("IVA 4%", "iva4", amount=True, optional_vat=True),
    _RegistroColumn(
        "Esenti/Non imponibili",
        "esenti",
        preview_header="Esenti",
        amount=True,
        optional_vat=True,
        width=22,
    ),
    _RegistroColumn(
        "Totale corrispettivi",
        "totale",
        preview_header="Totale",
        amount=True,
        always=True,
        width=18,
        summary_key="total_eur",
    ),
    _RegistroColumn(
        "Fattura (s/n)",
        "invoice",
        preview_header="Fattura",
        always=True,
        width=14,
    ),
)

HEADERS = [col.header for col in REGISTRO_COLUMNS]

MONTH_NAMES = {
    1: "Gennaio",
    2: "Febbraio",
    3: "Marzo",
    4: "Aprile",
    5: "Maggio",
    6: "Giugno",
    7: "Luglio",
    8: "Agosto",
    9: "Settembre",
    10: "Ottobre",
    11: "Novembre",
    12: "Dicembre",
}

def registro_corrispettivi_filename(year: int) -> str:
    return f"registro_corrispettivi_{year}.xlsx"


def split_vat_22(total: float) -> tuple[float, float]:
    """Split order total (VAT included at 22%) into imponibile and IVA."""
    imponibile = round(total / VAT_RATE_22, 2)
    iva22 = round(total - imponibile, 2)
    return imponibile, iva22


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r[1] for r in rows}


def _format_eur(amount: float | None) -> str:
    if amount is None:
        return ""
    return f"€ {amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _format_invoice_flag(invoice_year: int | None, invoice_number: int | None) -> str:
    if invoice_year and invoice_number:
        return "Si"
    return "No"


def _should_exclude(row: sqlite3.Row) -> tuple[bool, str]:
    fs = row["financial_status"]
    if is_shopify_order_cancelled(financial_status=fs):
        return True, "cancelled"
    if is_shopify_order_effectively_zero(row["total_sales"]):
        shipping_amount = row["shipping_amount"] if "shipping_amount" in row.keys() else None
        shipping_method = row["shipping_method"] if "shipping_method" in row.keys() else None
        if is_shopify_zero_virtual_no_shipping(
            total_sales=row["total_sales"],
            shipping_amount=shipping_amount,
            shipping_method=shipping_method,
        ):
            return True, "zero_virtual"
        return True, "zero_total"
    return False, ""


def fetch_rows(conn: sqlite3.Connection, year: int) -> tuple[list[dict], dict]:
    receipt_cols = _table_columns(conn, "receipts")
    has_invoice = "invoice_year" in receipt_cols and "invoice_number" in receipt_cols

    date_expr = order_date_sql_expr()
    select_invoice = ""
    if has_invoice:
        select_invoice = ", r.invoice_year, r.invoice_number"

    sql = f"""
    SELECT
      s.shopify_order_id,
      COALESCE(s.order_label, s.order_name, '#' || s.shopify_order_id) AS order_label,
      s.total_sales,
      s.financial_status,
      s.payment_method,
      s.paid_at,
      s.shipping_amount,
      s.shipping_method,
      s.reg_iva AS order_reg_iva,
      substr({date_expr}, 1, 10) AS order_date_iso,
      r.id AS receipt_id,
      r.regiva_year,
      r.regiva_number
      {select_invoice}
    FROM shopify_orders s
    LEFT JOIN receipts r ON r.shopify_order_id = s.shopify_order_id
    WHERE substr({date_expr}, 1, 4) = ?
      AND {date_expr} IS NOT NULL
      AND TRIM({date_expr}) != ''
    ORDER BY order_date_iso ASC, s.shopify_order_id ASC
    """
    raw = conn.execute(sql, (str(year),)).fetchall()

    rank_map = build_regiva_rank_map(conn, year)
    included: list[dict] = []
    stats = {
        "year": year,
        "total_orders": len(raw),
        "excluded_cancelled": 0,
        "excluded_zero": 0,
        "excluded_zero_virtual": 0,
        "with_receipt_regiva": 0,
        "with_rank_only": 0,
        "with_invoice": 0,
        "senza_incasso": 0,
        "pn_giustificato": 0,
    }

    for row in raw:
        excluded, reason = _should_exclude(row)
        if excluded:
            if reason == "cancelled":
                stats["excluded_cancelled"] += 1
            elif reason == "zero_virtual":
                stats["excluded_zero_virtual"] += 1
            else:
                stats["excluded_zero"] += 1
            continue

        oid = int(row["shopify_order_id"])
        regiva_n = row["regiva_number"]
        regiva_source = "receipt"
        if regiva_n is None:
            regiva_n = rank_map.get(oid)
            regiva_source = "rank"
            if regiva_n is not None:
                stats["with_rank_only"] += 1
        else:
            stats["with_receipt_regiva"] += 1

        inv_y = row["invoice_year"] if has_invoice else None
        inv_n = row["invoice_number"] if has_invoice else None
        invoice_flag = _format_invoice_flag(inv_y, inv_n)
        if invoice_flag == "Si":
            stats["with_invoice"] += 1

        iso = str(row["order_date_iso"] or "")[:10]
        month = int(iso[5:7]) if len(iso) >= 7 else 0
        total = float(row["total_sales"]) if row["total_sales"] is not None else 0.0
        imponibile, iva22 = split_vat_22(total)

        order_reg = ""
        try:
            order_reg = str(row["order_reg_iva"] or "").strip()
        except (KeyError, IndexError):
            order_reg = ""

        included.append(
            {
                "month": month,
                "date_display": _iso_to_display(iso),
                "order_label": row["order_label"],
                "regiva_number": regiva_n,
                "regiva_source": regiva_source,
                "imponibile": imponibile,
                "iva22": iva22,
                "totale": total,
                "total_sales": total,
                "invoice": invoice_flag,
                "shopify_order_id": oid,
                "financial_status": row["financial_status"],
                "payment_method": row["payment_method"],
                "paid_at": row["paid_at"],
                "reg_iva": order_reg,
                "order_date_iso": iso,
                "senza_incasso": False,
            }
        )

    if included:
        idx = ShopifyOrderIncassoIndex.load(conn, included)
        for r in included:
            flag = idx.senza_incasso(r)
            r["senza_incasso"] = flag
            r["pn_giustificato"] = idx.is_pn_giustificato(r)
            if flag:
                stats["senza_incasso"] += 1
            if r["pn_giustificato"]:
                stats["pn_giustificato"] = int(stats.get("pn_giustificato") or 0) + 1

    return included, stats


def _column_has_data(rows: list[dict], key: str) -> bool:
    return any(r.get(key) for r in rows)


def active_registro_columns(rows: list[dict]) -> list[_RegistroColumn]:
    """Columns for Excel export and web preview; optional VAT columns only if populated."""
    active: list[_RegistroColumn] = []
    for col in REGISTRO_COLUMNS:
        if col.always or (col.optional_vat and _column_has_data(rows, col.key)):
            active.append(col)
    return active


def export_headers(rows: list[dict]) -> list[str]:
    return [col.header for col in active_registro_columns(rows)]


def registro_preview_columns(rows: list[dict]) -> list[dict[str, object]]:
    return [
        {
            "header": col.preview_header or col.header,
            "key": col.key,
            "amount": col.amount,
            "summary_key": col.summary_key,
        }
        for col in active_registro_columns(rows)
    ]


def registro_corrispettivi_summary(rows: list[dict], stats: dict) -> dict[str, object]:
    months = {r["month"] for r in rows if r.get("month")}
    invoices = [r for r in rows if r.get("invoice") == "Si"]
    senza = int(stats.get("senza_incasso") or 0)
    if not senza:
        senza = sum(1 for r in rows if r.get("senza_incasso"))
    return {
        "count": len(rows),
        "total_eur": sum(r.get("totale") or 0 for r in rows),
        "total_imponibile": sum(r.get("imponibile") or 0 for r in rows),
        "total_iva22": sum(r.get("iva22") or 0 for r in rows),
        "months_with_data": len(months),
        "invoices_count": len(invoices),
        "senza_incasso_count": senza,
        "pn_giustificato_count": int(stats.get("pn_giustificato") or 0)
        or sum(1 for r in rows if r.get("pn_giustificato")),
        "stats": stats,
    }


def _format_cell(r: dict, col: _RegistroColumn) -> object:
    if col.key == "regiva_number":
        regiva_n = r.get("regiva_number")
        return regiva_n if regiva_n is not None else ""
    if col.amount:
        value = r.get(col.key)
        if value is None or value == "":
            return ""
        return _format_eur(float(value))
    return r.get(col.key, "")


def _row_to_sheet_values(r: dict, columns: list[_RegistroColumn]) -> list[object]:
    return [_format_cell(r, col) for col in columns]


def _month_footer_values(month_rows: list[dict], columns: list[_RegistroColumn]) -> list[object]:
    values: list[object] = []
    for col in columns:
        if col.key == "date_display" or col.key == "order_label":
            values.append("")
        elif col.key == "regiva_number":
            values.append("Totale mese")
        elif col.key == "invoice":
            values.append(f"{len(month_rows)} operazioni")
        elif col.amount:
            total = sum(float(r.get(col.key) or 0) for r in month_rows)
            values.append(_format_eur(total) if total else "")
        else:
            values.append("")
    return values


def build_workbook_bytes(
    rows: list[dict],
    _stats: dict,
    year: int,
) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="4472C4")
    month_fill = PatternFill("solid", fgColor="D9E1F2")
    columns = active_registro_columns(rows)
    headers = [col.header for col in columns]

    by_month: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        by_month[r["month"]].append(r)

    for month in range(1, 13):
        title = f"{MONTH_NAMES[month][:3]}-{year}"
        ws = wb.create_sheet(title=title)
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center")

        month_rows = by_month.get(month, [])
        if not month_rows:
            ws.append(["—", "", "Nessun corrispettivo nel mese"] + [""] * (len(headers) - 3))
            continue

        for r in month_rows:
            ws.append(_row_to_sheet_values(r, columns))

        ws.append([])
        ws.append(_month_footer_values(month_rows, columns))
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=ws.max_row, column=col_idx)
            cell.font = Font(bold=True)
            if col_idx <= 3:
                cell.fill = month_fill

        for i, col in enumerate(columns, 1):
            ws.column_dimensions[get_column_letter(i)].width = col.width

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def load_registro_corrispettivi(db_path: Path, year: int) -> tuple[list[dict], dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_shopify_table(conn)
        ensure_extended_schema(conn)
        return fetch_rows(conn, year)
    finally:
        conn.close()


def export_registro_corrispettivi_bytes(db_path: Path, year: int) -> bytes:
    rows, stats = load_registro_corrispettivi(db_path, year)
    return build_workbook_bytes(rows, stats, year)


def export_registro_corrispettivi_to_path(
    db_path: Path,
    year: int,
    out_path: Path,
) -> dict[str, object]:
    rows, stats = load_registro_corrispettivi(db_path, year)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(build_workbook_bytes(rows, stats, year))
    return registro_corrispettivi_summary(rows, stats)
