"""PayPal reg PN audit: duplicates, GB cross-check, suggest vs saved."""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path

from tiktok_shopify_reconcile.goodbarber_suggest import suggest_goodbarber_for_payment_row
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

DB = Path(__file__).resolve().parents[1] / "data" / "reconcile.db"


def _norm_reg(r: object) -> str:
    return str(r or "").strip().upper().lstrip("P")


def main() -> None:
    c = sqlite3.connect(DB)
    ensure_extended_schema(c)

    # PayPal credits only (exclude payout transfers and zero credit)
    rows = c.execute(
        """
        SELECT id, substr(COALESCE(booking_date, ''), 1, 10) AS bdate,
               credit, reg_iva, description, invoice_id, custom_field
        FROM paypal_transactions
        WHERE COALESCE(is_payout_transfer, 0) = 0
          AND COALESCE(credit, 0) > 0.01
        ORDER BY booking_date ASC, id ASC
        """
    ).fetchall()

    by_num: dict[str, list] = defaultdict(list)
    for r in rows:
        reg = str(r[3] or "").strip()
        if reg:
            by_num[_norm_reg(reg)].append(r)

    print("=== PayPal incassi con reg PN duplicato (stesso numero) ===")
    dup_count = 0
    for num, group in sorted(by_num.items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0):
        if len(group) < 2:
            continue
        dup_count += 1
        print(f"\nreg {num} su {len(group)} righe:")
        for r in group:
            print(f"  #{r[0]} {r[1]} €{float(r[2]):.2f} reg={r[3]!r} desc={str(r[4] or '')[:55]!r}")

    print(f"\nTotale numeri reg duplicati su PayPal: {dup_count}")

    print("\n=== PayPal: reg salvato vs suggerimento GoodBarber (ultimi 30 con reg) ===")
    conflicts = 0
    recent = [r for r in rows if str(r[3] or "").strip()][-30:]
    for r in recent:
        rid, bdate, credit, reg, desc = r[0], r[1], r[2], r[3], r[4]
        sug, hint, detail = suggest_goodbarber_for_payment_row(
            c, credit=credit, booking_date=bdate, channel="paypal"
        )
        saved_n = _norm_reg(reg)
        sug_n = _norm_reg(sug) if sug else ""
        flag = ""
        if sug_n and saved_n and sug_n != saved_n:
            flag = " CONFLITTO suggest"
            conflicts += 1
        elif saved_n in by_num and len(by_num[saved_n]) > 1:
            flag = " DUP numero"
        print(
            f"  #{rid} {bdate} €{float(credit):.2f} saved={reg!r} "
            f"suggest={sug!r} GB={hint or '-'}{flag}"
        )
    print(f"Conflitti saved vs suggest (ultimi 30): {conflicts}")

    print("\n=== GB ordini PayPal: catena vs reg su movimento ===")
    for gb in c.execute(
        """
        SELECT id, order_num, order_date, total_eur, regiva_display, chain_status, chain_note
        FROM goodbarber_orders
        WHERE chain_status = 'paypal_linked'
        ORDER BY order_date ASC
        """
    ):
        note = str(gb[6] or "")
        pp_id = None
        if "mov." in note:
            try:
                pp_id = int(note.split("mov.")[-1].strip())
            except ValueError:
                pass
        pp_reg = None
        if pp_id:
            row = c.execute(
                "SELECT reg_iva, credit, booking_date FROM paypal_transactions WHERE id=?",
                (pp_id,),
            ).fetchone()
            if row:
                pp_reg = row[0]
        gb_reg_n = _norm_reg(gb[4])
        pp_reg_n = _norm_reg(pp_reg)
        ok = "OK" if gb_reg_n and pp_reg_n and gb_reg_n == pp_reg_n else "MISMATCH" if pp_reg else "no reg on pp"
        print(
            f"  GB #{gb[1]} {gb[2]} €{float(gb[3]):.2f} FAT={gb[4]!r} "
            f"-> pp #{pp_id} reg={pp_reg!r} [{ok}]"
        )

    c.close()


def trace_regs(nums: list[str]) -> None:
    c = sqlite3.connect(DB)
    ensure_extended_schema(c)
    for num in nums:
        print(f"\n--- reg {num} ---")
        variants = {num, num.upper(), f"P{num}", f"p{num}"}
        for t in ["paypal_transactions", "bank_transactions"]:
            exists = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)
            ).fetchone()
            if not exists:
                continue
            ph = ",".join("?" * len(variants))
            for r in c.execute(
                f"""
                SELECT id, substr(COALESCE(booking_date,''),1,10), credit, reg_iva,
                       substr(COALESCE(description,''),1,40)
                FROM {t}
                WHERE TRIM(COALESCE(reg_iva,'')) IN ({ph})
                """,
                tuple(variants),
            ):
                print(f"  {t} #{r[0]} {r[1]} €{float(r[2] or 0):.2f} reg={r[3]!r} {r[4]!r}")
        if num.isdigit():
            for r in c.execute(
                """
                SELECT order_num, order_date, total_eur, regiva_display
                FROM goodbarber_orders
                WHERE regiva_number = ? OR regiva_display LIKE ?
                """,
                (int(num), f"%{num}%"),
            ):
                print(f"  goodbarber GB#{r[0]} {r[1]} €{float(r[2]):.2f} reg={r[3]!r}")
            for r in c.execute(
                """
                SELECT regiva_number, order_label, source_filename
                FROM receipt_regiva_index WHERE regiva_number = ?
                """,
                (int(num),),
            ):
                print(f"  FAT index reg={r[0]} label={r[1]!r} file={r[2]!r}")
    c.close()


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "trace":
        trace_regs(sys.argv[2:])
    else:
        main()
