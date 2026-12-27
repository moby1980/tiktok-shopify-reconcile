import sqlite3
from pathlib import Path

from tiktok_shopify_reconcile.receipt_archive_import import _extract_pdf_text
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

c = sqlite3.connect("data/reconcile.db")
c.row_factory = sqlite3.Row
ensure_extended_schema(c)

print("=== bank 24.76 ===")
for r in c.execute(
    """
    SELECT id, credit, reconcile_ref, shopify_order_labels, tiktok_payment_ids, tiktok_fee_amount
    FROM bank_transactions
    WHERE booking_date = '2025-06-03' AND ABS(credit - 24.76) < 0.02
    """
):
    print(dict(r))

oid = 6676394180949
print("\n=== order VS-1027 ===")
for r in c.execute(
    """
    SELECT order_label, total_sales, customer_name, tiktok_order_id
    FROM shopify_orders WHERE shopify_order_id = ?
    """,
    (oid,),
):
    print(dict(r))

print("\n=== line items VS-1027 ===")
for r in c.execute(
    """
    SELECT lineitem_name, lineitem_sku, lineitem_quantity, lineitem_price
    FROM shopify_order_line_items
    WHERE shopify_order_id = ?
    ORDER BY line_index
    """,
    (oid,),
):
    print(dict(r))

print("\n=== tiktok payment 24.76 ===")
for r in c.execute(
    """
    SELECT tiktok_order_id, recon_payment_amount, recon_payment_date, payment_id, notes
    FROM tiktok_payments
    WHERE recon_payment_amount = '24.76' OR recon_payment_amount = 24.76
    """
):
    print(dict(r))

print("\n=== orders near 24.76 on tiktok payment day ===")
for r in c.execute(
    """
    SELECT order_label, total_sales, customer_name, tiktok_order_id
    FROM shopify_orders
    WHERE ABS(total_sales - 24.76) < 0.05
       OR ABS(total_sales - 20.80) < 0.05
    ORDER BY order_date
    LIMIT 10
    """
):
    print(dict(r))

print("\n=== FAT 186.pdf text (VS-1027) ===")
text = _extract_pdf_text(Path(r"C:\Users\User\Documents\2025\FAT 2025\186.pdf"))
for line in text.splitlines():
    if any(k in line.lower() for k in ("ordine", "collana", "astro", "spediz", "totale")):
        print(line)

c.close()
