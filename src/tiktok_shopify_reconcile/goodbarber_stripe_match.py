"""Collega ordini GoodBarber a payout Stripe, banca e fatture FAT."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_AMOUNT_TOL = 0.02
_STRIPE_FEE_MAX_RATIO = 0.06
_ORDER_BEFORE_PAYOUT_DAYS = 3
_ORDER_AFTER_PAYOUT_DAYS = 21
_PAYPAL_WINDOW_BEFORE = 7
_PAYPAL_WINDOW_AFTER = 14


@dataclass
class GoodBarberChainSummary:
    linked: int = 0
    paypal_linked: int = 0
    no_invoice: int = 0
    unpaid: int = 0
    no_bank: int = 0


def _stripe_fee_ok(order_total: float, payout_amount: float) -> bool:
    if payout_amount > order_total + _AMOUNT_TOL:
        return False
    diff = order_total - payout_amount
    if diff <= _AMOUNT_TOL:
        return True
    if order_total <= 0:
        return False
    return diff / order_total <= _STRIPE_FEE_MAX_RATIO


def _find_paypal_match(
    conn: sqlite3.Connection,
    *,
    order_num: int,
    order_date: str,
    total_eur: float,
    goodbarber_order_id: str | None = None,
) -> int | None:
    label = f"%#{int(order_num)}%"
    row = conn.execute(
        """
        SELECT id FROM paypal_transactions
        WHERE COALESCE(is_payout_transfer, 0) = 0
          AND COALESCE(credit, 0) > 0
          AND (
            UPPER(COALESCE(description, '')) LIKE UPPER(?)
            OR UPPER(COALESCE(description, '')) LIKE UPPER(?)
          )
          AND substr(booking_date, 1, 10) >= date(?, ?)
          AND substr(booking_date, 1, 10) <= date(?, ?)
        ORDER BY ABS(COALESCE(credit, 0) - ?) ASC
        LIMIT 1
        """,
        (
            label,
            f"%Order #{int(order_num)}%",
            order_date,
            f"-{_PAYPAL_WINDOW_BEFORE} day",
            order_date,
            f"+{_PAYPAL_WINDOW_AFTER} day",
            total_eur,
        ),
    ).fetchone()
    if row:
        return int(row[0])
    if goodbarber_order_id:
        row = conn.execute(
            """
            SELECT id FROM paypal_transactions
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
                f"-{_PAYPAL_WINDOW_BEFORE} day",
                order_date,
                f"+{_PAYPAL_WINDOW_AFTER} day",
                total_eur,
            ),
        ).fetchone()
        if row:
            return int(row[0])
    row = conn.execute(
        """
        SELECT id FROM paypal_transactions
        WHERE ABS(COALESCE(credit, 0) - ?) <= ?
          AND substr(booking_date, 1, 10) >= date(?, ?)
          AND substr(booking_date, 1, 10) <= date(?, ?)
        ORDER BY ABS(julianday(substr(booking_date, 1, 10)) - julianday(?)) ASC
        LIMIT 1
        """,
        (
            total_eur,
            _AMOUNT_TOL,
            order_date,
            f"-{_PAYPAL_WINDOW_BEFORE} day",
            order_date,
            f"+{_PAYPAL_WINDOW_AFTER} day",
            order_date,
        ),
    ).fetchone()
    return int(row[0]) if row else None


def _find_stripe_payout_match(
    conn: sqlite3.Connection,
    *,
    order_id: int,
    order_date: str,
    total_eur: float,
) -> tuple[int, int | None, int] | None:
    """Restituisce (stripe_payout_row_id, bank_transaction_id, bank_matched)."""
    rows = conn.execute(
        """
        SELECT id, amount_eur, arrival_date, bank_transaction_id, bank_matched,
               goodbarber_order_id
        FROM stripe_payouts
        WHERE substr(arrival_date, 1, 10) >= date(?, ?)
          AND substr(arrival_date, 1, 10) <= date(?, ?)
        ORDER BY arrival_date ASC, id ASC
        """,
        (
            order_date,
            f"-{_ORDER_BEFORE_PAYOUT_DAYS} day",
            order_date,
            f"+{_ORDER_AFTER_PAYOUT_DAYS} day",
        ),
    ).fetchall()
    best: tuple[int, int | None, int, float] | None = None
    for sp_id, amount, _arrival, bank_id, bank_matched, linked_gb in rows:
        if linked_gb is not None and int(linked_gb) != order_id:
            continue
        payout = float(amount)
        if not _stripe_fee_ok(total_eur, payout):
            continue
        score = abs(total_eur - payout)
        if best is None or score < best[3]:
            best = (int(sp_id), int(bank_id) if bank_id is not None else None, int(bank_matched or 0), score)
    if best is None:
        return None
    return best[0], best[1], best[2]


