"""Etichette italiane per intestazioni colonne nelle tabelle web /browse."""

from __future__ import annotations

from tiktok_shopify_reconcile.pn_notes import reg_pn_is_anomaly

__all__ = ["reg_pn_is_anomaly"]

SHOPIFY_BROWSE_COL_LABELS: dict[str, str] = {
    "payment_method": "Pagam.",
    "paid_at": "Pagato",
    "total_sales": "Tot.€",
    "subtotal": "Subtot.",
    "shipping_amount": "Sped.",
    "taxes": "Tasse",
    "discount_code": "Sconto cod.",
    "discount_amount": "Sconto €",
    "shipping_method": "Corrisp.",
    "financial_status": "St. pag.",
    "fulfillment_status": "Evad.",
    "currency": "Val.",
    "customer_email": "Email",
    "customer_name": "Cliente",
    "tags_concat": "Tag",
    "tiktok_order_id": "ID TikTok",
    "export_source": "Store",
    "order_source": "Canale",
}

SHOPIFY_PAYMENTS_COL_LABELS: dict[str, str] = {
    "shopify_payout_id": "Payout ID",
    "issued_at": "Emesso",
    "status": "Stato",
    "transaction_type": "Tipo",
    "net_amount": "Netto",
    "gross_amount": "Lordo",
    "currency": "Val.",
    "recon_payout_date": "Data payout",
    "recon_payout_amount": "Imp. payout",
    "export_source": "Store",
    "imported_at": "Importato",
}

PAYOUT_TX_COL_LABELS: dict[str, str] = {
    "order_name": "Ordine",
    "source_order_transaction_id": "ID trans. ordine",
    "shopify_order_id": "ID ordine SH",
    "shopify_payout_id": "Payout ID",
    "transaction_type": "Tipo",
    "source_type": "Sorgente",
    "amount": "Lordo",
    "fee_amount": "Fee",
    "net_amount": "Netto",
    "currency": "Val.",
    "transaction_date": "Data",
    "adjustment_reason": "Motivo adj.",
    "export_source": "Store",
}

TIKTOK_BROWSE_COL_LABELS: dict[str, str] = {
    "order_amount": "Imp. ord.",
    "order_status": "Stato",
    "order_type": "Tipo",
    "currency": "Val.",
    "payment_method": "Pagam.",
    "quantity": "Qtà",
    "sku_id": "SKU ID",
    "seller_sku": "SKU vend.",
    "product_name": "Prodotto",
    "product_title": "Titolo",
    "recipient": "Destinat.",
    "buyer_email": "Email",
    "order_id": "ID ordine",
    "tiktok_payment_id": "ID pag. TT",
    "payment_id": "ID pag. TT",
    "recon_payment_initiation_date": "Emesso",
    "payment_initiation_date": "Emesso",
    "recon_payment_date": "Data pag.",
    "payment_completion_date": "Data pag.",
    "recon_payment_amount": "Importo pag.",
    "payment_amount": "Importo pag.",
}

RECON_BROWSE_COL_LABELS: dict[str, str] = {
    "shopify_order_id": "ID Shopify",
    "shopify_order_name": "Ordine",
    "order_date": "Data ord.",
    "shopify_total_sales": "Tot.€",
    "shopify_tiktok_tag_id": "Tag TikTok",
    "tiktok_principal_payment_date": "Pag. TT",
    "tiktok_principal_payment_amount": "Imp. TT",
    "match_status": "Stato",
}

RECEIPTS_COL_LABELS: dict[str, str] = {
    "regiva_year": "Anno",
    "regiva_number": "Progressivo",
    "shopify_order_id": "ID Shopify",
    "pdf_path": "PDF",
    "created_at": "Creato",
    "imported_at": "Importato",
}

# Colonne comuni (viste reconciliation_detail, matches, …)
COMMON_COL_LABELS: dict[str, str] = {
    "shopify_order_id": "ID Shopify",
    "shopify_order_name": "Ordine",
    "order_date": "Data ord.",
    "paid_at": "Pagato",
    "order_created_at": "Creato",
    "customer_name": "Cliente",
    "payment_method": "Pagam.",
    "total_sales": "Tot.€",
    "tiktok_order_id": "ID TikTok",
    "tiktok_principal_payment_date": "Pag. TT",
    "tiktok_principal_payment_amount": "Imp. TT",
    "bank_transaction_id": "ID banca",
    "booking_date": "Data cont.",
    "credit": "Accredito",
    "debit": "Addebito",
    "reconcile_ref": "Rif. riconc.",
    "match_status": "Stato",
    "paypal_transaction_id": "ID PayPal",
}


def _fallback(col: str, max_len: int = 14) -> str:
    return col.replace("_", " ")[:max_len]


def shopify_browse_col_label(col: str) -> str:
    return SHOPIFY_BROWSE_COL_LABELS.get(col, _fallback(col, 12))


def shopify_payments_col_label(col: str) -> str:
    return SHOPIFY_PAYMENTS_COL_LABELS.get(col, _fallback(col))


def payout_tx_col_label(col: str) -> str:
    return PAYOUT_TX_COL_LABELS.get(col, _fallback(col))


def tiktok_browse_col_label(col: str) -> str:
    return TIKTOK_BROWSE_COL_LABELS.get(col, _fallback(col, 12))


def recon_browse_col_label(col: str) -> str:
    return RECON_BROWSE_COL_LABELS.get(col, _fallback(col))


def receipts_col_label(col: str) -> str:
    return RECEIPTS_COL_LABELS.get(col, _fallback(col))


def browse_column_labels(table: str, columns: list[str]) -> dict[str, str]:
    """Mappa nome colonna DB → intestazione tabella in italiano."""
    label_fn: dict[str, object] = {
        "shopify_orders": shopify_browse_col_label,
        "shopify_order_line_items": shopify_browse_col_label,
        "tiktok_order_details": tiktok_browse_col_label,
        "shopify_payments": shopify_payments_col_label,
        "shopify_payout_transactions": payout_tx_col_label,
        "reconciliation_orders": recon_browse_col_label,
        "reconciliation_detail": lambda c: COMMON_COL_LABELS.get(c, _fallback(c)),
        "receipts": receipts_col_label,
        "reconciliation_matches": lambda c: COMMON_COL_LABELS.get(c, _fallback(c)),
    }
    fn = label_fn.get(table)
    if fn is None:
        return {c: COMMON_COL_LABELS.get(c, _fallback(c)) for c in columns}
    return {c: fn(c) for c in columns}
