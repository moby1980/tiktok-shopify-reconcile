"""Campione buchi: Bank Deposit 2025 + incassi Stripe non collegati."""
from __future__ import annotations

import sqlite3
from pathlib import Path

DB = Path("data/reconcile.db")


def bank_deposit_filter() -> str:
    return """
      (
        LOWER(COALESCE(payment_method, '')) LIKE '%bank deposit%'
        OR LOWER(COALESCE(payment_method, '')) = 'manual'
        OR LOWER(COALESCE(payment_method, '')) LIKE '%bonific%'
      )
    """


def main() -> None:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    print("=" * 72)
    print("CAMPIONE A — Ordini Bank Deposit / manual / bonifico (2025)")
    print("=" * 72)

    orders = conn.execute(
        f"""
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS lbl,
               order_date,
               total_sales,
               payment_method,
               customer_name,
               COALESCE(reg_iva, '') AS reg_pn
        FROM shopify_orders
        WHERE substr(COALESCE(order_date, ''), 1, 4) = '2025'
          AND {bank_deposit_filter()}
        ORDER BY order_date, shopify_order_id
        """
    ).fetchall()

    print(f"Totale ordini 2025: {len(orders)}\n")

    for o in orders:
        oid = o["shopify_order_id"]
        lbl = o["lbl"]
        total = o["total_sales"]
        od = o["order_date"]
        cust = (o["customer_name"] or "")[:40]

        bank_hits = conn.execute(
            """
            SELECT id, booking_date, credit, description,
                   COALESCE(reconcile_ref, '') ref,
                   COALESCE(shopify_order_labels, '') labels,
                   COALESCE(reg_iva, '') reg
            FROM bank_transactions
            WHERE credit > 0
              AND (
                reconcile_ref LIKE ?
                OR shopify_order_labels LIKE ?
                OR order_label LIKE ?
                OR (ABS(credit - ?) <= 0.03 AND booking_date >= date(?, '-60 days')
                    AND booking_date <= date(?, '+30 days'))
              )
            ORDER BY ABS(credit - ?), booking_date
            LIMIT 3
            """,
            (f"%SH:{oid}%", f"%{lbl}%", f"%{lbl}%", total or 0, od, od, total or 0),
        ).fetchall()

        if bank_hits:
            b = bank_hits[0]
            gap = []
            if not str(b["ref"]).strip() and not str(b["labels"]).strip():
                gap.append("banca senza ref/labels")
            if not str(b["reg"]).strip():
                gap.append("banca senza reg_pn")
            if not str(o["reg_pn"]).strip():
                gap.append("ordine senza reg_pn")
            status = "COLLEGATO" if not gap else "PARZIALE: " + ", ".join(gap)
            print(
                f"  {lbl:12} {od}  EUR{total:7.2f}  {cust:25}  -> banca #{b['id']} "
                f"{b['booking_date']} EUR{b['credit']:.2f}  [{status}]"
            )
            if len(bank_hits) > 1:
                print(f"      ! {len(bank_hits)} candidati banca (ambiguo)")
        else:
            # cerca per nome + importo
            name_hits = conn.execute(
                """
                SELECT id, booking_date, credit, description
                FROM bank_transactions
                WHERE credit > 0
                  AND ABS(credit - ?) <= 0.03
                  AND booking_date >= date(?, '-60 days')
                  AND booking_date <= date(?, '+30 days')
                  AND UPPER(description) LIKE 'BONIFICO DA%'
                  AND UPPER(description) NOT LIKE '%DALL''ESTERO%'
                ORDER BY booking_date
                LIMIT 2
                """,
                (total or 0, od, od),
            ).fetchall()
            if name_hits:
                b = name_hits[0]
                print(
                    f"  {lbl:12} {od}  EUR{total:7.2f}  {cust:25}  -> CANDIDATO banca #{b['id']} "
                    f"{b['booking_date']} (importo ok, non linkato)  [{b['description'][:50]}]"
                )
            else:
                print(
                    f"  {lbl:12} {od}  EUR{total:7.2f}  {cust:25}  -> NESSUNA banca trovata"
                )

    print()
    print("=" * 72)
    print("CAMPIONE B — Incassi Stripe/estero in banca NON collegati")
    print("=" * 72)

    unlinked = conn.execute(
        """
        SELECT id, booking_date, credit, description,
               COALESCE(shopify_payout_ids, '') payout_ids
        FROM bank_transactions
        WHERE credit > 0
          AND TRIM(COALESCE(reconcile_ref, '')) = ''
          AND TRIM(COALESCE(shopify_order_labels, '')) = ''
          AND (
            UPPER(description) LIKE '%STRIPE%'
            OR UPPER(description) LIKE '%DALL''ESTERO%'
          )
        ORDER BY booking_date, id
        """
    ).fetchall()

    print(f"Totale: {len(unlinked)}\n")

    for b in unlinked:
        bid = b["id"]
        biso = b["booking_date"]
        credit = b["credit"]

        sp_hits = conn.execute(
            """
            SELECT shopify_payout_id, recon_payout_date, recon_payout_amount, status
            FROM shopify_payments
            WHERE recon_payout_date IS NOT NULL
              AND recon_payout_amount IS NOT NULL
              AND ABS(recon_payout_amount - ?) <= 0.03
              AND recon_payout_date >= date(?, '-14 days')
              AND recon_payout_date <= date(?, '+14 days')
            ORDER BY ABS(julianday(recon_payout_date) - julianday(?))
            LIMIT 3
            """,
            (credit, biso, biso, biso),
        ).fetchall()

        if sp_hits:
            p = sp_hits[0]
            gap = "data diversa" if p["recon_payout_date"] != biso else "importo ok"
            n_orders = conn.execute(
                """
                SELECT COUNT(DISTINCT shopify_order_id)
                FROM shopify_payout_transactions
                WHERE shopify_payout_id = ?
                """,
                (p["shopify_payout_id"],),
            ).fetchone()[0]
            print(
                f"  banca #{bid:4} {biso} EUR{credit:8.2f}  -> payout SP {p['shopify_payout_id']} "
                f"data={p['recon_payout_date']} EUR{float(p['recon_payout_amount']):.2f}  "
                f"({n_orders} ordini)  BUCO: {gap}, match non scritto"
            )
        else:
            # wider search
            sp_wide = conn.execute(
                """
                SELECT shopify_payout_id, recon_payout_date, recon_payout_amount
                FROM shopify_payments
                WHERE recon_payout_amount IS NOT NULL
                  AND ABS(recon_payout_amount - ?) <= 0.03
                ORDER BY ABS(julianday(recon_payout_date) - julianday(?))
                LIMIT 1
                """,
                (credit, biso),
            ).fetchone()
            if sp_wide:
                print(
                    f"  banca #{bid:4} {biso} EUR{credit:8.2f}  -> payout SP {sp_wide['shopify_payout_id']} "
                    f"data={sp_wide['recon_payout_date']} (±giorni lontano)  BUCO: data troppo distante"
                )
            else:
                print(
                    f"  banca #{bid:4} {biso} EUR{credit:8.2f}  -> NESSUN payout SP con stesso importo  "
                    f"BUCO: payout mancante o importo diverso (commissioni?)"
                )

    print()
    print("=" * 72)
    print("RIEPILOGO CAUSE")
    print("=" * 72)

    bd_no_bank = sum(
        1
        for o in orders
        if not conn.execute(
            """
            SELECT 1 FROM bank_transactions
            WHERE credit > 0 AND (
              reconcile_ref LIKE ? OR shopify_order_labels LIKE ?
              OR (ABS(credit - ?) <= 0.03 AND booking_date >= date(?, '-60 days'))
            )
            """,
            (f"%SH:{o['shopify_order_id']}%", f"%{o['lbl']}%", o["total_sales"] or 0, o["order_date"]),
        ).fetchone()
    )
    bd_candidate = 0
    for o in orders:
        if conn.execute(
            """
            SELECT 1 FROM bank_transactions
            WHERE credit > 0 AND reconcile_ref LIKE ?
            """,
            (f"%SH:{o['shopify_order_id']}%",),
        ).fetchone():
            continue
        if conn.execute(
            """
            SELECT 1 FROM bank_transactions
            WHERE credit > 0 AND ABS(credit - ?) <= 0.03
              AND UPPER(description) LIKE 'BONIFICO DA%'
              AND UPPER(description) NOT LIKE '%DALL''ESTERO%'
            """,
            (o["total_sales"] or 0,),
        ).fetchone():
            bd_candidate += 1

    sp_date_mismatch = 0
    sp_no_payout = 0
    for b in unlinked:
        sp = conn.execute(
            """
            SELECT recon_payout_date FROM shopify_payments
            WHERE recon_payout_amount IS NOT NULL AND ABS(recon_payout_amount - ?) <= 0.03
              AND recon_payout_date >= date(?, '-14 days') AND recon_payout_date <= date(?, '+14 days')
            LIMIT 1
            """,
            (b["credit"], b["booking_date"], b["booking_date"]),
        ).fetchone()
        if sp:
            sp_date_mismatch += 1
        elif conn.execute(
            """
            SELECT 1 FROM shopify_payments
            WHERE recon_payout_amount IS NOT NULL AND ABS(recon_payout_amount - ?) <= 0.03
            """,
            (b["credit"],),
        ).fetchone():
            pass
        else:
            sp_no_payout += 1

    print(f"  Bank deposit 2025: {len(orders)} ordini")
    print(f"    - senza banca trovata: {bd_no_bank}")
    print(f"    - candidato bonifico (importo ok, non linkato): ~{bd_candidate}")
    print(f"  Stripe non collegati: {len(unlinked)} incassi")
    print(f"    - payout SP esiste ma match non scritto (±14gg): {sp_date_mismatch}")
    print(f"    - nessun payout con stesso importo: {sp_no_payout}")

    conn.close()


if __name__ == "__main__":
    main()
