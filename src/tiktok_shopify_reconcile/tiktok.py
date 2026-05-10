from __future__ import annotations

from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.columns import dedupe_columns, snake_case


def _pick_sheet(
    sheet_names: list[str],
    preferred: list[str] | None,
    hints: tuple[str, ...],
    *,
    exclude: frozenset[str] | None = None,
) -> str:
    exclude = exclude or frozenset()
    candidates = [n for n in sheet_names if n not in exclude]
    if not candidates:
        raise ValueError(f"No sheets left after exclude {exclude!r}. Available: {sheet_names!r}")

    if preferred:
        lower_map = {n.lower(): n for n in candidates}
        for p in preferred:
            key = p.strip().lower()
            if key in lower_map:
                return lower_map[key]
        for n in candidates:
            nl = n.lower()
            for p in preferred:
                if p.strip().lower() in nl:
                    return n
        raise ValueError(f"Sheet not found. Tried {preferred!r}. Available: {candidates!r}")

    lower_map = {n.lower(): n for n in candidates}
    for hint in hints:
        h = hint.lower()
        if h in lower_map:
            return lower_map[h]
    for n in candidates:
        nl = n.lower()
        for hint in hints:
            if hint.lower() in nl:
                return n
    raise ValueError(f"Could not pick sheet from hints {hints!r}. Available: {candidates!r}")


def normalize_dataframe_columns(df: pd.DataFrame) -> pd.DataFrame:
    raw = [snake_case(c) for c in df.columns]
    df = df.copy()
    df.columns = dedupe_columns(raw)
    return df


def guess_tiktok_order_id_column(df: pd.DataFrame) -> str | None:
    """Heuristic: column name or mostly long numeric IDs.

    On the **Payments** sheet, *Payment ID* is not the TikTok order id — skip name
    patterns like ``payment_id`` so we do not join on the wrong key.
    """
    for col in df.columns:
        cl = str(col).lower().replace(" ", "_")
        if "payment" in cl and "id" in cl and "order" not in cl:
            continue
        if "tiktok" in cl and "order" in cl:
            return col
        if cl in ("order_id", "orderid", "tiktok_order_id"):
            return col
        if "order" in cl and "id" in cl and "product" not in cl and "line" not in cl:
            return col

    best_col = None
    best_score = 0.0
    for col in df.columns:
        cl = str(col).lower().replace(" ", "_")
        if "payment" in cl and "id" in cl and "order" not in cl:
            continue
        s = df[col].dropna().astype(str).str.replace(r"\.0$", "", regex=True)
        if s.empty:
            continue
        score = s.str.fullmatch(r"\d{12,}").mean()
        if score > best_score:
            best_score = score
            best_col = col
    if best_score >= 0.3:
        return best_col
    return None


def guess_payment_date_column(df: pd.DataFrame) -> str | None:
    """Pick a likely payment/settlement date column on the payments sheet.

    TikTok income exports often have both *Payment initiation date* and
    *Payment completion date* (``payment_initiation_date`` / ``payment_completion_date``
    after normalisation). We prefer **completion** for reconciliation.
    """
    best_col, best_score = None, 0.0
    for col in df.columns:
        if col in ("tiktok_order_id", "row_hash", "recon_payment_date", "recon_payment_amount"):
            continue
        cl = str(col).lower()
        name = 0.0
        if "completion" in cl and "date" in cl:
            name = 14.0
        elif "initiation" in cl and "date" in cl:
            name = 7.5
        elif "payment" in cl and "date" in cl:
            name = 10.0
        elif "settlement" in cl and "date" in cl:
            name = 9.5
        elif "settle" in cl and "date" in cl:
            name = 9.0
        elif "payout" in cl and "date" in cl:
            name = 8.5
        elif "paid" in cl and ("date" in cl or "time" in cl):
            name = 8.0
        elif "clearing" in cl and "date" in cl:
            name = 7.5
        elif "transaction" in cl and "date" in cl:
            name = 7.0
        elif cl.endswith("_at") and ("pay" in cl or "settle" in cl or "payout" in cl):
            name = 6.0
        elif "date" in cl or cl.endswith("_at"):
            name = 2.0
        if "order" in cl and ("creat" in cl or "place" in cl or "submit" in cl):
            name -= 6.0

        sample = df[col].dropna()
        if sample.empty:
            continue
        head = sample.head(min(400, len(sample)))
        parsed = pd.to_datetime(head, errors="coerce", utc=False, dayfirst=False)
        parse_ratio = float(parsed.notna().mean()) if len(head) else 0.0
        score = name + parse_ratio * 4.0
        if score > best_score:
            best_score, best_col = score, col
    if best_col is not None and best_score >= 4.0:
        return best_col
    return None


