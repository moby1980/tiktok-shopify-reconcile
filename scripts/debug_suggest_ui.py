import sqlite3

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import (
    _enrich_bank_rows_regiva_suggest,
    _shopify_order_links_for_bank_row,
)

db = "data/reconcile.db"
conn = sqlite3.connect(db)
conn.row_factory = sqlite3.Row
ensure_extended_schema(conn)

print("=== any 1027 in index ===")
for r in conn.execute(
    "SELECT order_label, regiva_number, payment_prefix FROM receipt_regiva_index "
    "WHERE order_label LIKE '%1027%'"
):
    print(dict(r))

print("\n=== VS-1010 bank rows without reg_iva ===")
for row in conn.execute(
    """
    SELECT id, reg_iva, shopify_order_labels, reconcile_ref, order_label
    FROM bank_transactions
    WHERE shopify_order_labels LIKE '%VS-1010%'
      AND TRIM(COALESCE(reg_iva, '')) = ''
    LIMIT 3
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
    print(dict(row), "-> suggest", bank_row.get("reg_iva_suggested"))

conn.close()
