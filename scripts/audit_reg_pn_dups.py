"""Audit reg PN duplicates across statement tables."""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "reconcile.db"
TABLES = ["bank_transactions", "paypal_transactions", "card_transactions"]


def main() -> None:
    c = sqlite3.connect(DB)
    by_reg: dict[str, list[tuple]] = defaultdict(list)
    for t in TABLES:
        exists = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)
        ).fetchone()
        if not exists:
            continue
        date_col = "booking_date"
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({t})").fetchall()}
        if "booking_date" not in cols and "operation_date" in cols:
            date_col = "operation_date"
        for rid, reg, dt, cred, desc in c.execute(
            f"""
            SELECT id, reg_iva, substr(COALESCE({date_col}, ''), 1, 10),
                   COALESCE(credit, 0), substr(COALESCE(description, ''), 1, 60)
            FROM {t}
            WHERE TRIM(COALESCE(reg_iva, '')) <> ''
            """
        ):
            by_reg[str(reg).strip().upper()].append((t, rid, dt, cred, desc))

    dups = {k: v for k, v in by_reg.items() if len(v) > 1}
    print(f"reg PN assigned (unique): {len(by_reg)}")
    print(f"reg PN used on 2+ rows: {len(dups)}")

    pp_regs = [
        (k, v)
        for k, v in sorted(dups.items(), key=lambda x: x[0])
        if k.startswith("P") or any("paypal" in r[0] for r in v)
    ]
    print(f"\nDuplicates with P-prefix or paypal row: {len(pp_regs)}")
    for k, v in pp_regs[:20]:
        print(f"  {k}:")
        for row in v:
            print(f"    {row[0]} #{row[1]} {row[2]} €{row[3]:.2f} {row[4]!r}")

    # PayPal rows: saved reg vs GoodBarber suggest collision
    print("\n--- PayPal with reg_iva (recent 25) ---")
    for r in c.execute(
        """
        SELECT id, substr(COALESCE(booking_date, ''), 1, 10), credit, reg_iva,
               substr(COALESCE(description, ''), 1, 50)
        FROM paypal_transactions
        WHERE TRIM(COALESCE(reg_iva, '')) <> ''
        ORDER BY booking_date DESC, id DESC
        LIMIT 25
        """
    ):
        reg = str(r[3]).strip().upper()
        dup = " DUP!" if reg in dups else ""
        print(f"  #{r[0]} {r[1]} €{r[2]:.2f} reg={r[3]}{dup} {r[4]!r}")

    # GoodBarber orders with reg
    print("\n--- GoodBarber regiva ---")
    for r in c.execute(
        """
        SELECT order_num, order_date, total_eur, regiva_display, chain_status
        FROM goodbarber_orders
        WHERE regiva_number IS NOT NULL AND regiva_number > 0
        ORDER BY order_date DESC
        """
    ):
        print(f"  GB #{r[0]} {r[1]} €{r[2]:.2f} reg={r[3]} chain={r[4]}")

    c.close()


if __name__ == "__main__":
    main()
