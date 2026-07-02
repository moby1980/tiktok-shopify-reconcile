"""Import ordini GoodBarber (export CSV app mobile) e abbinamento reg IVA."""

from __future__ import annotations

import csv
import hashlib
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_archive_import import format_regiva_pn
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

from tiktok_shopify_reconcile.goodbarber_stripe_match import rematch_goodbarber_payment_chain

_AMOUNT_TOL = 0.02
_DATE_WINDOW_BEFORE = 3
_DATE_WINDOW_AFTER = 45
_PAYMENT_WINDOW_BEFORE = 7
_PAYMENT_WINDOW_AFTER = 14


@dataclass
class GoodBarberOrderRow:
    goodbarber_order_id: str
    order_num: int
    order_date: str
    status: str | None
    email: str | None
    customer_first_name: str | None
    customer_last_name: str | None
    total_eur: float
    subtotal: float | None
    taxes: float | None
    shipping: float | None
    payment_mode: str | None
    invoice_num: str | None
    origin: str | None
    row_hash: str


@dataclass
class GoodBarberRegivaMatch:
    regiva_year: int | None = None
    regiva_number: int | None = None
    regiva_display: str | None = None
    match_method: str = "none"
    payment_hint: str | None = None


@dataclass
class GoodBarberImportSummary:
    rows_seen: int = 0
    inserted: int = 0
    updated: int = 0
    regiva_matched: int = 0
    regiva_unmatched: int = 0
    errors: list[str] = field(default_factory=list)


def _float(value: object) -> float | None:
    if value is None:
        return None
    s = str(value).strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _iso_date(value: object) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def goodbarber_order_labels(order_num: int) -> list[str]:
    n = int(order_num)
    return [f"#{n}", str(n), f"GB-{n}", f"GB #{n}"]


def _row_hash(order: GoodBarberOrderRow) -> str:
    payload = (
        f"{order.goodbarber_order_id}|{order.order_num}|{order.order_date}|"
        f"{order.total_eur:.4f}|{order.email or ''}"
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def parse_goodbarber_csv(path: Path) -> list[GoodBarberOrderRow]:
    path = path.resolve()
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=";")
        if not reader.fieldnames:
            raise ValueError("CSV GoodBarber vuoto o senza intestazione")
        out: list[GoodBarberOrderRow] = []
        for raw in reader:
            if not (raw.get("order_id") or "").strip():
                continue
            order_date = _iso_date(raw.get("date"))
            if not order_date:
                continue
            total = _float(raw.get("total"))
            if total is None:
                continue
            try:
                order_num = int(str(raw.get("order_num") or "").strip())
            except ValueError:
                continue
            row = GoodBarberOrderRow(
                goodbarber_order_id=str(raw.get("order_id")).strip(),
                order_num=order_num,
                order_date=order_date,
                status=(raw.get("status") or "").strip() or None,
                email=(raw.get("email") or "").strip() or None,
                customer_first_name=(raw.get("first_name") or "").strip() or None,
                customer_last_name=(raw.get("last_name") or "").strip() or None,
                total_eur=total,
                subtotal=_float(raw.get("subtotal")),
                taxes=_float(raw.get("taxes")),
                shipping=_float(raw.get("shipping")),
                payment_mode=(raw.get("payment_mode") or "").strip() or None,
                invoice_num=(raw.get("invoice_num") or "").strip() or None,
                origin=(raw.get("origin") or "").strip() or None,
                row_hash="",
            )
            row.row_hash = _row_hash(row)
            out.append(row)
    return out


def _lookup_index_by_labels(
    conn: sqlite3.Connection,
    *,
    regiva_year: int,
    order_num: int,
) -> tuple[int, str | None] | None:
    labels = goodbarber_order_labels(order_num)
    placeholders = ",".join("?" * len(labels))
    row = conn.execute(
        f"""
        SELECT regiva_number, COALESCE(payment_prefix, '')
        FROM receipt_regiva_index
        WHERE regiva_year = ? AND TRIM(order_label) IN ({placeholders})
        ORDER BY regiva_number DESC
        LIMIT 1
        """,
        (regiva_year, *labels),
    ).fetchone()
    if not row:
        return None
    return int(row[0]), str(row[1] or "")


