from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


@dataclass
class BankMatchSummary:
    """Conteggi orientati all'incasso banca (non più «un ordine → una banca»)."""

    matched: int
    ambiguous: int
    skipped_no_tiktok_payment: int
    updated_rows: int


def _iso_date(val: object) -> str | None:
    s = str(val).strip() if val is not None else ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _max_gap_for_amount(base: float, max_commission_gap: float | None) -> float:
    if max_commission_gap is not None:
        return max_commission_gap
    return max(5.0, 0.20 * base)


def _payment_amount_matches_bank_credit(
    payment_amount: float,
    bank_credit: float,
    *,
    amount_tolerance: float,
    max_commission_gap: float | None,
) -> bool:
    """Incasso banca ≈ importo riga pagamento TikTok, oppure credito leggermente inferiore (commissioni)."""
    max_gap = _max_gap_for_amount(payment_amount, max_commission_gap)
    diff = payment_amount - bank_credit
    if abs(diff) <= amount_tolerance:
        return True
    if 0 < diff <= max_gap:
        return True
    return False


def run_bank_payment_match(
    db_path: Path,
    *,
    amount_tolerance: float = 0.02,
    max_commission_gap: float | None = None,
) -> BankMatchSummary:
    """Parte dagli incassi banca (credit > 0): cerca in tiktok_payments stessa data contabile e importo
    compatibile; dagli ordini TikTok collegati ricava gli shopify_order_id e aggiorna reconcile_ref
    sulla riga banca (SH:id separati da |) e reconciliation_matches per ogni ordine."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        now = datetime.now(timezone.utc).isoformat()

        pay_cur = conn.execute(
            """
            SELECT tiktok_order_id, recon_payment_date, recon_payment_amount
            FROM tiktok_payments
            WHERE tiktok_order_id IS NOT NULL
              AND TRIM(CAST(tiktok_order_id AS TEXT)) != ''
              AND recon_payment_date IS NOT NULL
              AND TRIM(CAST(recon_payment_date AS TEXT)) != ''
              AND recon_payment_amount IS NOT NULL
              AND TRIM(CAST(recon_payment_amount AS TEXT)) != ''
            """
        )
        payments_by_date: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for prow in pay_cur.fetchall():
            tid = str(prow["tiktok_order_id"]).strip()
            piso = _iso_date(prow["recon_payment_date"])
            if not piso or not tid:
                continue
            try:
                pamt = float(prow["recon_payment_amount"])
            except (TypeError, ValueError):
                continue
            payments_by_date[piso].append((tid, pamt))

        bank_cur = conn.execute(
            """
            SELECT id, booking_date, credit
            FROM bank_transactions
            WHERE credit IS NOT NULL AND credit > 0
            ORDER BY booking_date, id
            """
        )
        bank_rows = bank_cur.fetchall()

        matched = ambiguous = skipped = 0

        for brow in bank_rows:
            bank_id = int(brow["id"])
            try:
                credit = float(brow["credit"])
            except (TypeError, ValueError):
                skipped += 1
                continue
            biso = _iso_date(brow["booking_date"])
            if not biso:
                skipped += 1
                continue

            pool = payments_by_date.get(biso, [])
            hit_rows: list[tuple[str, float]] = []
            for tid, pamt in pool:
                if _payment_amount_matches_bank_credit(
                    pamt,
                    credit,
                    amount_tolerance=amount_tolerance,
                    max_commission_gap=max_commission_gap,
                ):
                    hit_rows.append((tid, pamt))

            if not hit_rows:
                skipped += 1
                continue

            seen_tid: set[str] = set()
            tiktok_ids: list[str] = []
            for tid, _ in hit_rows:
                if tid not in seen_tid:
                    seen_tid.add(tid)
                    tiktok_ids.append(tid)

            shopify_ids: list[int] = []
            seen_sid: set[int] = set()
            for tid in tiktok_ids:
                cur_s = conn.execute(
                    """
                    SELECT shopify_order_id FROM shopify_orders
                    WHERE TRIM(CAST(tiktok_order_id AS TEXT)) = ?
                    """,
                    (tid,),
                )
                for r in cur_s.fetchall():
                    sid = int(r["shopify_order_id"])
                    if sid not in seen_sid:
                        seen_sid.add(sid)
                        shopify_ids.append(sid)

            if not shopify_ids:
                skipped += 1
                continue

            matched += 1
            if len(tiktok_ids) > 1:
                ambiguous += 1

            ref_value = "|".join(f"SH:{sid}" for sid in sorted(shopify_ids))
            conn.execute(
                """
                UPDATE bank_transactions
                SET reconcile_ref = ?
                WHERE id = ?
                  AND (reconcile_ref IS NULL OR TRIM(COALESCE(reconcile_ref, '')) = '')
                """,
                (ref_value, bank_id),
            )

            for sid in shopify_ids:
                r_recon = conn.execute(
                    """
                    SELECT shopify_tiktok_tag_id, tiktok_principal_payment_amount,
                           tiktok_principal_payment_date
                    FROM reconciliation_orders
                    WHERE shopify_order_id = ?
                    """,
                    (sid,),
                ).fetchone()
                if r_recon is not None:
                    tid_s = (
                        str(r_recon["shopify_tiktok_tag_id"]).strip()
                        if r_recon["shopify_tiktok_tag_id"] is not None
                        else None
                    )
                    try:
                        principal = (
                            float(r_recon["tiktok_principal_payment_amount"])
                            if r_recon["tiktok_principal_payment_amount"] is not None
                            else None
                        )
                    except (TypeError, ValueError):
                        principal = None
                    pdate = (
                        str(r_recon["tiktok_principal_payment_date"]).strip()
                        if r_recon["tiktok_principal_payment_date"] is not None
                        else None
                    )
                else:
                    tid_s = None
                    principal = None
                    pdate = None
                    r_so = conn.execute(
                        "SELECT tiktok_order_id FROM shopify_orders WHERE shopify_order_id = ?",
                        (sid,),
                    ).fetchone()
                    if r_so and r_so["tiktok_order_id"] is not None:
                        tid_s = str(r_so["tiktok_order_id"]).strip()
                    pay_row = None
                    if tid_s:
                        pay_row = conn.execute(
                            """
                            SELECT recon_payment_amount, recon_payment_date
                            FROM tiktok_payments
                            WHERE TRIM(CAST(tiktok_order_id AS TEXT)) = ?
                            ORDER BY
                              (CASE WHEN recon_payment_amount IS NULL OR TRIM(CAST(recon_payment_amount AS TEXT)) = ''
                                THEN NULL ELSE CAST(recon_payment_amount AS REAL) END) DESC,
                              TRIM(CAST(recon_payment_date AS TEXT)) DESC
                            LIMIT 1
                            """,
                            (tid_s,),
                        ).fetchone()
                    if pay_row is not None:
                        try:
                            principal = float(pay_row["recon_payment_amount"])
                        except (TypeError, ValueError):
                            principal = None
                        pdate = (
                            str(pay_row["recon_payment_date"]).strip()
                            if pay_row["recon_payment_date"] is not None
                            else None
                        )

                diff = None
                within = 0
                if principal is not None:
                    diff = principal - credit
                    mg = _max_gap_for_amount(principal, max_commission_gap)
                    if abs(diff) <= amount_tolerance:
                        within = 1
                    elif 0 < diff <= mg:
                        within = 1

                is_ambiguous_order = 1 if len(shopify_ids) > 1 else 0
                note = "Match da incasso banca (tiktok_payments: data + importo)."
                if is_ambiguous_order:
                    note += " Più ordini Shopify sullo stesso movimento banca."

                conn.execute(
                    """
                    INSERT INTO reconciliation_matches (
                      shopify_order_id, tiktok_order_id, tiktok_principal_amount,
                      tiktok_principal_date, bank_transaction_id, bank_credit,
                      amount_diff_tiktok_minus_bank, match_within_tolerance, ambiguous,
                      plausible_bank_ids, notes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    ON CONFLICT(shopify_order_id) DO UPDATE SET
                      tiktok_order_id=excluded.tiktok_order_id,
                      tiktok_principal_amount=excluded.tiktok_principal_amount,
                      tiktok_principal_date=excluded.tiktok_principal_date,
                      bank_transaction_id=excluded.bank_transaction_id,
                      bank_credit=excluded.bank_credit,
                      amount_diff_tiktok_minus_bank=excluded.amount_diff_tiktok_minus_bank,
                      match_within_tolerance=excluded.match_within_tolerance,
                      ambiguous=excluded.ambiguous,
                      plausible_bank_ids=NULL,
                      notes=excluded.notes,
                      receipt_id=reconciliation_matches.receipt_id,
                      updated_at=excluded.updated_at
                    """,
                    (
                        sid,
                        tid_s,
                        principal,
                        pdate,
                        bank_id,
                        credit,
                        diff,
                        within,
                        is_ambiguous_order,
                        note,
                        now,
                    ),
                )

        rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    return BankMatchSummary(
        matched=matched,
        ambiguous=ambiguous,
        skipped_no_tiktok_payment=skipped,
        updated_rows=len(bank_rows),
    )
