"""Suggerimenti reg PN su banca/PayPal da ordini GoodBarber (importo + data)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from tiktok_shopify_reconcile.receipt_archive_import import format_regiva_pn
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_AMOUNT_TOL = 0.02
_ORDER_DATE_BEFORE = 14
_ORDER_DATE_AFTER = 3
PaymentChannel = Literal["paypal", "bank"]


@dataclass
class GoodBarberPaymentMatch:
    order_num: int
    order_date: str
    total_eur: float
    customer: str
    regiva_display: str | None
    regiva_number: int | None


def _iso_date(value: object) -> str | None:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    if len(s) >= 10 and s[2] == "/" and s[5] == "/":
        try:
            return datetime.strptime(s[:10], "%d/%m/%Y").strftime("%Y-%m-%d")
        except ValueError:
            return None
    return None


def _float_credit(value: object) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def find_goodbarber_orders_for_payment(
    conn: sqlite3.Connection,
    *,
    credit: float,
    booking_date: str,
    limit: int = 3,
) -> list[GoodBarberPaymentMatch]:
    ensure_extended_schema(conn)
    bdate = booking_date[:10]
    rows = conn.execute(
        """
        SELECT
          order_num, order_date, total_eur,
          TRIM(COALESCE(customer_first_name, '') || ' ' || COALESCE(customer_last_name, '')),
          regiva_display, regiva_number
        FROM goodbarber_orders
        WHERE ABS(total_eur - ?) <= ?
          AND substr(order_date, 1, 10) >= date(?, ?)
          AND substr(order_date, 1, 10) <= date(?, ?)
        ORDER BY ABS(julianday(substr(order_date, 1, 10)) - julianday(?)) ASC,
                 order_num DESC
        LIMIT ?
        """,
        (
            credit,
            _AMOUNT_TOL,
            bdate,
            f"-{_ORDER_DATE_BEFORE} day",
            bdate,
            f"+{_ORDER_DATE_AFTER} day",
            bdate,
            max(1, limit),
        ),
    ).fetchall()
    out: list[GoodBarberPaymentMatch] = []
    for order_num, order_date, total, customer, disp, num in rows:
        out.append(
            GoodBarberPaymentMatch(
                order_num=int(order_num),
                order_date=str(order_date or "")[:10],
                total_eur=float(total),
                customer=str(customer or "").strip(),
                regiva_display=str(disp or "").strip() or None,
                regiva_number=int(num) if num is not None else None,
            )
        )
    return out


def _regiva_pn_for_channel(
    match: GoodBarberPaymentMatch,
    *,
    channel: PaymentChannel,
    bank_stripe: bool = False,
) -> str | None:
    disp = (match.regiva_display or "").strip()
    if disp and not disp[0].isdigit():
        return disp
    num = match.regiva_number
    if num is None and disp.isdigit():
        num = int(disp)
    if num is None:
        return disp or None
    if channel == "paypal":
        return format_regiva_pn("P", num) or disp or str(num)
    if bank_stripe:
        return format_regiva_pn("S", num) or disp or str(num)
    return format_regiva_pn("", num) or disp or str(num)


def format_goodbarber_order_hint(matches: list[GoodBarberPaymentMatch]) -> str | None:
    if not matches:
        return None
    parts = [f"GB #{m.order_num}" for m in matches[:3]]
    return " · ".join(parts)


def goodbarber_suggestion_detail(
    matches: list[GoodBarberPaymentMatch],
    *,
    regiva_display: str | None,
) -> str:
    if not matches:
        return ""
    m = matches[0]
    bits = [
        f"GoodBarber #{m.order_num}",
        m.order_date,
        f"€{m.total_eur:.2f}",
    ]
    if m.customer:
        bits.append(m.customer)
    if regiva_display:
        bits.append(f"reg PN {regiva_display}")
    if len(matches) > 1:
        bits.append(f"+{len(matches) - 1} altri")
    return " · ".join(bits)


def suggest_goodbarber_for_payment_row(
    conn: sqlite3.Connection,
    *,
    credit: object,
    booking_date: object,
    channel: PaymentChannel,
    description: object = None,
    is_payout_transfer: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """
    Da movimento banca/PayPal → (reg_pn_suggested, order_hint, detail).
    """
    if channel == "paypal" and is_payout_transfer:
        return None, None, None
    amount = _float_credit(credit)
    bdate = _iso_date(booking_date)
    if amount is None or not bdate:
        return None, None, None

    desc_u = str(description or "").upper()
    bank_stripe = channel == "bank" and "STRIPE" in desc_u

    matches = find_goodbarber_orders_for_payment(
        conn, credit=amount, booking_date=bdate, limit=3
    )
    if not matches:
        return None, None, None

    reg = _regiva_pn_for_channel(
        matches[0], channel=channel, bank_stripe=bank_stripe
    )
    hint = format_goodbarber_order_hint(matches)
    detail = goodbarber_suggestion_detail(matches, regiva_display=reg)
    return reg, hint, detail


def enrich_payment_rows_goodbarber_suggest(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
    *,
    channel: PaymentChannel,
) -> None:
    """Aggiunge reg_iva_suggested e hint GoodBarber se manca reg PN."""
    for row in rows:
        row.setdefault("goodbarber_order_suggested", "")
        row.setdefault("goodbarber_order_suggested_detail", "")
        if str(row.get("reg_iva") or "").strip():
            continue
        if str(row.get("reg_iva_suggested") or "").strip():
            continue
        reg, hint, detail = suggest_goodbarber_for_payment_row(
            conn,
            credit=row.get("credit"),
            booking_date=(
                row.get("booking_date_iso")
                or row.get("booking_date")
                or row.get("data_contabile")
            ),
            channel=channel,
            description=row.get("description"),
            is_payout_transfer=bool(row.get("is_payout_transfer")),
        )
        if reg:
            row["reg_iva_suggested"] = reg
        if hint:
            row["goodbarber_order_suggested"] = hint
            row["goodbarber_order_suggested_detail"] = detail or hint