def _lookup_index_by_amount_date(
    conn: sqlite3.Connection,
    *,
    regiva_year: int,
    order_date: str,
    total_eur: float,
) -> tuple[int, str | None, str] | None:
    row = conn.execute(
        """
        SELECT i.regiva_number, COALESCE(i.payment_prefix, ''), i.order_label
        FROM receipt_regiva_index i
        LEFT JOIN shopify_orders s ON s.shopify_order_id = i.shopify_order_id
        WHERE i.regiva_year = ?
          AND i.receipt_date >= date(?, ?)
          AND i.receipt_date <= date(?, ?)
          AND (
            ABS(COALESCE(s.total_sales, 0) - ?) <= ?
            OR ABS(COALESCE(s.total_sales, 0) - ?) <= ?
          )
        ORDER BY ABS(julianday(i.receipt_date) - julianday(?)) ASC, i.regiva_number DESC
        LIMIT 1
        """,
        (
            regiva_year,
            order_date,
            f"-{_DATE_WINDOW_BEFORE} day",
            order_date,
            f"+{_DATE_WINDOW_AFTER} day",
            total_eur,
            _AMOUNT_TOL,
            total_eur,
            _AMOUNT_TOL,
            order_date,
        ),
    ).fetchone()
    if not row:
        return None
    return int(row[0]), str(row[1] or ""), str(row[2] or "")


def _lookup_receipts_by_label(
    conn: sqlite3.Connection,
    *,
    regiva_year: int,
    order_num: int,
) -> tuple[int, str | None] | None:
    labels = goodbarber_order_labels(order_num)
    placeholders = ",".join("?" * len(labels))
    row = conn.execute(
        f"""
        SELECT r.regiva_number, COALESCE(i.payment_prefix, '')
        FROM receipts r
        LEFT JOIN receipt_regiva_index i
          ON i.regiva_year = r.regiva_year AND i.regiva_number = r.regiva_number
        WHERE r.regiva_year = ?
          AND TRIM(COALESCE(r.order_name, '')) IN ({placeholders})
        ORDER BY r.regiva_number DESC
        LIMIT 1
        """,
        (regiva_year, *labels),
    ).fetchone()
    if not row:
        return None
    return int(row[0]), str(row[1] or "")


def _format_paypal_payment_hint(
    mov_id: int,
    booking_date: object,
    credit: float,
    *,
    order_num: int | None = None,
    via: str = "importo",
) -> str:
    """Hint incasso PayPal: «mov.» = id riga DB, non reg PN."""
    date_s = str(booking_date or "")[:10]
    bits = [f"PayPal €{credit:.2f}", date_s, f"mov.{mov_id}"]
    if order_num is not None:
        bits.insert(0, f"GB #{order_num}")
    if via == "ordine":
        bits.append("(match ordine)")
    return " · ".join(bits)


