"""Suggerimenti ordine Shopify per bonifici in entrata non abbinate."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from datetime import date, timedelta

from tiktok_shopify_reconcile.database import ensure_shopify_table

# Bonifici piattaforma (PayPal, Stripe, …): non sono pagamenti cliente privato.
_PLATFORM_MARKERS = (
    "PAYPAL",
    "STRIPE",
    "GOOGLE",
    "SHOPIFY",
    "TIKTOK",
    "KLARNA",
    "AMAZON",
    "CRONO S.R.L",
)

_RE_BONIFICO_SPACED = re.compile(
    r"^BONIFICO\s+DA\s+(.+?)\s+DA\s+[A-Z0-9]{8,}",
    re.IGNORECASE,
)
_RE_BONIFICO_COMPACT = re.compile(
    r"^BONIFICODA(.+?)DA[A-Z0-9]{8,}",
    re.IGNORECASE,
)


def _normalize_name(text: str) -> str:
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^A-Za-z0-9 ]+", " ", s)
    return " ".join(s.upper().split())


def _name_tokens(text: str) -> set[str]:
    return {t for t in _normalize_name(text).split() if len(t) >= 2}


def is_private_incoming_bonifico(description: object) -> bool:
    """True se descrizione banca è bonifico in entrata da persona/azienda (non piattaforma)."""
    raw = str(description or "").strip()
    if not raw:
        return False
    compact = re.sub(r"\s+", "", raw).upper()
    if not compact.startswith("BONIFICO"):
        return False
    if compact.startswith("BONIFICOA"):
        return False
    if "DALL'ESTERO" in compact or compact.startswith("BONIFICODALL"):
        return False
    if not (compact.startswith("BONIFICODA") or " BONIFICO DA " in f" {raw.upper()} "):
        return False
    upper = raw.upper()
    return not any(marker in upper for marker in _PLATFORM_MARKERS)


def extract_bonifico_payer_name(description: object) -> str:
    """Estrae il nome ordinante da «BONIFICO DA … DA BIC …»."""
    raw = str(description or "").strip()
    if not raw:
        return ""
    spaced = re.sub(r"\s+", " ", raw).strip()
    m = _RE_BONIFICO_SPACED.match(spaced)
    if m:
        return m.group(1).strip()
    compact = re.sub(r"\s+", "", spaced).upper()
    m = _RE_BONIFICO_COMPACT.match(compact)
    if m:
        return m.group(1).strip()
    return ""


def _parse_booking_date(value: object) -> date | None:
    """ISO (yyyy-mm-dd) o data browse IT (dd/mm/yyyy)."""
    s = str(value or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    if len(s) >= 10 and s[2] == "/" and s[5] == "/":
        try:
            return date(int(s[6:10]), int(s[3:5]), int(s[0:2]))
        except ValueError:
            return None
    return None


def names_compliant_with_bonifico(payer: str, *order_names: str) -> bool:
    """Confronto token nome bonifico ↔ cliente/destinatario ordine."""
    payer_tokens = _name_tokens(payer)
    payer_compact = _normalize_name(payer).replace(" ", "")
    if not payer_tokens and not payer_compact:
        return False
    for raw in order_names:
        order_tokens = _name_tokens(raw)
        if not order_tokens:
            continue
        common = payer_tokens & order_tokens
        if len(common) >= 2:
            return True
        if len(payer_tokens) == 1 and len(order_tokens) == 1 and common:
            return True
        if payer_tokens and (payer_tokens <= order_tokens or order_tokens <= payer_tokens):
            return True
        if payer_compact and all(t in payer_compact for t in order_tokens):
            return True
    return False


def _shopify_order_date_sql() -> str:
    return "COALESCE(NULLIF(substr(order_date, 1, 10), ''), NULLIF(substr(paid_at, 1, 10), ''))"


def _bank_deposit_payment_filter() -> str:
    return """
      (
        LOWER(COALESCE(payment_method, '')) LIKE '%bank deposit%'
        OR LOWER(COALESCE(payment_method, '')) = 'manual'
        OR LOWER(COALESCE(payment_method, '')) LIKE '%bonific%'
      )
    """


def suggest_shopify_orders_for_bonifico(
    conn: sqlite3.Connection,
    *,
    credit: object,
    booking_date: object,
    description: object,
    amount_tolerance: float = 0.02,
    day_slack_before: int = 45,
    day_slack_after: int = 7,
) -> list[dict[str, object]]:
    """
    Ordini Shopify candidati: stesso importo + nome compatibile con descrizione bonifico.
    Solo suggerimento UI; non scrive nel DB.
    """
    if not is_private_incoming_bonifico(description):
        return []
    try:
        amount = float(credit)
    except (TypeError, ValueError):
        return []
    if amount <= 0:
        return []

    payer = extract_bonifico_payer_name(description)
    if not payer:
        return []

    bank_d = _parse_booking_date(booking_date)
    if bank_d is None:
        return []

    ensure_shopify_table(conn)
    date_expr = _shopify_order_date_sql()
    d_min = (bank_d - timedelta(days=day_slack_before)).isoformat()
    d_max = (bank_d + timedelta(days=day_slack_after)).isoformat()

    rows = conn.execute(
        f"""
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS lbl,
               total_sales,
               substr({date_expr}, 1, 10) AS odt,
               COALESCE(shipping_name, customer_name, '') AS cust
        FROM shopify_orders
        WHERE total_sales IS NOT NULL
          AND ABS(total_sales - ?) <= ?
          AND substr({date_expr}, 1, 10) >= ?
          AND substr({date_expr}, 1, 10) <= ?
          AND TRIM({date_expr}) != ''
          AND {_bank_deposit_payment_filter()}
        ORDER BY substr({date_expr}, 1, 10) DESC, shopify_order_id DESC
        """,
        (amount, amount_tolerance, d_min, d_max),
    ).fetchall()

    out: list[dict[str, object]] = []
    for sid, lbl, total, odt, cust in rows:
        if not names_compliant_with_bonifico(payer, str(cust or "")):
            continue
        out.append(
            {
                "shopify_order_id": int(sid),
                "order_label": str(lbl or ""),
                "customer_name": str(cust or ""),
                "order_date": str(odt or ""),
                "total_sales": float(total) if total is not None else amount,
            }
        )
    return out


def format_bonifico_order_suggestion(candidates: list[dict[str, object]]) -> str | None:
    """Testo compatto per hint sotto reg PN (es. ``#2097`` o ``#2097 · VS-1013``)."""
    if not candidates:
        return None
    labels: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        lbl = str(c.get("order_label") or "").strip()
        if not lbl or lbl in seen:
            continue
        seen.add(lbl)
        labels.append(lbl)
    if not labels:
        return None
    return " · ".join(labels)


def _regiva_display_for_order_label(
    conn: sqlite3.Connection,
    order_label: object,
) -> str | None:
    """Reg PN solo per etichetta ordine esatta (es. #2097), non prefissi di altri ordini."""
    from tiktok_shopify_reconcile.receipt_archive_import import format_regiva_pn

    lbl = str(order_label or "").strip()
    if not lbl:
        return None
    row = conn.execute(
        """
        SELECT regiva_number, COALESCE(payment_prefix, '')
        FROM receipt_regiva_index
        WHERE TRIM(order_label) = ? OR order_label GLOB ?
        ORDER BY CASE WHEN TRIM(order_label) = ? THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (lbl, f"{lbl}*", lbl),
    ).fetchone()
    if not row:
        return None
    return format_regiva_pn(row[1], row[0])


def regiva_suggest_for_bonifico_candidates(
    conn: sqlite3.Connection,
    candidates: list[dict[str, object]],
) -> str | None:
    """Reg IVA da indice ricevute archiviate (solo se registrata; solo UI)."""
    if not candidates:
        return None
    from tiktok_shopify_reconcile.receipt_archive_import import (
        format_regiva_pn,
        regiva_index_by_shopify_ids,
        suggest_regiva_for_bank_row,
    )

    labels = "|".join(
        lbl
        for lbl in dict.fromkeys(
            str(c.get("order_label") or "").strip() for c in candidates
        )
        if lbl
    )
    oids: list[int] = []
    for c in candidates:
        try:
            oid = int(c.get("shopify_order_id"))
        except (TypeError, ValueError):
            continue
        if oid not in oids:
            oids.append(oid)

    reconcile_ref = "|".join(f"SH:{oid}" for oid in oids) if oids else None
    suggested = suggest_regiva_for_bank_row(
        conn,
        reconcile_ref=reconcile_ref,
        shopify_order_labels=labels or None,
    )
    if suggested:
        return suggested

    for oid in oids:
        info = regiva_index_by_shopify_ids(conn, [oid]).get(oid)
        if info:
            return format_regiva_pn(info.get("payment_prefix"), info["regiva_number"])

    for c in candidates:
        lbl = str(c.get("order_label") or "").strip()
        if lbl:
            by_lbl = _regiva_display_for_order_label(conn, lbl)
            if by_lbl:
                return by_lbl

    return None


def bonifico_suggestion_detail(
    candidates: list[dict[str, object]],
    *,
    payer: str = "",
    regiva_display: str = "",
) -> str:
    parts: list[str] = []
    if payer:
        parts.append(f"Bonifico da: {payer}")
    if regiva_display:
        parts.append(f"reg PN: {regiva_display.replace('|', ' · ')}")
    for c in candidates[:5]:
        lbl = c.get("order_label")
        cust = c.get("customer_name")
        odt = c.get("order_date")
        amt = c.get("total_sales")
        line = f"{lbl}"
        if cust:
            line += f" ({cust})"
        if odt:
            line += f" · {odt}"
        if amt is not None:
            line += f" · €{float(amt):.2f}"
        parts.append(line)
    if len(candidates) > 5:
        parts.append(f"… +{len(candidates) - 5} altri")
    return " — ".join(parts)
