import sqlite3

from tiktok_shopify_reconcile.receipt_archive_import import (
    regiva_index_by_order_labels,
    suggest_regiva_for_bank_row,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

c = sqlite3.connect("data/reconcile.db")
ensure_extended_schema(c)

print("=== bank row 370 ===")
for r in c.execute(
    "SELECT id, booking_date, credit, reg_iva, order_label, shopify_order_labels, reconcile_ref "
    "FROM bank_transactions WHERE id=370"
):
    print(r)

print("\n=== receipt_regiva_index VS-1027 ===")
for r in c.execute(
    "SELECT * FROM receipt_regiva_index WHERE order_label LIKE '%1027%' "
    "OR shopify_order_id=6676394180949 LIMIT 10"
):
    print(r)

print("\nby_label:", regiva_index_by_order_labels(c, ["VS-1027"]))
print(
    "suggest:",
    suggest_regiva_for_bank_row(
        c,
        reconcile_ref="SH:6676394180949",
        shopify_order_labels="VS-1027",
        order_label="VS-1027",
    ),
)

print("\n=== receipts ===")
for r in c.execute(
    "SELECT regiva_year, regiva_number, shopify_order_id, order_name FROM receipts "
    "WHERE shopify_order_id=6676394180949 LIMIT 5"
):
    print(r)

print("\n=== shopify order ===")
for r in c.execute(
    "SELECT order_label, customer_name, total_sales, payment_method FROM shopify_orders "
    "WHERE shopify_order_id=6676394180949"
):
    print(r)

print("\n=== shopify payout tx ===")
for r in c.execute(
    "SELECT id, net, order_name, shopify_payout_id FROM shopify_payout_transactions "
    "WHERE order_name LIKE '%1027%' OR ABS(net - 24.76) < 0.02 LIMIT 10"
):
    print(r)

print("\n=== VS in receipt_regiva_index (sample) ===")
for r in c.execute(
    "SELECT order_label, regiva_number FROM receipt_regiva_index "
    "WHERE order_label LIKE 'VS-%' LIMIT 5"
):
    print(r)

c.close()
