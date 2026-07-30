"""Pattern LIKE per ricerche browse (importi con virgola o punto, date IT)."""

from __future__ import annotations

import re
from typing import Literal

StatementChannel = Literal["bank", "paypal", "credit_card"]


def browse_search_like_patterns(query: str) -> list[str]:
    """
    Varianti LIKE ``%…%`` per una stringa di ricerca.

    Per importi accetta sia ``30,40`` sia ``30.4`` / ``30.40`` (formato DB SQLite).
    Per date accetta ``07/05/2025`` e aggiunge anche ``2025-05-07``.
    """
    q = (query or "").strip()
    if not q:
        return []

    seen: set[str] = set()
    out: list[str] = []

    def add(text: str) -> None:
        pat = f"%{text}%"
        if pat not in seen:
            seen.add(pat)
            out.append(pat)

    add(q)
    if "," in q:
        add(q.replace(",", "."))
    if "." in q:
        add(q.replace(".", ","))

    date_m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", q)
    if date_m:
        day, month, year = date_m.groups()
        y = int(year)
        if y < 100:
            y += 2000
        iso = f"{y:04d}-{int(month):02d}-{int(day):02d}"
        add(iso)
        add(f"{int(day):02d}/{int(month):02d}/{y:04d}")
        add(f"{int(day)}/{int(month)}/{y:04d}")

    try:
        val = float(q.replace(",", "."))
    except ValueError:
        return out

    add(str(val))
    if val == int(val):
        add(str(int(val)))
    else:
        add(f"{val:.2f}")
        add(f"{val:.2f}".replace(".", ","))
        compact = format(val, "f").rstrip("0").rstrip(".")
        if compact:
            add(compact)
            if "." in compact:
                add(compact.replace(".", ","))
    return out


def sql_like_any(expr: str, patterns: list[str]) -> tuple[str, list[str]]:
    """``expr LIKE ? OR expr LIKE ? …``"""
    if not patterns:
        return "0", []
    if len(patterns) == 1:
        return f"{expr} LIKE ?", patterns
    return "(" + " OR ".join(f"{expr} LIKE ?" for _ in patterns) + ")", list(patterns)


def sql_date_it(col: str) -> str:
    """Data ISO yyyy-mm-dd → gg/mm/aaaa (come in tabella web)."""
    return (
        f"CASE WHEN length(COALESCE({col}, '')) >= 10 AND substr({col}, 5, 1) = '-' "
        f"THEN substr({col}, 9, 2) || '/' || substr({col}, 6, 2) || '/' || substr({col}, 1, 4) "
        f"ELSE COALESCE({col}, '') END"
    )


def _txt(col: str) -> str:
    return f"CAST(COALESCE({col}, '') AS TEXT)"


def _num(col: str) -> str:
    return f"CAST(COALESCE({col}, '') AS TEXT)"


def bank_statement_search_exprs() -> list[str]:
    """Campi ricercabili banca (tutte le colonne tabella + metadati)."""
    return [
        _txt("id"),
        "booking_date",
        "value_date",
        sql_date_it("booking_date"),
        sql_date_it("value_date"),
        _txt("statement_period"),
        _txt("description"),
        _num("debit"),
        _num("credit"),
        _txt("reconcile_ref"),
        _txt("reg_iva"),
        _txt("shopify_order_labels"),
        _txt("order_label"),
        _txt("tiktok_payment_ids"),
        _txt("shopify_payout_ids"),
        _num("tiktok_fee_amount"),
        _txt("source_pdf"),
        _txt("imported_at"),
        _txt("row_hash"),
    ]


def paypal_statement_search_exprs() -> list[str]:
    """Campi ricercabili PayPal (inclusi netto/tariffa calcolati in UI)."""
    net = "COALESCE(credit, debit, 0) + COALESCE(fee_amount, 0)"
    return [
        _txt("id"),
        "booking_date",
        "value_date",
        sql_date_it("booking_date"),
        sql_date_it("value_date"),
        _txt("description"),
        _num("debit"),
        _num("credit"),
        _num("fee_amount"),
        f"CAST(ROUND(ABS(COALESCE(fee_amount, 0)), 2) AS TEXT)",
        f"CAST(ROUND({net}, 2) AS TEXT)",
        _txt("transaction_event_code"),
        _txt("transaction_status"),
        _txt("invoice_id"),
        _txt("paypal_transaction_id"),
        _txt("custom_field"),
        _txt("payer_name"),
        _txt("currency"),
        _txt("reconcile_ref"),
        _txt("reg_iva"),
        _txt("shopify_order_labels"),
        _txt("shopify_order_ids"),
        _txt("is_payout_transfer"),
        _txt("source_sync"),
        _txt("imported_at"),
        _txt("row_hash"),
    ]


def credit_card_statement_search_exprs() -> list[str]:
    """Campi ricercabili carta (tutte le colonne tabella)."""
    return [
        _txt("id"),
        "operation_date",
        "booking_date",
        sql_date_it("operation_date"),
        sql_date_it("booking_date"),
        _txt("card_reference"),
        _txt("description"),
        _num("amount_eur"),
        _num("debit"),
        _num("credit"),
        _txt("currency_original"),
        _num("amount_original"),
        _num("commission"),
        _num("exchange_rate_eur"),
        _num("exchange_rate_usd"),
        _num("exchange_markup"),
        _txt("reconcile_ref"),
        _txt("reg_iva"),
        _txt("source_file"),
        _txt("imported_at"),
        _txt("row_hash"),
    ]


def _statement_search_exprs(channel: StatementChannel) -> list[str]:
    if channel == "bank":
        return bank_statement_search_exprs()
    if channel == "paypal":
        return paypal_statement_search_exprs()
    return credit_card_statement_search_exprs()


def statement_search_where(
    query: str,
    *,
    channel: StatementChannel,
) -> tuple[str, list[str]]:
    """WHERE clause OR sui campi visibili del canale (banca / PayPal / carta)."""
    patterns = browse_search_like_patterns(query)
    if not patterns:
        return "0", []
    clauses: list[str] = []
    params: list[str] = []
    for expr in _statement_search_exprs(channel):
        clause, p = sql_like_any(expr, patterns)
        clauses.append(clause)
        params.extend(p)
    return "(" + " OR ".join(clauses) + ")", params
