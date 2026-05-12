from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.columns import dedupe_columns, snake_case


def resolve_payments_sheet_column(df: pd.DataFrame, hint: str, *, what: str) -> str:
    """Mappa un'intestazione Excel (o nome già snake_case) alla colonna presente in *df* normalizzato."""
    raw = str(hint).strip()
    if not raw:
        raise ValueError(f"TikTok Payments: {what}: valore vuoto.")
    key = snake_case(raw)
    if key in df.columns:
        return key
    raw_lower = raw.lower()
    for c in df.columns:
        if str(c).lower() == raw_lower:
            return c
    cols = ", ".join(map(str, df.columns))
    raise ValueError(
        f"TikTok Payments: colonna {what} {hint!r} non trovata (snake_case → {key!r}). "
        f"Colonne disponibili: {cols}"
    )


def _tiktok_scalar_id_to_str(val: object) -> str:
    """Normalizza ID ordine (CSV/Excel): niente float scientifici, niente spazi."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    if isinstance(val, bool):
        return ""
    if isinstance(val, (int,)):
        return str(val)
    if isinstance(val, float):
        try:
            d = Decimal(str(val))
            if d == d.to_integral_value():
                return format(int(d), "d")
        except (InvalidOperation, ValueError, OverflowError):
            pass
        s = str(val).strip()
        if "e" in s.lower():
            try:
                return format(int(Decimal(s)), "d")
            except (InvalidOperation, ValueError, OverflowError):
                return ""
        return s
    s = str(val).strip().strip('"')
    if not s or s.lower() in ("nan", "none", "<nat>"):
        return ""
    s = re.sub(r"[\s\t]+", "", s)
    if s.endswith(".0") and s[:-2].replace("-", "").isdigit():
        s = s[:-2]
    if re.fullmatch(r"-?\d+", s):
        try:
            return str(int(Decimal(s)))
        except (InvalidOperation, ValueError):
            return s
    if "e" in s.lower():
        try:
            return format(int(Decimal(s)), "d")
        except (InvalidOperation, ValueError, OverflowError):
            return ""
    return s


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


def _add_recon_order_date_column(orders: pd.DataFrame, *, prefer_first: tuple[str, ...] = ()) -> None:
    """
    Aggiunge ``recon_order_date`` (YYYY-MM-DD) per filtri browse coerenti con Shopify.
    Combina più colonne data con ``fillna`` (es. paid_time vuoto → created_time).
    """
    seen: list[str] = []
    for c in prefer_first:
        if c and c in orders.columns and c not in seen:
            seen.append(c)
    for c in (
        "paid_time",
        "order_created_time",
        "created_time",
        "order_date",
        "payment_time",
        "creation_time",
        "created_at",
    ):
        if c in orders.columns and c not in seen:
            seen.append(c)
    if not seen:
        orders["recon_order_date"] = None
        return
    acc = pd.Series(pd.NaT, index=orders.index)
    for c in seen:
        d = pd.to_datetime(
            orders[c],
            errors="coerce",
            utc=False,
            dayfirst=False,
            format="mixed",
        )
        acc = acc.fillna(d)
    orders["recon_order_date"] = acc.dt.strftime("%Y-%m-%d").where(acc.notna(), None)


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


def _parse_amount_eur_like(val: object) -> float | None:
    """Importi tipo ``24,90 EUR`` o ``22 EUR`` → float."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    s = str(val).strip().strip('"').replace("\t", "")
    if not s or s.lower() in ("nan", "none"):
        return None
    s = (
        s.replace("EUR", "")
        .replace("€", "")
        .replace(" ", "")
        .replace(",", ".")
    )
    try:
        return float(s)
    except ValueError:
        return None


