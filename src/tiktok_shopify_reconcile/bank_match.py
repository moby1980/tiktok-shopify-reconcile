from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


@dataclass
class BankMatchSummary:
    matched: int
    ambiguous: int
    skipped_no_tiktok_payment: int
    updated_rows: int


def run_bank_payment_match(
    db_path: Path,
    *,
    amount_tolerance: float = 0.02,
    max_commission_gap: float | None = None,
) -> BankMatchSummary:
    """Abbina TikTok (payment principale, data completamento) a movimenti banca in entrata (credit)
    con stessa data contabile. Commissioni: credit < principal entro max_commission_gap."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        cur = conn.execute(
            """
            SELECT shopify_order_id, shopify_tiktok_tag_id AS tiktok_order_id,
                   tiktok_principal_payment_amount AS principal_amt,
                   tiktok_principal_payment_date AS principal_date
            FROM reconciliation_orders
            WHERE shopify_tiktok_tag_id IS NOT NULL
              AND TRIM(CAST(shopify_tiktok_tag_id AS TEXT)) != ''
              AND tiktok_principal_payment_amount IS NOT NULL
              AND tiktok_principal_payment_date IS NOT NULL
            """
        )
        orders = cur.fetchall()
        now = datetime.now(timezone.utc).isoformat()
        matched = ambiguous = skipped = 0
        for row in orders:
            oid = row["shopify_order_id"]
            tid = str(row["tiktok_order_id"]).strip()
            try:
                principal = float(row["principal_amt"])
            except (TypeError, ValueError):
                skipped += 1
                continue
            pdate = str(row["principal_date"]).strip()
            if not pdate:
                skipped += 1
                continue
            # Normalizza data TikTok YYYY-MM-DD
            if len(pdate) == 10 and pdate[4] == "-":
                iso_date = pdate
            else:
                iso_date = pdate  # già ok

            max_gap = max_commission_gap
            if max_gap is None:
                max_gap = max(5.0, 0.20 * principal)

            cur2 = conn.execute(
                """
                SELECT id, credit, description FROM bank_transactions
                WHERE booking_date = ?
                  AND credit IS NOT NULL AND credit > 0
                ORDER BY id
                """,
                (iso_date,),
            )
            cands = cur2.fetchall()
            plausible: list[int] = []
            for c in cands:
                credit = float(c["credit"])
                diff = principal - credit
                if abs(diff) <= amount_tolerance:
                    plausible.append(int(c["id"]))
                elif 0 < diff <= max_gap:
                    plausible.append(int(c["id"]))

            chosen_id = None
            is_ambiguous = 0
            if len(plausible) == 1:
                chosen_id = plausible[0]
                matched += 1
            elif len(plausible) > 1:
                is_ambiguous = 1
                chosen_id = plausible[0]
                ambiguous += 1
            else:
                conn.execute(
                    """
                    INSERT INTO reconciliation_matches (
                      shopify_order_id, tiktok_order_id, tiktok_principal_amount,
                      tiktok_principal_date, bank_transaction_id, bank_credit,
                      amount_diff_tiktok_minus_bank, match_within_tolerance, ambiguous,
                      plausible_bank_ids, notes, updated_at
                    ) VALUES (?, ?, ?, ?, NULL, NULL, NULL, 0, 0, NULL, ?, ?)
                    ON CONFLICT(shopify_order_id) DO UPDATE SET
                      tiktok_order_id=excluded.tiktok_order_id,
                      tiktok_principal_amount=excluded.tiktok_principal_amount,
                      tiktok_principal_date=excluded.tiktok_principal_date,
                      bank_transaction_id=NULL,
                      bank_credit=NULL,
                      amount_diff_tiktok_minus_bank=NULL,
                      match_within_tolerance=0,
                      ambiguous=0,
                      plausible_bank_ids=NULL,
                      notes=excluded.notes,
                      receipt_id=reconciliation_matches.receipt_id,
                      updated_at=excluded.updated_at
                    """,
                    (
                        oid,
                        tid,
                        principal,
                        iso_date,
                        "Nessun movimento banca in entrata compatibile (data contabile).",
                        now,
                    ),
                )
                continue

            cur3 = conn.execute(
                "SELECT credit FROM bank_transactions WHERE id = ?", (chosen_id,)
            )
            r3 = cur3.fetchone()
            bank_credit = float(r3["credit"]) if r3 else None
            diff = principal - bank_credit if bank_credit is not None else None
            within = 0
            if diff is not None and bank_credit is not None:
                if abs(diff) <= amount_tolerance:
                    within = 1
                elif 0 < diff <= max_gap:
                    within = 1
            note = None
            if diff is not None and abs(diff) > amount_tolerance:
                note = (
                    f"Differenza TikTok−banca = {diff:.2f} € (commissioni / non esatto, entro tolleranza gestione)."
                )
            if is_ambiguous:
                note = (note + " " if note else "") + "Match ambiguo: più movimenti plausibili."

            conn.execute(
                """
                INSERT INTO reconciliation_matches (
                  shopify_order_id, tiktok_order_id, tiktok_principal_amount,
                  tiktok_principal_date, bank_transaction_id, bank_credit,
                  amount_diff_tiktok_minus_bank, match_within_tolerance, ambiguous,
                  plausible_bank_ids, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shopify_order_id) DO UPDATE SET
                  tiktok_order_id=excluded.tiktok_order_id,
                  tiktok_principal_amount=excluded.tiktok_principal_amount,
                  tiktok_principal_date=excluded.tiktok_principal_date,
                  bank_transaction_id=excluded.bank_transaction_id,
                  bank_credit=excluded.bank_credit,
                  amount_diff_tiktok_minus_bank=excluded.amount_diff_tiktok_minus_bank,
                  match_within_tolerance=excluded.match_within_tolerance,
                  ambiguous=excluded.ambiguous,
                  plausible_bank_ids=excluded.plausible_bank_ids,
                  notes=COALESCE(excluded.notes, reconciliation_matches.notes),
                  receipt_id=reconciliation_matches.receipt_id,
                  updated_at=excluded.updated_at
                """,
                (
                    oid,
                    tid,
                    principal,
                    iso_date,
                    chosen_id,
                    bank_credit,
                    diff,
                    within,
                    is_ambiguous,
                    json.dumps(plausible) if len(plausible) > 1 else None,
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
        updated_rows=len(orders),
    )
