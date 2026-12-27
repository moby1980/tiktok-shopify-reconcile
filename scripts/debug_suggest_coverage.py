import sqlite3

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.receipt_archive_import import suggest_regiva_for_bank_row
from tiktok_shopify_reconcile.web.app import (
    _enrich_bank_rows_regiva_suggest,
    _shopify_order_links_for_bank_row,
)

db = "data/reconcile.db"
conn = sqlite3.connect(db)
conn.row_factory = sqlite3.Row
ensure_extended_schema(conn)

count = 0
for row in conn.execute(
    """
    SELECT id, reg_iva, shopify_order_labels, reconcile_ref, order_label
    FROM bank_transactions
    WHERE TRIM(COALESCE(reg_iva, '')) = ''
      AND TRIM(COALESCE(shopify_order_labels, '')) <> ''
    ORDER BY booking_date DESC
    LIMIT 200
    """
):
    ref = str(row["reconcile_ref"] or "")
    bank_row = {
        "id": row["id"],
        "reg_iva": "",
        "reg_iva_suggested": "",
        "shopify_order_labels": row["shopify_order_labels"],
        "order_label": row["order_label"],
        "reconcile_ref": ref,
        "shopify_order_links": _shopify_order_links_for_bank_row(
            db,
            reconcile_ref=ref,
            shopify_payout_ids=None,
            shopify_order_labels=row["shopify_order_labels"],
        ),
    }
    _enrich_bank_rows_regiva_suggest(conn, [bank_row])
    sug = bank_row.get("reg_iva_suggested") or ""
    direct = suggest_regiva_for_bank_row(
        conn,
        reconcile_ref=ref,
        shopify_order_labels=row["shopify_order_labels"],
        order_label=row["order_label"],
    )
    if sug or direct:
        print("HAS suggest", row["id"], row["shopify_order_labels"], sug or direct)
        count += 1

print("rows with suggest among empty reg:", count)

print("\nVS-1027 row:")
for row in conn.execute(
    "SELECT id, shopify_order_labels FROM bank_transactions WHERE id=370"
):
    print(dict(row))

conn.close()
