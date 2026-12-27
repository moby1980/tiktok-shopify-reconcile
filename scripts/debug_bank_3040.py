"""Cerca movimento banca 30.40 e candidati abbinamento."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from tiktok_shopify_reconcile.bank_bonifico_suggest import (
    bonifico_suggestion_detail,
    suggest_shopify_orders_for_bonifico,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

db = Path("data/reconcile.db")
conn = sqlite3.connect(db)
ensure_extended_schema(conn)

print("=== Banca credit ~30.40 ===")
bank_rows = conn.execute(
    """
    SELECT id, booking_date, credit, debit, description, reg_iva, order_label, shopify_order_labels
    FROM bank_transactions
    WHERE credit IS NOT NULL AND ABS(credit - 30.40) < 0.02
    ORDER BY booking_date DESC
    """
).fetchall()
for r in bank_rows:
    print(r)
    row = {
        "id": r[0],
        "booking_date": r[1],
        "credit": r[2],
        "description": r[4],
    }
    sug = suggest_shopify_orders_for_bonifico(conn, row)
    print("  suggerimenti:", sug[:5] if sug else "—")
    if sug:
        print("  dettaglio:", bonifico_suggestion_detail(conn, sug[0], row))

print("\n=== Banca credit 30.00-31.00 (unmatched bonifico) ===")
for r in conn.execute(
    """
    SELECT id, booking_date, credit, description, reg_iva, order_label
    FROM bank_transactions
    WHERE credit BETWEEN 30.00 AND 31.00
      AND (order_label IS NULL OR TRIM(order_label) = '')
      AND (shopify_order_labels IS NULL OR TRIM(shopify_order_labels) = '')
    ORDER BY booking_date DESC LIMIT 15
    """
):
    print(r)

print("\n=== Shopify ordini total ~30.40 bonifico ===")
for r in conn.execute(
    """
    SELECT shopify_order_id, order_name, customer_name, total_sales, order_date, payment_method, financial_status
    FROM shopify_orders
    WHERE total_sales BETWEEN 29.5 AND 31.5
      AND (payment_method LIKE '%Bonifico%' OR payment_method LIKE '%Bank%' OR payment_method LIKE '%bonifico%')
    ORDER BY order_date DESC LIMIT 15
    """
):
    print(r)

print("\n=== Shopify ordini total ~30.40 (tutti) ===")
for r in conn.execute(
    """
    SELECT shopify_order_id, order_name, customer_name, total_sales, order_date, payment_method
    FROM shopify_orders
    WHERE total_sales BETWEEN 29.9 AND 30.9
    ORDER BY order_date DESC LIMIT 20
    """
):
    print(r)

print("\n=== Shopify ordini total = 30.40 ===")
for r in conn.execute(
    """
    SELECT shopify_order_id, order_name, customer_name, total_sales, order_date, payment_method, financial_status
    FROM shopify_orders
    WHERE total_sales BETWEEN 30.39 AND 30.41
    ORDER BY order_date DESC
    """
):
    print(r)

print("\n=== Banca credit 30.30-30.50 ===")
for r in conn.execute(
    """
    SELECT id, booking_date, credit, description, reg_iva, order_label
    FROM bank_transactions
    WHERE credit BETWEEN 30.30 AND 30.50
    ORDER BY booking_date DESC
    """
):
    print(r)

print("\n=== Banca entrate recenti non abbinate (giu 2026+) ===")
for r in conn.execute(
    """
    SELECT id, booking_date, credit, description, reg_iva, order_label
    FROM bank_transactions
    WHERE credit IS NOT NULL AND credit > 0
      AND booking_date >= '2026-06-01'
      AND (order_label IS NULL OR TRIM(order_label) = '')
      AND (shopify_order_labels IS NULL OR TRIM(shopify_order_labels) = '')
    ORDER BY booking_date DESC
    """
):
    print(r)

print("\n=== Max data banca ===")
print(conn.execute("SELECT MAX(booking_date), COUNT(*) FROM bank_transactions").fetchone())

pp_cols = [x[1] for x in conn.execute("PRAGMA table_info(paypal_transactions)")]
print("paypal cols", [x for x in pp_cols if 'date' in x or 'amount' in x])

print("\n=== PayPal net ~30.40 ===")
for r in conn.execute(
    """
    SELECT id, net_amount, name, custom_field, type
    FROM paypal_transactions
    WHERE net_amount BETWEEN 30.39 AND 30.41
    LIMIT 10
    """
):
    print(r)

print("\n=== Prodotto 24.90 + sped pending bonifico ===")
for r in conn.execute(
    """
    SELECT o.order_name, o.customer_name, o.total_sales, o.shipping_amount, o.financial_status, o.order_date
    FROM shopify_orders o
    JOIN shopify_order_line_items li ON li.shopify_order_id = o.shopify_order_id
    WHERE li.lineitem_price = '24.90'
      AND o.payment_method LIKE '%Bank%'
    ORDER BY o.order_date DESC
    """
):
    sh = float(r[3] or 0)
    print(r, "→ 24.90+", sh, "=", round(24.9 + sh, 2))

conn.close()
