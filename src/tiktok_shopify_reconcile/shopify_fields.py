"""Colonne anagrafiche Shopify (export CSV e, in futuro, sync API)."""

from __future__ import annotations

# Colonne aggiornabili su ordini già presenti (re-import export dettagliato).
SHOPIFY_ENRICHMENT_COLUMNS: tuple[str, ...] = (
    "shopify_customer_id",
    "billing_company",
    "billing_address1",
    "billing_address2",
    "billing_city",
    "billing_zip",
    "billing_province",
    "billing_country",
    "billing_phone",
    "shipping_name",
    "shipping_company",
    "shipping_address1",
    "shipping_address2",
    "shipping_city",
    "shipping_zip",
    "shipping_province",
    "shipping_country",
    "shipping_phone",
    "customer_note",
)