def _payment_hint(
    conn: sqlite3.Connection,
    *,
    order_date: str,
    total_eur: float,
    order_num: int | None = None,
    goodbarber_order_id: str | None = None,
) -> str | None:
    if order_num is not None:
        label = f"%#{int(order_num)}%"
        pp = conn.execute(
            """
            SELECT id, credit, booking_date
            FROM paypal_transactions
            WHERE COALESCE(is_payout_transfer, 0) = 0
              AND COALESCE(credit, 0) > 0
              AND (
                UPPER(COALESCE(description, '')) LIKE UPPER(?)
                OR UPPER(COALESCE(description, '')) LIKE UPPER(?)
              )
              AND substr(booking_date, 1, 10) >= date(?, ?)
              AND substr(booking_date, 1, 10) <= date(?, ?)
            ORDER BY ABS(COALESCE(credit, 0) - ?) ASC,
                     ABS(julianday(substr(booking_date, 1, 10)) - julianday(?)) ASC
            LIMIT 1
            """,
            (
                label,
                f"%Order {label.strip('%')}%",
                order_date,
                f"-{_PAYMENT_WINDOW_BEFORE} day",
                order_date,
                f"+{_PAYMENT_WINDOW_AFTER} day",
                total_eur,
                order_date,
            ),
        ).fetchone()
        if pp:
            return _format_paypal_payment_hint(
                int(pp[0]),
                pp[2],
                float(pp[1]),
                order_num=int(order_num),
                via="ordine",
            )
    if goodbarber_order_id:
        pp = conn.execute(
            """
            SELECT id, credit, booking_date
            FROM paypal_transactions
            WHERE COALESCE(is_payout_transfer, 0) = 0
              AND COALESCE(credit, 0) > 0
              AND TRIM(COALESCE(custom_field, '')) = ?
              AND substr(booking_date, 1, 10) >= date(?, ?)
              AND substr(booking_date, 1, 10) <= date(?, ?)
            ORDER BY ABS(COALESCE(credit, 0) - ?) ASC
            LIMIT 1
            """,
            (
                goodbarber_order_id.strip(),
                order_date,
                f"-{_PAYMENT_WINDOW_BEFORE} day",
                order_date,
                f"+{_PAYMENT_WINDOW_AFTER} day",
                total_eur,
            ),
        ).fetchone()
        if pp:
            return _format_paypal_payment_hint(
                int(pp[0]),
                pp[2],
                float(pp[1]),
                order_num=order_num,
                via="ordine",
            )
    pp = conn.execute(
        """
        SELECT id, credit, booking_date
        FROM paypal_transactions
        WHERE COALESCE(is_payout_transfer, 0) = 0
          AND ABS(COALESCE(credit, 0) - ?) <= ?
          AND substr(booking_date, 1, 10) >= date(?, ?)
          AND substr(booking_date, 1, 10) <= date(?, ?)
        ORDER BY ABS(julianday(substr(booking_date, 1, 10)) - julianday(?)) ASC
        LIMIT 1
        """,
        (
            total_eur,
            _AMOUNT_TOL,
            order_date,
            f"-{_PAYMENT_WINDOW_BEFORE} day",
            order_date,
            f"+{_PAYMENT_WINDOW_AFTER} day",
            order_date,
        ),
    ).fetchone()
    if pp:
        return _format_paypal_payment_hint(
            int(pp[0]),
            pp[2],
            float(pp[1]),
            order_num=order_num,
        )
    bank = conn.execute(
        """
        SELECT id, credit, booking_date
        FROM bank_transactions
        WHERE ABS(COALESCE(credit, 0) - ?) <= ?
          AND substr(booking_date, 1, 10) >= date(?, ?)
          AND substr(booking_date, 1, 10) <= date(?, ?)
          AND (
            UPPER(COALESCE(description, '')) LIKE '%STRIPE%'
            OR UPPER(COALESCE(description, '')) LIKE '%SHOPIFY%'
          )
        ORDER BY ABS(julianday(substr(booking_date, 1, 10)) - julianday(?)) ASC
        LIMIT 1
        """,
        (
            total_eur,
            _AMOUNT_TOL,
            order_date,
            f"-{_PAYMENT_WINDOW_BEFORE} day",
            order_date,
            f"+{_PAYMENT_WINDOW_AFTER} day",
            order_date,
        ),
    ).fetchone()
    if bank:
        return f"Banca/Stripe mov.{bank[0]} ({bank[2]}, €{float(bank[1]):.2f})"
    return None