def _payment_chain_for_order(
    conn: sqlite3.Connection,
    *,
    order_id: int,
    order_num: int,
    order_date: str,
    total_eur: float,
    goodbarber_order_id: str | None,
) -> tuple[int | None, int | None, str | None]:
    """Restituisce (stripe_payout_id, bank_id, nota incasso) se trovato."""
    pp_id = _find_paypal_match(
        conn,
        order_num=order_num,
        order_date=order_date,
        total_eur=total_eur,
        goodbarber_order_id=goodbarber_order_id,
    )
    if pp_id is not None:
        row = conn.execute(
            "SELECT booking_date, credit FROM paypal_transactions WHERE id = ?",
            (pp_id,),
        ).fetchone()
        if row:
            return None, None, (
                f"Incassato PayPal mov.{pp_id} ({str(row[0])[:10]}, €{float(row[1]):.2f})"
            )
        return None, None, f"Incassato PayPal mov.{pp_id}"

    stripe = _find_stripe_payout_match(
        conn,
        order_id=order_id,
        order_date=order_date,
        total_eur=total_eur,
    )
    if stripe is None:
        return None, None, "Incasso non trovato (né PayPal né payout Stripe)"

    stripe_payout_id, bank_id, bank_matched = stripe
    amt = conn.execute(
        "SELECT amount_eur, arrival_date FROM stripe_payouts WHERE id = ?",
        (stripe_payout_id,),
    ).fetchone()
    amt_s = f"€{float(amt[0]):.2f}" if amt else "?"
    arr = str(amt[1])[:10] if amt and amt[1] else "?"
    if bank_matched and bank_id:
        return stripe_payout_id, bank_id, (
            f"Incassato Stripe {amt_s} ({arr}) -> banca #{bank_id}"
        )
    return stripe_payout_id, None, (
        f"Stripe {amt_s} ({arr}) — bonifico non ancora in estratto conto"
    )


def rematch_goodbarber_payment_chain(conn: sqlite3.Connection) -> GoodBarberChainSummary:
    """Ricalcola catena fattura → Stripe/PayPal → banca per ogni ordine GoodBarber."""
    ensure_extended_schema(conn)
    summary = GoodBarberChainSummary()
    conn.execute(
        "UPDATE stripe_payouts SET goodbarber_order_id = NULL WHERE goodbarber_order_id IS NOT NULL"
    )
    rows = conn.execute(
        """
        SELECT id, order_num, order_date, total_eur, regiva_number, goodbarber_order_id
        FROM goodbarber_orders
        ORDER BY order_date ASC, order_num ASC
        """
    ).fetchall()

    for row_id, order_num, order_date, total_eur, regiva_number, gb_oid in rows:
        oid = int(row_id)
        odate = str(order_date)[:10]
        total = float(total_eur)
        has_invoice = regiva_number is not None and int(regiva_number) > 0

        stripe_payout_id: int | None = None
        bank_id: int | None = None
        chain_status: str
        chain_note: str | None = None

        if not has_invoice:
            chain_status = "no_invoice"
            stripe_payout_id, bank_id, pay_note = _payment_chain_for_order(
                conn,
                order_id=oid,
                order_num=int(order_num),
                order_date=odate,
                total_eur=total,
                goodbarber_order_id=str(gb_oid or "") or None,
            )
            chain_note = f"Manca fattura FAT · {pay_note}"
            summary.no_invoice += 1
        else:
            pp_id = _find_paypal_match(
                conn,
                order_num=int(order_num),
                order_date=odate,
                total_eur=total,
                goodbarber_order_id=str(gb_oid or "") or None,
            )
            if pp_id is not None:
                chain_status = "paypal_linked"
                chain_note = f"PayPal mov.{pp_id}"
                summary.paypal_linked += 1
            else:
                stripe = _find_stripe_payout_match(
                    conn,
                    order_id=oid,
                    order_date=odate,
                    total_eur=total,
                )
                if stripe is None:
                    chain_status = "unpaid"
                    chain_note = "Fattura presente ma nessun incasso Stripe/PayPal trovato"
                    summary.unpaid += 1
                else:
                    stripe_payout_id, bank_id, bank_matched = stripe
                    if bank_matched:
                        chain_status = "linked"
                        chain_note = f"Stripe {stripe_payout_id} -> banca #{bank_id}"
                        summary.linked += 1
                    else:
                        chain_status = "no_bank"
                        chain_note = f"Payout Stripe senza risconto in banca"
                        summary.no_bank += 1

        conn.execute(
            """
            UPDATE goodbarber_orders SET
              stripe_payout_id = ?,
              bank_transaction_id = ?,
              chain_status = ?,
              chain_note = ?
            WHERE id = ?
            """,
            (stripe_payout_id, bank_id, chain_status, chain_note, oid),
        )
        if stripe_payout_id is not None:
            conn.execute(
                "UPDATE stripe_payouts SET goodbarber_order_id = ? WHERE id = ?",
                (oid, stripe_payout_id),
            )
    return summary
