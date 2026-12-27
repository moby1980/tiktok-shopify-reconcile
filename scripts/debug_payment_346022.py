import sqlite3

c = sqlite3.connect("data/reconcile.db")
c.row_factory = sqlite3.Row

pid = "3460229986429671950"
print("=== tiktok_order_details for payment ===")
for r in c.execute(
    """
    SELECT tiktok_order_id, payment_id, order_amount, fees
    FROM tiktok_order_details
    WHERE payment_id = ? OR CAST(payment_id AS TEXT) = ?
    """,
    (pid, pid),
):
    print(dict(r))
    tid = r["tiktok_order_id"]
    for o in c.execute(
        """
        SELECT order_label, total_sales, customer_name
        FROM shopify_orders WHERE tiktok_order_id = ?
        """,
        (str(tid),),
    ):
        print("  shopify:", dict(o))

print("\n=== sum order amounts in payment ===")
rows = c.execute(
    """
    SELECT d.tiktok_order_id, s.total_sales, s.order_label
    FROM tiktok_order_details d
    LEFT JOIN shopify_orders s ON TRIM(CAST(s.tiktok_order_id AS TEXT)) = TRIM(CAST(d.tiktok_order_id AS TEXT))
    WHERE d.payment_id = ?
    """,
    (pid,),
).fetchall()
total = sum(float(r["total_sales"] or 0) for r in rows)
print("orders", [dict(r) for r in rows])
print("sum total_sales", total)

c.close()
