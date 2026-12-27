"""Cerca Rosa Amendola in DB e su GLS ListSped."""
from __future__ import annotations

from pathlib import Path

import sqlite3

from tiktok_shopify_reconcile.gls_labelservice import (
    _extract_result_xml,
    _parse_list_parcel_xml,
    _soap_call_params,
    gls_labelservice_config_from_env,
    list_sped_on_gls,
)
from tiktok_shopify_reconcile.shopify_api import load_env_file

load_env_file()
db = Path("data/reconcile.db")
conn = sqlite3.connect(db)
print("=== DB monitor Amendola ===")
for r in conn.execute(
    """
    SELECT m.num_spedizione, m.order_name, m.source, m.recipient_city, m.ship_date, m.hidden
    FROM gls_shipment_monitor m
    LEFT JOIN shopify_orders o ON o.shopify_order_id = m.shopify_order_id
    LEFT JOIN shipping s ON s.id = m.shipping_id
    WHERE COALESCE(o.customer_name,'') LIKE '%Amendola%'
       OR COALESCE(o.shipping_name,'') LIKE '%Amendola%'
       OR COALESCE(s.recipient_name,'') LIKE '%Amendola%'
    """
):
    print(r)
print("=== DB shipping Amendola ===")
for r in conn.execute(
    "SELECT id, order_name, recipient_name, tracking_number, status FROM shipping WHERE recipient_name LIKE '%Amendola%'"
):
    print(r)
print("=== Shopify #2744 ===")
for r in conn.execute(
    "SELECT shopify_order_id, order_name, customer_name, order_date FROM shopify_orders WHERE order_name = '#2744'"
):
    print(r)
print("=== shipping #2744 ===")
for r in conn.execute(
    "SELECT id, order_name, recipient_name, tracking_number, status FROM shipping WHERE order_name = '#2744' OR shopify_order_id = 8438325969232"
):
    print(r)
conn.close()

cfg = gls_labelservice_config_from_env()
print("GLS ready:", cfg.is_ready, "cliente", cfg.codice_cliente)
base = {
    "SedeGls": cfg.sede,
    "CodiceClienteGls": cfg.codice_cliente,
    "PasswordClienteGls": cfg.password,
}
for stato in ("0", "1"):
    rows = list_sped_on_gls(cfg, stato=stato)
    print(f"\n=== GLS stato={stato} count={len(rows)} ===")
    for row in rows:
        name = row.get("DenominazioneDestinatario") or ""
        if "Amendola" in name or "Rosa" in name:
            print("MATCH:", row)
        print(row.get("NumSpedizione"), name, row.get("RiferimentiCliente"))

for start, end in (("2026-06-01", "2026-07-01"), ("2026-05-01", "2026-06-01")):
    soap = _soap_call_params(
        cfg, method="ListSpedPeriod", params={**base, "DataInizio": start, "DataFine": end}
    )
    raw = _extract_result_xml(soap, "ListSpedPeriodResult")
    rows = _parse_list_parcel_xml(raw)
    print(f"\n=== ListSpedPeriod {start}..{end} count={len(rows)} ===")
    for row in rows:
        name = row.get("DenominazioneDestinatario") or ""
        if "Amendola" in name:
            print("MATCH:", row)
