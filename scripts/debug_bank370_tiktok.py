import sqlite3

c = sqlite3.connect("data/reconcile.db")

print("=== tiktok payments for VS-1027 ===")
for r in c.execute(
    """
    SELECT tiktok_order_id, recon_payment_amount, recon_payment_date, payment_amount
    FROM tiktok_payments
    WHERE tiktok_order_id = '576747380583667815'
    """
):
    print(r)

print("\n=== tiktok payments 2025-06-03 ===")
for r in c.execute(
    """
    SELECT tiktok_order_id, recon_payment_amount, recon_payment_date
    FROM tiktok_payments
    WHERE recon_payment_date LIKE '2025-06-03%'
    LIMIT 10
    """
):
    print(r)

print("\n=== shopify orders 1027 ===")
for r in c.execute(
    """
    SELECT shopify_order_id, order_label, total_sales, customer_name
    FROM shopify_orders
    WHERE order_label IN ('#1027', 'VS-1027') OR order_name LIKE '%1027%'
    """
):
    print(r)

print("\n=== tiktok payment 24.76 full row ===")
for r in c.execute(
    """
    SELECT *
    FROM tiktok_payments
    WHERE recon_payment_amount = '24.76' OR recon_payment_amount = 24.76
    """
):
    print(r)

print("\n=== receipt_regiva_index 1027 ===")
for r in c.execute(
    """
    SELECT order_label, regiva_number, payment_prefix, shopify_order_id
    FROM receipt_regiva_index
    WHERE order_label LIKE '%1027%'
    """
):
    print(r)

c.close()
