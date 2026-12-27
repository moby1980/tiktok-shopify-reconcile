import sqlite3

c = sqlite3.connect("data/reconcile.db")
print("=== movimenti esatti 30.40 ===")
for r in c.execute(
    "SELECT id, booking_date, debit, credit, description, order_label FROM bank_transactions WHERE debit = 30.4 OR credit = 30.4"
):
    print(r)

print("\n=== ordine #2174 (payout Shopify 30.41) ===")
for r in c.execute(
    "SELECT order_name, customer_name, total_sales, payment_method, financial_status, order_date FROM shopify_orders WHERE order_name = '#2174'"
):
    print(r)

print("\n=== transazioni Shopify ~30.40 net ===")
for r in c.execute(
    """
    SELECT shopify_payout_id, order_name, net_amount, type
    FROM shopify_payout_transactions
    WHERE net_amount BETWEEN 30.39 AND 30.42
    """
):
    print(r)

print("\n=== incassi Stripe in banca ~30 (non bonifico cliente) ===")
for r in c.execute(
    """
    SELECT id, booking_date, credit, description, order_label
    FROM bank_transactions
    WHERE credit BETWEEN 30.3 AND 30.5
      AND description LIKE '%STRIPE%'
    """
):
    print(r)

c.close()
