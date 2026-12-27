import sqlite3

from tiktok_shopify_reconcile.bank_bonifico_suggest import (
    is_private_incoming_bonifico,
    suggest_shopify_orders_for_bonifico,
)
from tiktok_shopify_reconcile.receipt_archive_import import suggest_regiva_for_bank_row
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

c = sqlite3.connect("data/reconcile.db")
ensure_extended_schema(c)
row = c.execute(
    """
    SELECT id, booking_date, credit, description, reg_iva, order_label,
           shopify_order_labels, reconcile_ref, shopify_payout_ids
    FROM bank_transactions WHERE id = 8
    """
).fetchone()
print("bank 8:", row)
desc = row[3]
print("is_private_bonifico:", is_private_incoming_bonifico(desc))
print(
    "bonifico suggest:",
    suggest_shopify_orders_for_bonifico(
        c, credit=row[2], booking_date=row[1], description=desc
    ),
)
r = {
    "reconcile_ref": row[7],
    "shopify_order_labels": row[6],
    "order_label": row[5],
}
print("regiva suggest:", suggest_regiva_for_bank_row(c, **r))
print("order VS-1027:")
for r2 in c.execute(
    """
    SELECT shopify_order_id, order_name, order_label, customer_name, total_sales
    FROM shopify_orders WHERE order_label = 'VS-1027' OR order_name = '#1027'
    """
):
    print(" ", r2)
print("receipt index VS-1027 / 1027:")
for r2 in c.execute(
    """
    SELECT regiva_display, order_label, amount_eur, pdf_path
    FROM receipt_archive_index
    WHERE order_label LIKE '%1027%' OR regiva_display LIKE '%1027%'
    LIMIT 10
    """
):
    print(" ", r2)
c.close()
