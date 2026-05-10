from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import pandas as pd

ShopifyExportStore = Literal["VC", "VS"]

# Vanille Cosmetics (export VC): colonna Name tipo #2393
_VC_ORDER_RE = re.compile(r"^\s*#(\d+)\s*$")
# Vanille Shop (export VS): colonna Name tipo VS-1132 o VS_1132 (anche sotto-ordine VS-1128.1)
_VS_ORDER_RE = re.compile(r"^\s*VS[-_](\d+(?:\.\d+)?)\s*$", re.IGNORECASE)


def normalize_vc_order_label(name: str) -> str:
    """Restituisce l'etichetta unificata VC: sempre ``#`` + numero (es. ``#2393``)."""
    raw = (name or "").strip()
    m = _VC_ORDER_RE.match(raw)
    if not m:
        raise ValueError(
            f"Nome ordine VC non riconosciuto (atteso #NUMERO): {name!r}"
        )
    return f"#{m.group(1)}"


def normalize_vs_order_label(name: str) -> str:
    """
    Restituisce l'etichetta unificata VS: ``VS_`` + numero, come ``VS_1132``.
    Accetta in input ``VS-1132`` o ``VS_1132``; normalizza il trattino in underscore.
    """
    raw = (name or "").strip()
    m = _VS_ORDER_RE.match(raw)
    if not m:
        raise ValueError(
            f"Nome ordine VS non riconosciuto (atteso VS-NUMERO o VS_NUMERO): {name!r}"
        )
    return f"VS_{m.group(1)}"


def unified_order_label(name: str, store: ShopifyExportStore) -> str:
    """Etichetta coerente per export Shopify: VC → ``#NNNN``, VS → ``VS_NNNN``."""
    if store == "VC":
        return normalize_vc_order_label(name)
    return normalize_vs_order_label(name)


def add_order_labels_to_export_df(
    df: pd.DataFrame,
    store: ShopifyExportStore,
    *,
    name_column: str = "Name",
) -> pd.DataFrame:
    """
    Aggiunge colonne:
    - ``store``: VC o VS
    - ``order_name_raw``: valore originale della colonna Name
    - ``order_label``: etichetta normalizzata (#… per VC, VS_… per VS)
    """
    if name_column not in df.columns:
        raise ValueError(f"Colonna mancante {name_column!r}; colonne: {list(df.columns)}")

    out = df.copy()
    out["store"] = store
    out["order_name_raw"] = out[name_column].astype(str).str.strip()
    out["order_label"] = out["order_name_raw"].map(lambda x: unified_order_label(x, store))
    return out


def load_shopify_orders_export_labeled(
    path: str | Path,
    store: ShopifyExportStore,
    *,
    name_column: str = "Name",
    encoding: str = "utf-8",
) -> pd.DataFrame:
    """Legge un CSV export ordini Shopify (VC o VS) e aggiunge ``order_label`` uniforme."""
    df = pd.read_csv(path, encoding=encoding)
    df.columns = [c.strip() for c in df.columns]
    return add_order_labels_to_export_df(df, store, name_column=name_column)


def merge_labeled_vc_vs_exports(
    vc_path: str | Path,
    vs_path: str | Path,
    *,
    encoding: str = "utf-8",
) -> pd.DataFrame:
    """Carica entrambi gli export e li concatena con etichette coerenti."""
    vc = load_shopify_orders_export_labeled(vc_path, "VC", encoding=encoding)
    vs = load_shopify_orders_export_labeled(vs_path, "VS", encoding=encoding)
    return pd.concat([vc, vs], ignore_index=True)
