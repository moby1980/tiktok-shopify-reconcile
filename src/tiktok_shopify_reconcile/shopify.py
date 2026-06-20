from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import pandas as pd

from tiktok_shopify_reconcile.shopify_export_orders import (
    ShopifyExportStore,
    add_order_labels_to_export_df,
)
from tiktok_shopify_reconcile.shopify_fields import SHOPIFY_ENRICHMENT_COLUMNS

TIKTOK_TAG_PATTERNS = (
    re.compile(r"TikTokOrderID:(\d+)", re.I),
    re.compile(r"TikTok\s*Shop\s*#(\d+)", re.I),
)


def extract_tiktok_id_from_text(text: str) -> str | None:
    if not text or not isinstance(text, str):
        return None
    for pat in TIKTOK_TAG_PATTERNS:
        m = pat.search(text.strip())
        if m:
            return m.group(1)
    return None


def extract_tiktok_id_from_tags_concat(tags_concat: str) -> str | None:
    if not tags_concat or not isinstance(tags_concat, str):
        return None
    for part in tags_concat.split("|"):
        tid = extract_tiktok_id_from_text(part)
        if tid:
            return tid
    return None


def infer_shopify_export_store(path: str | Path) -> ShopifyExportStore | None:
    stem = Path(path).stem.upper()
    if stem.startswith("VC_"):
        return "VC"
    if stem.startswith("VS_"):
        return "VS"
    return None


def _detect_export_kind(df: pd.DataFrame) -> Literal["legacy", "detailed"]:
    cols = set(df.columns)
    if "Order ID" in cols and "Order name" in cols:
        return "legacy"
    if "Id" in cols and ("Lineitem name" in cols or "Lineitem quantity" in cols):
        return "detailed"
    raise ValueError(
        "Shopify CSV non riconosciuto: servono colonne legacy (Order ID, Order name) "
        "oppure export dettagliato (Id, Lineitem …)."
    )