def guess_payment_amount_column(df: pd.DataFrame) -> str | None:
    """Pick a likely paid / settlement amount column on the payments sheet."""
    best_col, best_score = None, 0.0
    for col in df.columns:
        if col in ("tiktok_order_id", "row_hash", "recon_payment_date", "recon_payment_amount"):
            continue
        cl = str(col).lower()
        name = 0.0
        if "payment" in cl and ("amount" in cl or "amt" in cl or "total" in cl):
            name = 10.0
        elif "settlement" in cl and ("amount" in cl or "amt" in cl):
            name = 10.0
        elif "payout" in cl and ("amount" in cl or "amt" in cl):
            name = 9.0
        elif "paid" in cl and ("amount" in cl or "amt" in cl):
            name = 8.5
        elif cl in ("amount", "total_amount", "payment_amount", "paid_amount", "net_amount"):
            name = 7.5
        elif "amount" in cl or "total" in cl or "amt" in cl:
            name = 4.0
        if "quantity" in cl or cl in ("qty", "quantity") or "qty" in cl:
            name -= 10.0
        if "order" in cl and "id" in cl:
            name -= 5.0
        if (cl.endswith("_id") or cl == "id") and "amount" not in cl and "amt" not in cl:
            name -= 12.0

        sample = df[col].dropna()
        if sample.empty:
            continue
        head = sample.head(min(400, len(sample)))
        num = pd.to_numeric(head, errors="coerce")
        num_ratio = float(num.notna().mean()) if len(head) else 0.0
        score = name + num_ratio * 5.0
        if score > best_score:
            best_score, best_col = score, col
    if best_col is not None and best_score >= 5.0:
        return best_col
    return None


def _series_as_payment_date_text(series: pd.Series) -> pd.Series:
    dt = pd.to_datetime(series, errors="coerce", utc=False, dayfirst=False)
    out: list[str | None] = []
    for i in range(len(series)):
        d = dt.iloc[i]
        if pd.notna(d):
            out.append(d.strftime("%Y-%m-%d"))
            continue
        v = series.iloc[i]
        if pd.isna(v):
            out.append(None)
            continue
        s = str(v).strip()
        out.append(s if s else None)
    return pd.Series(out, index=series.index, dtype=object)


def load_tiktok_workbook(
    path: str | Path,
    *,
    order_details_sheet: str | None = None,
    payments_sheet: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, str, str, str | None, str | None, str | None, str | None]:
    xls = pd.ExcelFile(path)
    names = list(xls.sheet_names)

    orders_name = _pick_sheet(
        names,
        [order_details_sheet] if order_details_sheet else None,
        ("order details", "order_details", "orders", "order detail"),
    )
    payments_name = _pick_sheet(
        names,
        [payments_sheet] if payments_sheet else None,
        ("payments", "payment", "payements", "settlements"),
        exclude=frozenset({orders_name}),
    )

    if payments_name == orders_name:
        raise ValueError(
            f"Orders and payments resolved to the same sheet {orders_name!r}. "
            "Pass --order-sheet and --payments-sheet explicitly."
        )

    orders_raw = pd.read_excel(xls, sheet_name=orders_name)
    payments_raw = pd.read_excel(xls, sheet_name=payments_name)

    orders = normalize_dataframe_columns(orders_raw)
    payments = normalize_dataframe_columns(payments_raw)

    oid_orders = guess_tiktok_order_id_column(orders)
    oid_payments = guess_tiktok_order_id_column(payments)

    if oid_orders:
        orders["tiktok_order_id"] = (
            orders[oid_orders].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
        )
    else:
        orders["tiktok_order_id"] = None

    if oid_payments:
        payments["tiktok_order_id"] = (
            payments[oid_payments].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
        )
    else:
        payments["tiktok_order_id"] = None

    pay_date_col = guess_payment_date_column(payments)
    pay_amt_col = guess_payment_amount_column(payments)
    if pay_date_col:
        payments["recon_payment_date"] = _series_as_payment_date_text(payments[pay_date_col])
    else:
        payments["recon_payment_date"] = None
    if pay_amt_col:
        payments["recon_payment_amount"] = pd.to_numeric(payments[pay_amt_col], errors="coerce")
    else:
        payments["recon_payment_amount"] = None

    return (
        orders,
        payments,
        orders_name,
        payments_name,
        oid_orders,
        oid_payments,
        pay_date_col,
        pay_amt_col,
    )
