import sqlite3

c = sqlite3.connect("data/reconcile.db")
c.row_factory = sqlite3.Row

for lbl in ["VS-1132", "#2105", "VS-1027"]:
    o = c.execute(
        "SELECT shopify_order_id, order_label, total_sales, tiktok_order_id, order_date "
        "FROM shopify_orders WHERE order_label = ?",
        (lbl,),
    ).fetchone()
    print("order", dict(o) if o else None)
    if o:
        for li in c.execute(
            "SELECT lineitem_name, lineitem_price FROM shopify_order_line_items "
            "WHERE shopify_order_id = ?",
            (o["shopify_order_id"],),
        ):
            print(" ", dict(li))

for r in c.execute(
    "SELECT order_label, regiva_number FROM receipt_regiva_index "
    "WHERE order_label IN ('VS-1132', 'VS-1027')"
):
    print("reg", dict(r))

c.close()