def is_tiktok_seller_orders_csv(path: str | Path) -> bool:
    """Export Seller Center «Tutti ordini» (righe SKU, date US)."""
    path = Path(path)
    if path.suffix.lower() != ".csv":
        return False
    for enc in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            head = pd.read_csv(path, nrows=3, encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return False
    cols = {snake_case(str(c).strip()) for c in head.columns}
    if "order_id" not in cols:
        return False
    if "paid_time" not in cols and "created_time" not in cols:
        return False
    return True


def load_tiktok_seller_orders_csv(
    path: str | Path,
    *,
    encoding: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, str, str, str | None, str | None, str | None, str | None]:
    """
    CSV ordini TikTok Seller (una o più righe per ``Order ID``).
    Date in formato **US mm/dd/yyyy** (``dayfirst=False``).
    Genera un DataFrame **pagamenti** sintetico (1 riga per ordine) da Paid Time + Order Amount.
    """
    path = Path(path)
    last_err: Exception | None = None
    raw: pd.DataFrame | None = None
    for enc in ([encoding] if encoding else ["utf-8", "utf-8-sig", "latin-1"]):
        if enc is None:
            continue
        try:
            raw = pd.read_csv(path, encoding=enc, dtype=str, keep_default_na=False)
            break
        except UnicodeDecodeError as e:
            last_err = e
    if raw is None:
        raise ValueError(f"Impossibile leggere il CSV TikTok (encoding): {last_err}")

    raw.columns = [str(c).strip() for c in raw.columns]
    orders = normalize_dataframe_columns(raw)

    oid_col = guess_tiktok_order_id_column(orders)
    if not oid_col:
        raise ValueError(
            "CSV TikTok: colonna Order ID non trovata. "
            "Verifica che il file sia l’export ordini Seller Center."
        )
    orders["tiktok_order_id"] = orders[oid_col].map(_tiktok_scalar_id_to_str)

    paid_col = "paid_time" if "paid_time" in orders.columns else None
    created_col = "created_time" if "created_time" in orders.columns else None
    amount_col = "order_amount" if "order_amount" in orders.columns else None

    pay_rows: list[dict] = []
    for oid_val, grp in orders.groupby("tiktok_order_id", sort=False):
        dt_series = None
        if paid_col:
            s = pd.to_datetime(
                grp[paid_col],
                errors="coerce",
                utc=False,
                dayfirst=False,
                format="mixed",
            )
            if s.notna().any():
                dt_series = s
        if dt_series is None or not dt_series.notna().any():
            if created_col:
                s2 = pd.to_datetime(
                    grp[created_col],
                    errors="coerce",
                    utc=False,
                    dayfirst=False,
                    format="mixed",
                )
                if s2.notna().any():
                    dt_series = s2
        pay_date = None
        if dt_series is not None and dt_series.notna().any():
            pay_date = dt_series.max().strftime("%Y-%m-%d")

        amt: float | None = None
        if amount_col:
            nums = [_parse_amount_eur_like(x) for x in grp[amount_col]]
            nums = [x for x in nums if x is not None]
            if nums:
                amt = max(nums)

        pay_rows.append(
            {
                "tiktok_order_id": oid_val,
                "recon_payment_date": pay_date,
                "recon_payment_amount": amt,
            }
        )

    payments = pd.DataFrame(pay_rows)
    pay_date_src = paid_col or created_col
    pay_amt_src = amount_col

    _add_recon_order_date_column(
        orders,
        prefer_first=tuple(x for x in (paid_col, created_col) if x),
    )

    return (
        orders,
        payments,
        f"(CSV ordini Seller, {path.name})",
        "(sintetico: 1 riga per Order ID)",
        oid_col,
        "tiktok_order_id",
        pay_date_src,
        pay_amt_src,
    )


def load_tiktok_income(
    path: str | Path,
    *,
    order_details_sheet: str | None = None,
    payments_sheet: str | None = None,
    payments_date_column: str | None = None,
    payments_amount_column: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, str, str, str | None, str | None, str | None, str | None]:
    """Workbook reddito TikTok (.xlsx) oppure CSV «Tutti ordini» Seller Center (.csv)."""
    path = Path(path)
    if path.suffix.lower() == ".csv":
        if payments_date_column or payments_amount_column:
            raise ValueError(
                "Con export CSV ordini TikTok non c'è foglio Payments: non usare "
                "--payments-date-column / --payments-amount-column "
                "(recon_payment_date è sintetica da Paid time / Created time)."
            )
        if not is_tiktok_seller_orders_csv(path):
            raise ValueError(
                "CSV non riconosciuto come export ordini TikTok Seller (colonne Order ID, "
                "Paid Time / Created Time). Per il reddito standard usa il file .xlsx."
            )
        return load_tiktok_seller_orders_csv(path)
    return load_tiktok_workbook(
        path,
        order_details_sheet=order_details_sheet,
        payments_sheet=payments_sheet,
        payments_date_column=payments_date_column,
        payments_amount_column=payments_amount_column,
    )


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
    payments_date_column: str | None = None,
    payments_amount_column: str | None = None,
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
        orders["tiktok_order_id"] = orders[oid_orders].map(_tiktok_scalar_id_to_str)
    else:
        orders["tiktok_order_id"] = None

    if oid_payments:
        payments["tiktok_order_id"] = payments[oid_payments].map(_tiktok_scalar_id_to_str)
    else:
        payments["tiktok_order_id"] = None

    pay_date_col = (
        resolve_payments_sheet_column(
            payments,
            payments_date_column,
            what="data pagamento (→ recon_payment_date)",
        )
        if payments_date_column
        else guess_payment_date_column(payments)
    )
    pay_amt_col = (
        resolve_payments_sheet_column(
            payments,
            payments_amount_column,
            what="importo pagamento (→ recon_payment_amount)",
        )
        if payments_amount_column
        else guess_payment_amount_column(payments)
    )
    if len(payments.index) > 0 and pay_date_col is None:
        raise ValueError(
            "TikTok Payments: nessuna colonna data riconosciuta. "
            "Usa --payments-date-column con l'intestazione Excel esatta "
            '(es. "Payment completion date"). '
            f"Colonne: {', '.join(map(str, payments.columns))}"
        )
    if len(payments.index) > 0 and pay_amt_col is None:
        raise ValueError(
            "TikTok Payments: nessuna colonna importo riconosciuta. "
            "Usa --payments-amount-column con l'intestazione Excel esatta. "
            f"Colonne: {', '.join(map(str, payments.columns))}"
        )
    if pay_date_col:
        payments["recon_payment_date"] = _series_as_payment_date_text(payments[pay_date_col])
    else:
        payments["recon_payment_date"] = None
    if pay_amt_col:
        payments["recon_payment_amount"] = pd.to_numeric(payments[pay_amt_col], errors="coerce")
    else:
        payments["recon_payment_amount"] = None

    _add_recon_order_date_column(orders)

    pay_date_src = pay_date_col
    pay_amt_src = pay_amt_col
    if payments_date_column:
        pay_date_src = f"{pay_date_col} (--payments-date-column)"
    if payments_amount_column:
        pay_amt_src = f"{pay_amt_col} (--payments-amount-column)"

    return (
        orders,
        payments,
        orders_name,
        payments_name,
        oid_orders,
        oid_payments,
        pay_date_src,
        pay_amt_src,
    )