def match_goodbarber_regiva(
    conn: sqlite3.Connection,
    *,
    order_num: int,
    order_date: str,
    total_eur: float,
    regiva_year: int | None = None,
    goodbarber_order_id: str | None = None,
) -> GoodBarberRegivaMatch:
    ensure_shopify_table(conn)
    year = int(regiva_year or order_date[:4])
    match = GoodBarberRegivaMatch()
    match.payment_hint = _payment_hint(
        conn,
        order_date=order_date,
        total_eur=total_eur,
        order_num=order_num,
        goodbarber_order_id=goodbarber_order_id,
    )

    by_label = _lookup_index_by_labels(conn, regiva_year=year, order_num=order_num)
    if by_label:
        num, prefix = by_label
        match.regiva_year = year
        match.regiva_number = num
        match.regiva_display = format_regiva_pn(prefix, num) or str(num)
        match.match_method = "index_label"
        return match

    by_receipt = _lookup_receipts_by_label(conn, regiva_year=year, order_num=order_num)
    if by_receipt:
        num, prefix = by_receipt
        match.regiva_year = year
        match.regiva_number = num
        match.regiva_display = format_regiva_pn(prefix, num) or str(num)
        match.match_method = "receipts_label"
        return match

    by_amt = _lookup_index_by_amount_date(
        conn,
        regiva_year=year,
        order_date=order_date,
        total_eur=total_eur,
    )
    if by_amt:
        num, prefix, lbl = by_amt
        match.regiva_year = year
        match.regiva_number = num
        match.regiva_display = format_regiva_pn(prefix, num) or str(num)
        match.match_method = f"index_amount_date ({lbl})"
        return match

    return match


def rematch_all_goodbarber_regiva(
    conn: sqlite3.Connection,
    *,
    regiva_year: int | None = None,
) -> tuple[int, int]:
    """Ricalcola reg IVA su tutti gli ordini GoodBarber. Restituisce (matched, unmatched)."""
    ensure_extended_schema(conn)
    rows = conn.execute(
        """
        SELECT id, order_num, order_date, total_eur, goodbarber_order_id
        FROM goodbarber_orders
        """
    ).fetchall()
    matched = 0
    unmatched = 0
    for row_id, order_num, order_date, total_eur, gb_oid in rows:
        year = regiva_year or int(str(order_date)[:4])
        m = match_goodbarber_regiva(
            conn,
            order_num=int(order_num),
            order_date=str(order_date)[:10],
            total_eur=float(total_eur),
            regiva_year=year,
            goodbarber_order_id=str(gb_oid or "") or None,
        )
        conn.execute(
            """
            UPDATE goodbarber_orders SET
              regiva_year = ?,
              regiva_number = ?,
              regiva_display = ?,
              regiva_match_method = ?,
              payment_hint = ?
            WHERE id = ?
            """,
            (
                m.regiva_year,
                m.regiva_number,
                m.regiva_display,
                m.match_method if m.regiva_number else "none",
                m.payment_hint,
                row_id,
            ),
        )
        if m.regiva_number:
            matched += 1
        else:
            unmatched += 1
    rematch_goodbarber_payment_chain(conn)
    return matched, unmatched