def _order_date_from_created_at(val: object) -> tuple[str | None, str | None]:
    """(YYYY-MM-DD per filtri/ordinamento, stringa originale CSV)."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None, None
    s = str(val).strip()
    if not s:
        return None, None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10], s
    return None, s


def _hdr_float(hdr: pd.Series, col: str) -> float | None:
    if col not in hdr.index:
        return None
    v = hdr[col]
    if pd.isna(v):
        return None
    t = pd.to_numeric(v, errors="coerce")
    return None if pd.isna(t) else float(t)


def _calendar_year_from_order_row(r: pd.Series) -> int | None:
    """Anno calendario da order_date, poi paid_at, poi order_created_at."""
    for key in ("order_date", "paid_at", "order_created_at"):
        if key not in r.index:
            continue
        val = r[key]
        if val is None or (isinstance(val, float) and pd.isna(val)):
            continue
        d, _ = _order_date_from_created_at(val)
        if d and len(d) >= 4 and str(d)[:4].isdigit():
            return int(str(d)[:4])
    return None


def _filter_shopify_by_order_year(
    orders_df: pd.DataFrame,
    lines_df: pd.DataFrame,
    order_year: int | None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    if order_year is None or orders_df.empty:
        return orders_df, lines_df
    mask = orders_df.apply(
        lambda row: _calendar_year_from_order_row(row) == order_year,
        axis=1,
    )
    kept_ids = set(orders_df.loc[mask, "shopify_order_id"].astype(int))
    o = orders_df[orders_df["shopify_order_id"].isin(kept_ids)].copy()
    li = lines_df[lines_df["shopify_order_id"].isin(kept_ids)].copy() if not lines_df.empty else lines_df
    return o, li


def _agg_tags(series: pd.Series) -> str:
    parts: list[str] = []
    for x in series.dropna().astype(str):
        x = x.strip()
        if x:
            parts.append(x)
    return "|".join(sorted(set(parts)))


def _legacy_orders_from_df(df: pd.DataFrame) -> pd.DataFrame:
    required = {"Order ID", "Order name", "Customer name", "Order tag", "Total sales"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Shopify CSV missing columns: {sorted(missing)}")
    agg_kw: dict = {
        "order_name": ("Order name", "first"),
        "customer_name": ("Customer name", "first"),
        "total_sales": ("Total sales", "max"),
        "tags_concat": ("Order tag", _agg_tags),
    }
    if "Created at" in df.columns:
        agg_kw["order_created_at"] = ("Created at", "first")
    if "Paid at" in df.columns:
        agg_kw["paid_at"] = ("Paid at", "first")
    grouped = (
        df.groupby("Order ID", as_index=False)
        .agg(**agg_kw)
        .rename(columns={"Order ID": "shopify_order_id"})
    )
    grouped["shopify_order_id"] = grouped["shopify_order_id"].astype("int64")
    grouped["tiktok_order_id"] = grouped["tags_concat"].map(extract_tiktok_id_from_tags_concat)
    grouped["customer_email"] = None
    grouped["currency"] = None
    grouped["financial_status"] = None
    grouped["fulfillment_status"] = None
    grouped["order_source"] = None
    grouped["export_source"] = None
    grouped["order_label"] = grouped["order_name"].astype(str)

    if "paid_at" not in grouped.columns:
        grouped["paid_at"] = None
    else:
        grouped["paid_at"] = grouped["paid_at"].apply(
            lambda x: None if pd.isna(x) else (str(x).strip() or None)
        )
    if "order_created_at" not in grouped.columns:
        grouped["order_created_at"] = None
    else:
        grouped["order_created_at"] = grouped["order_created_at"].apply(
            lambda x: None if pd.isna(x) else (str(x).strip() or None)
        )

    def _legacy_row_order_date(row: pd.Series) -> str | None:
        pa = row["paid_at"] if "paid_at" in row.index else None
        if pa:
            d, _ = _order_date_from_created_at(pa)
            if d:
                return d
        oc = row["order_created_at"] if "order_created_at" in row.index else None
        if oc:
            d2, _ = _order_date_from_created_at(oc)
            return d2
        return None

    grouped["order_date"] = grouped.apply(_legacy_row_order_date, axis=1)

    for col in (
        "subtotal",
        "shipping_amount",
        "taxes",
        "discount_code",
        "discount_amount",
        "shipping_method",
        "payment_method",
        *SHOPIFY_ENRICHMENT_COLUMNS,
    ):
        grouped[col] = None

    return grouped[
        [
            "shopify_order_id",
            "order_name",
            "customer_name",
            "total_sales",
            "tags_concat",
            "tiktok_order_id",
            "customer_email",
            "currency",
            "financial_status",
            "fulfillment_status",
            "order_source",
            "export_source",
            "order_label",
            "order_date",
            "order_created_at",
            "paid_at",
            "subtotal",
            "shipping_amount",
            "taxes",
            "discount_code",
            "discount_amount",
            "shipping_method",
            "payment_method",
            *SHOPIFY_ENRICHMENT_COLUMNS,
        ]
    ]


def _empty_line_items_df() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "shopify_order_id",
            "line_index",
            "lineitem_quantity",
            "lineitem_name",
            "lineitem_price",
            "lineitem_compare_at_price",
            "lineitem_sku",
            "lineitem_fulfillment_status",
            "vendor",
            "created_at",
            "export_source",
        ]
    )


def _cell_str(row: pd.Series, col: str) -> str | None:
    if col not in row.index:
        return None
    v = row[col]
    if pd.isna(v):
        return None
    s = str(v).strip()
    return s if s else None


def _cell_str_first(row: pd.Series, *columns: str) -> str | None:
    for col in columns:
        val = _cell_str(row, col)
        if val:
            return val
    return None


def _order_enrichment_from_hdr(hdr: pd.Series) -> dict[str, str | None]:
    """Campi indirizzo / cliente da export ordini dettagliato Shopify."""
    return {
        "shopify_customer_id": _cell_str_first(hdr, "Customer ID", "Customer Id"),
        "billing_company": _cell_str(hdr, "Billing Company"),
        "billing_address1": _cell_str_first(hdr, "Billing Address1", "Billing Street"),
        "billing_address2": _cell_str(hdr, "Billing Address2"),
        "billing_city": _cell_str(hdr, "Billing City"),
        "billing_zip": _cell_str(hdr, "Billing Zip"),
        "billing_province": _cell_str_first(hdr, "Billing Province", "Billing Province Name"),
        "billing_country": _cell_str(hdr, "Billing Country"),
        "billing_phone": _cell_str_first(hdr, "Billing Phone", "Phone"),
        "shipping_name": _cell_str(hdr, "Shipping Name"),
        "shipping_company": _cell_str(hdr, "Shipping Company"),
        "shipping_address1": _cell_str_first(hdr, "Shipping Address1", "Shipping Street"),
        "shipping_address2": _cell_str(hdr, "Shipping Address2"),
        "shipping_city": _cell_str(hdr, "Shipping City"),
        "shipping_zip": _cell_str(hdr, "Shipping Zip"),
        "shipping_province": _cell_str_first(hdr, "Shipping Province", "Shipping Province Name"),
        "shipping_country": _cell_str(hdr, "Shipping Country"),
        "shipping_phone": _cell_str_first(hdr, "Shipping Phone"),
        "customer_note": _cell_str(hdr, "Note"),
    }


def _null_enrichment() -> dict[str, None]:
    return {col: None for col in SHOPIFY_ENRICHMENT_COLUMNS}


def _detailed_orders_and_lines_from_df(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    work = df.copy()
    # Shopify ripete l'Id solo sulla prima riga ordine; le righe articolo successive hanno Id vuoto.
    work["Id"] = pd.to_numeric(work["Id"], errors="coerce").ffill()
    work = work.dropna(subset=["Id"])
    work["Id"] = work["Id"].astype("int64")

    orders_out: list[dict] = []
    lines_out: list[dict] = []

    for oid, grp in work.groupby("Id", sort=False):
        oid_i = int(oid)
        grp = grp.reset_index(drop=True)
        # Prima riga del gruppo = totali ordine, Paid at, payment, shipping, discount; + primo articolo.
        hdr = grp.iloc[0]

        tags_series = grp["Tags"] if "Tags" in grp.columns else pd.Series(dtype=object)
        tags_concat = _agg_tags(tags_series) if len(tags_series) else ""

        billing = _cell_str(hdr, "Billing Name")
        shipping = _cell_str(hdr, "Shipping Name")
        customer_name = billing or shipping

        total_raw = hdr["Total"] if "Total" in hdr.index else None
        total_sales: float | None
        if total_raw is None or pd.isna(total_raw) or str(total_raw).strip() == "":
            total_sales = None
        else:
            t = pd.to_numeric(total_raw, errors="coerce")
            total_sales = None if pd.isna(t) else float(t)

        order_name = _cell_str(hdr, "Name")
        order_label: str | None = None
        export_source: str | None = None
        if "order_label" in hdr.index:
            order_label = _cell_str(hdr, "order_label")
        if "store" in hdr.index:
            export_source = _cell_str(hdr, "store")

        if not order_label and order_name:
            order_label = order_name

        paid_raw = hdr["Paid at"] if "Paid at" in hdr.index else None
        od_paid, paid_at_store = _order_date_from_created_at(paid_raw)
        created_raw = hdr["Created at"] if "Created at" in hdr.index else None
        od_created, created_store = _order_date_from_created_at(created_raw)
        order_date_final = od_paid or od_created
        paid_at_final = paid_at_store or _cell_str(hdr, "Paid at")

        orders_out.append(
            {
                "shopify_order_id": oid_i,
                "order_name": order_name,
                "customer_name": customer_name,
                "total_sales": total_sales,
                "tags_concat": tags_concat,
                "tiktok_order_id": extract_tiktok_id_from_tags_concat(tags_concat),
                "customer_email": _cell_str(hdr, "Email"),
                "currency": _cell_str(hdr, "Currency"),
                "financial_status": _cell_str(hdr, "Financial Status"),
                "fulfillment_status": _cell_str(hdr, "Fulfillment Status"),
                "order_source": _cell_str(hdr, "Source"),
                "export_source": export_source,
                "order_label": order_label or order_name,
                "order_date": order_date_final,
                "order_created_at": created_store,
                "paid_at": paid_at_final,
                "subtotal": _hdr_float(hdr, "Subtotal"),
                "shipping_amount": _hdr_float(hdr, "Shipping"),
                "taxes": _hdr_float(hdr, "Taxes"),
                "discount_code": _cell_str(hdr, "Discount Code"),
                "discount_amount": _hdr_float(hdr, "Discount Amount"),
                "shipping_method": _cell_str(hdr, "Shipping Method"),
                "payment_method": _cell_str(hdr, "Payment Method"),
                **_order_enrichment_from_hdr(hdr),
            }
        )

        for i in range(len(grp)):
            row = grp.iloc[i]
            line_store = _cell_str(row, "store") if "store" in row.index else export_source
            lines_out.append(
                {
                    "shopify_order_id": oid_i,
                    "line_index": i,
                    "lineitem_quantity": _cell_str(row, "Lineitem quantity"),
                    "lineitem_name": _cell_str(row, "Lineitem name"),
                    "lineitem_price": _cell_str(row, "Lineitem price"),
                    "lineitem_compare_at_price": _cell_str(row, "Lineitem compare at price"),
                    "lineitem_sku": _cell_str(row, "Lineitem sku"),
                    "lineitem_fulfillment_status": _cell_str(row, "Lineitem fulfillment status"),
                    "vendor": _cell_str(row, "Vendor"),
                    "created_at": _cell_str(row, "Created at"),
                    "export_source": line_store,
                }
            )

    return pd.DataFrame(orders_out), pd.DataFrame(lines_out)


def load_shopify_export(
    path: str | Path,
    *,
    export_store: ShopifyExportStore | None = None,
    encoding: str = "utf-8",
    order_year: int | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Carica un export Shopify: ordini (una riga) + righe articolo (export dettagliato)."""
    path = Path(path)
    df = pd.read_csv(path, encoding=encoding)
    df.columns = [c.strip() for c in df.columns]
    kind = _detect_export_kind(df)
    store = export_store if export_store is not None else infer_shopify_export_store(path)

    if kind == "legacy":
        orders_df, lines_df = _legacy_orders_from_df(df), _empty_line_items_df()
    else:
        if store is not None:
            df = add_order_labels_to_export_df(df, store)
        else:
            df = df.copy()
            df["store"] = pd.NA
            df["order_name_raw"] = df["Name"].astype(str).str.strip()
            df["order_label"] = df["order_name_raw"]
        orders_df, lines_df = _detailed_orders_and_lines_from_df(df)

    return _filter_shopify_by_order_year(orders_df, lines_df, order_year)


def merge_shopify_order_frames(dfs: list[pd.DataFrame]) -> pd.DataFrame:
    if not dfs:
        return pd.DataFrame()
    out = pd.concat(dfs, ignore_index=True)
    if out.empty:
        return out
    return out.drop_duplicates(subset=["shopify_order_id"], keep="first")


def merge_shopify_line_item_frames(dfs: list[pd.DataFrame]) -> pd.DataFrame:
    if not dfs:
        return pd.DataFrame()
    return pd.concat(dfs, ignore_index=True)


def load_shopify_orders_csv(
    path: str | Path, encoding: str = "utf-8", order_year: int | None = None
) -> pd.DataFrame:
    """Una riga per ordine Shopify (legacy o dettagliato aggregato)."""
    orders, _lines = load_shopify_export(path, encoding=encoding, order_year=order_year)
    return orders
