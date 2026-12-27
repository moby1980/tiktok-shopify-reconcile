import sqlite3

c = sqlite3.connect("data/reconcile.db")

print("=== stripe_payouts for bank 370 or 24.76 ===")
for r in c.execute(
    """
    SELECT id, payout_id, amount_eur, arrival_date, bank_transaction_id, goodbarber_order_id
    FROM stripe_payouts
    WHERE bank_transaction_id = 370 OR ABS(amount_eur - 24.76) < 0.02
    """
):
    print(r)

print("\n=== tiktok payments 2025-06-03 ===")
for r in c.execute(
    """
    SELECT payment_id, amount, order_id
    FROM tiktok_payments
    WHERE payment_date LIKE '2025-06-03%' OR settlement_date LIKE '2025-06-03%'
    LIMIT 15
    """
):
    print(r)

print("\n=== bank row description ===")
for r in c.execute(
    "SELECT id, description, credit, reconcile_ref FROM bank_transactions WHERE id=370"
):
    print(r)

c.close()
