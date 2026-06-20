"""Prova singola etichetta MU162 (uso locale)."""
from __future__ import annotations

import sqlite3
import sys

from tiktok_shopify_reconcile.gls_labelservice import (
    create_label_from_shipping,
    gls_labelservice_config_from_env,
    mark_label_created,
    save_label_pdf,
)
from tiktok_shopify_reconcile.shipping import get_shipping_by_id
from tiktok_shopify_reconcile.shopify_api import load_env_file

load_env_file()
cfg = gls_labelservice_config_from_env()
print("MU162 ready:", cfg.is_ready)

conn = sqlite3.connect("data/reconcile.db")
rows = conn.execute(
    "SELECT id, order_name, status, country, is_international, city, province "
    "FROM shipping WHERE status='validata' ORDER BY is_international ASC, id ASC"
).fetchall()
if not rows:
    print("Nessuna riga validata.")
    sys.exit(1)

for r in rows:
    print(" candidate:", r)

sid = rows[0][0]
row = get_shipping_by_id(conn, sid)
assert row is not None
print("\n--- Provo AddParcel id=", sid, "ordine", row.get("order_name"), "---")

res = create_label_from_shipping(row, cfg)
print("success:", res.success)
print("numero_spedizione:", res.numero_spedizione)
print("contatore:", res.contatore_progressivo)
print("pdf bytes:", len(res.label_pdf) if res.label_pdf else 0)
if res.warnings:
    print("warnings:", res.warnings)
if res.error:
    print("ERROR:", res.error)
if res.infolabel_xml:
    print("infolabel snippet:", (res.infolabel_xml or "")[:400])

if res.success:
    if res.label_pdf:
        path = save_label_pdf(sid, res.label_pdf)
        print("PDF saved:", path)
    mark_label_created(conn, sid, res)
    conn.commit()
    print("DB aggiornato -> stampata, tracking:", res.numero_spedizione)

conn.close()
