import sqlite3

c = sqlite3.connect("data/reconcile.db")
for r in c.execute(
    "SELECT order_label, regiva_number, payment_prefix, shopify_order_id "
    "FROM receipt_regiva_index WHERE regiva_number BETWEEN 186 AND 187"
):
    print(r)
c.close()