def import_goodbarber_csv(
    db_path: Path,
    csv_path: Path,
    *,
    regiva_year: int | None = None,
) -> GoodBarberImportSummary:
    summary = GoodBarberImportSummary()
    try:
        orders = parse_goodbarber_csv(csv_path)
    except Exception as exc:
        summary.errors.append(str(exc))
        return summary
    summary.rows_seen = len(orders)
    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        for order in orders:
            year = regiva_year or int(order.order_date[:4])
            m = match_goodbarber_regiva(
                conn,
                order_num=order.order_num,
                order_date=order.order_date,
                total_eur=order.total_eur,
                regiva_year=year,
                goodbarber_order_id=order.goodbarber_order_id,
            )
            existing = conn.execute(
                "SELECT id FROM goodbarber_orders WHERE goodbarber_order_id = ?",
                (order.goodbarber_order_id,),
            ).fetchone()
            params = (
                order.order_num,
                order.order_date,
                order.status,
                order.email,
                order.customer_first_name,
                order.customer_last_name,
                order.total_eur,
                order.subtotal,
                order.taxes,
                order.shipping,
                order.payment_mode,
                order.invoice_num,
                order.origin,
                csv_path.name,
                imported_at,
                order.row_hash,
                m.regiva_year,
                m.regiva_number,
                m.regiva_display,
                m.match_method if m.regiva_number else "none",
                m.payment_hint,
            )
            if existing:
                conn.execute(
                    """
                    UPDATE goodbarber_orders SET
                      order_num = ?, order_date = ?, status = ?, email = ?,
                      customer_first_name = ?, customer_last_name = ?,
                      total_eur = ?, subtotal = ?, taxes = ?, shipping = ?,
                      payment_mode = ?, invoice_num = ?, origin = ?,
                      source_file = ?, imported_at = ?, row_hash = ?,
                      regiva_year = ?, regiva_number = ?, regiva_display = ?,
                      regiva_match_method = ?, payment_hint = ?
                    WHERE goodbarber_order_id = ?
                    """,
                    (*params, order.goodbarber_order_id),
                )
                summary.updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO goodbarber_orders (
                      goodbarber_order_id, order_num, order_date, status, email,
                      customer_first_name, customer_last_name, total_eur,
                      subtotal, taxes, shipping, payment_mode, invoice_num,
                      origin, source_file, imported_at, row_hash,
                      regiva_year, regiva_number, regiva_display,
                      regiva_match_method, payment_hint
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order.goodbarber_order_id,
                        *params,
                    ),
                )
                summary.inserted += 1
            if m.regiva_number:
                summary.regiva_matched += 1
            else:
                summary.regiva_unmatched += 1
        rematch_goodbarber_payment_chain(conn)
        conn.commit()
    finally:
        conn.close()
    return summary


def fetch_goodbarber_orders_page(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None = None,
    to_date: str | None = None,
    query: str = "",
    only_unmatched: bool = False,
) -> tuple[list[dict[str, object]], bool]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where: list[str] = []
        params: list[object] = []
        if from_date:
            where.append("substr(order_date, 1, 10) >= ?")
            params.append(from_date[:10])
        if to_date:
            where.append("substr(order_date, 1, 10) <= ?")
            params.append(to_date[:10])
        if query:
            q = f"%{query}%"
            where.append(
                """(
                  CAST(order_num AS TEXT) LIKE ? OR
                  COALESCE(email, '') LIKE ? OR
                  COALESCE(customer_first_name, '') LIKE ? OR
                  COALESCE(customer_last_name, '') LIKE ? OR
                  COALESCE(regiva_display, '') LIKE ? OR
                  COALESCE(payment_hint, '') LIKE ?
                )"""
            )
            params.extend([q] * 6)
        if only_unmatched:
            where.append("(regiva_number IS NULL OR regiva_number = 0)")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            f"""
            SELECT
              id, goodbarber_order_id, order_num, order_date, status, email,
              customer_first_name, customer_last_name, total_eur, payment_mode,
              invoice_num, origin, regiva_display, regiva_match_method, payment_hint,
              source_file, stripe_payout_id, bank_transaction_id, chain_status, chain_note
            FROM goodbarber_orders
            {clause}
            ORDER BY order_date DESC, order_num DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit + 1, offset],
        ).fetchall()
        has_next = len(rows) > limit
        if has_next:
            rows = rows[:limit]
        out: list[dict[str, object]] = []
        for r in rows:
            first = (r[6] or "").strip()
            last = (r[7] or "").strip()
            out.append(
                {
                    "id": r[0],
                    "goodbarber_order_id": r[1],
                    "order_num": r[2],
                    "order_date": r[3],
                    "status": r[4],
                    "email": r[5],
                    "customer_first_name": first,
                    "customer_last_name": last,
                    "customer": " ".join(p for p in (first, last) if p).strip(),
                    "total_eur": r[8],
                    "payment_mode": r[9],
                    "invoice_num": r[10],
                    "origin": r[11],
                    "regiva_display": r[12] or "",
                    "regiva_match_method": r[13] or "",
                    "payment_hint": r[14] or "",
                    "source_file": r[15] or "",
                    "stripe_payout_id": r[16],
                    "bank_transaction_id": r[17],
                    "chain_status": r[18] or "",
                    "chain_note": r[19] or "",
                }
            )
        return out, has_next
    finally:
        conn.close()
