from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.columns import dedupe_columns, snake_case

_log = logging.getLogger(__name__)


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
    if df.empty or not len(df.columns):
        return None

    def cl_of(c: object) -> str:
        return str(c).lower().replace(" ", "_")

    preferred_exact = (
        "tiktok_order_id",
        "order_id",
        "orderid",
        "main_order_id",
        "primary_order_id",
        "related_order_id",
        "commerce_order_id",
        "order_number",
        "order_no",
        "order_num",
        "id_ordine",
        "numero_ordine",
    )
    for name in preferred_exact:
        for col in df.columns:
            if cl_of(col) == name:
                return col

    for col in df.columns:
        cl = cl_of(col)
        if "payment" in cl and "id" in cl and "order" not in cl:
            continue
        if "tiktok" in cl and "order" in cl:
            return col
        if "order" in cl and "id" in cl:
            if "product" in cl or "line" in cl:
                continue
            if "seller" in cl or "merchant" in cl:
                continue
            return col

    best_col = None
    best_score = 0.0
    for col in df.columns:
        cl = cl_of(col)
        if str(col).startswith("recon_"):
            continue
        if "payment" in cl and "id" in cl and "order" not in cl:
            continue
        if cl in (
            "payment_id",
            "settlement_id",
            "transaction_id",
            "payout_id",
            "transaction_number",
        ):
            continue
        if "seller" in cl and "order" in cl:
            continue
        if "merchant" in cl and "order" in cl:
            continue
        s = df[col].dropna().astype(str).str.replace(r"\.0$", "", regex=True)
        if s.empty:
            continue
        col_best = 0.0
        for min_digits, thresh in ((12, 0.28), (10, 0.25), (9, 0.23), (8, 0.21)):
            score = s.str.fullmatch(rf"\d{{{min_digits},}}").mean()
            if score >= thresh:
                col_best = max(col_best, score)
        if col_best > best_score:
            best_score = col_best
            best_col = col
    if best_score > 0:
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
        if col in (
            "tiktok_order_id",
            "row_hash",
            "recon_payment_date",
            "recon_payment_amount",
            "tiktok_payment_id",
            "recon_payment_initiation_date",
        ):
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
        parsed = pd.to_datetime(
            head, errors="coerce", utc=False, dayfirst=False, format="mixed"
        )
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
        if col in (
            "tiktok_order_id",
            "row_hash",
            "recon_payment_date",
            "recon_payment_amount",
            "tiktok_payment_id",
            "recon_payment_initiation_date",
        ):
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
    payments_order_id_column: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, str, str, str | None, str | None, str | None, str | None]:
    """Workbook reddito TikTok (.xlsx) oppure CSV «Tutti ordini» Seller Center (.csv)."""
    path = Path(path)
    if path.suffix.lower() == ".csv":
        if payments_date_column or payments_amount_column or payments_order_id_column:
            raise ValueError(
                "Con export CSV ordini TikTok non c'è foglio Payments: non usare "
                "--payments-date-column / --payments-amount-column / --payments-order-id-column "
                "(recon_payment_date è sintetica da Paid time / Created time; Order ID viene dal CSV)."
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
        payments_order_id_column=payments_order_id_column,
    )


_RE_TT_PAYMENT_DATE = re.compile(
    r"^(?P<y>\d{4})[/.-](?P<m>\d{1,2})[/.-](?P<d>\d{1,2})"
    r"(?:\D|$)"
    r"|^(?P<d2>\d{1,2})[/.-](?P<m2>\d{1,2})[/.-](?P<y2>\d{4})(?:\D|$)"
)


def parse_tiktok_payment_date(val: object) -> str | None:
    """Normalizza una data pagamento TikTok → ``YYYY-MM-DD`` (export tipico ``YYYY/MM/DD``)."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    if isinstance(val, pd.Timestamp):
        if pd.isna(val):
            return None
        return val.strftime("%Y-%m-%d")
    if hasattr(val, "strftime") and not isinstance(val, str):
        try:
            return pd.Timestamp(val).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError):
            pass
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "<nat>"):
        return None
    head = s[:19]
    m = _RE_TT_PAYMENT_DATE.match(head)
    if m:
        if m.group("y"):
            y, mo, d = int(m.group("y")), int(m.group("m")), int(m.group("d"))
        else:
            d, mo, y = int(m.group("d2")), int(m.group("m2")), int(m.group("y2"))
        try:
            return pd.Timestamp(year=y, month=mo, day=d).strftime("%Y-%m-%d")
        except (ValueError, OverflowError):
            return None
    dt = pd.to_datetime(s, errors="coerce", utc=False, dayfirst=True, format="mixed")
    if pd.notna(dt):
        return dt.strftime("%Y-%m-%d")
    return None


def _series_as_payment_date_text(series: pd.Series) -> pd.Series:
    out: list[str | None] = []
    for i in range(len(series)):
        out.append(parse_tiktok_payment_date(series.iloc[i]))
    return pd.Series(out, index=series.index, dtype=object)


def _compact_header_label(label: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(label).lower())


def _raw_header_is_payment_initiation_date(raw: object) -> bool:
    s = str(raw).strip().lower()
    c = _compact_header_label(raw)
    if "completion" in s or "completamento" in s:
        return False
    if "paymentinitiation" in c or "initiationdate" in c or "datainiziopagamento" in c:
        return True
    if "initiation" in s and "date" in s:
        return True
    if "avvio" in s and "pag" in s and ("data" in s or "date" in s):
        return True
    return False


def _raw_header_is_payment_platform_id(raw: object) -> bool:
    s = str(raw).strip().lower()
    c = _compact_header_label(raw)
    if "tiktok" in s and "order" in s:
        return False
    if "order" in s and "id" in s and "payment" not in s:
        return False
    if c == "paymentid" or c.endswith("paymentid"):
        return True
    if "payment" in s and " id" in s:
        return True
    return False


def _attach_tiktok_payments_sheet_columns(
    payments: pd.DataFrame,
    sheet_raw_headers: Sequence[object],
    sheet_norm_columns: Sequence[str],
) -> None:
    """
    Copia in colonne stabili: ID pagamento piattaforma (``tiktok_payment_id``),
    data avvio (``recon_payment_initiation_date``).

    ``sheet_raw_headers`` / ``sheet_norm_columns`` devono essere le intestazioni Excel
    e i nomi colonna **subito dopo** ``normalize_dataframe_columns`` (stesso ordine e
    stessa lunghezza), *prima* di aggiungere ``tiktok_order_id`` / ``recon_*``.
    """
    if payments.empty:
        return
    skip = frozenset(
        {
            "row_hash",
            "imported_at",
            "recon_payment_date",
            "recon_payment_amount",
            "tiktok_order_id",
        }
    )

    src_init: str | None = None
    src_pid: str | None = None
    raw_list = [str(x) for x in sheet_raw_headers]
    norm_list = [str(x) for x in sheet_norm_columns]
    if len(raw_list) == len(norm_list) and raw_list:
        for raw_e, norm_c in zip(raw_list, norm_list, strict=True):
            if src_init is None and _raw_header_is_payment_initiation_date(raw_e):
                src_init = norm_c
            if src_pid is None and _raw_header_is_payment_platform_id(raw_e):
                src_pid = norm_c
    elif raw_list or norm_list:
        _log.warning(
            "TikTok Payments: allineamento foglio — raw %d colonne vs normalizzate %d "
            "(attesi uguali subito dopo normalize). Match intestazioni Excel disattivato.",
            len(raw_list),
            len(norm_list),
        )

    if src_init is None:
        for c in payments.columns:
            if c in skip or str(c).startswith("recon_"):
                continue
            cl = str(c).lower()
            if "completion" in cl:
                continue
            if ("initiation" in cl and "date" in cl) or (
                "avvio" in cl and ("pag" in cl or "payment" in cl) and "date" in cl
            ):
                src_init = c
                break

    if src_pid is None and "payment_id" in payments.columns:
        src_pid = "payment_id"
    if src_pid is None:
        for c in payments.columns:
            if c in skip or str(c).startswith("recon_"):
                continue
            cl = str(c).lower().replace(" ", "_")
            if cl == "payment_id":
                src_pid = c
                break
            if "payment" in cl and "id" in cl and "order" not in cl:
                src_pid = c
                break

    if src_init:
        payments["recon_payment_initiation_date"] = _series_as_payment_date_text(payments[src_init])
    else:
        payments["recon_payment_initiation_date"] = pd.Series(
            pd.NA, index=payments.index, dtype=object
        )
        _log.warning(
            "TikTok Payments: colonna «Payment initiation date» non trovata. "
            "Intestazioni raw (prime 30): %s | Colonne normalizzate: %s",
            raw_list[:30],
            list(payments.columns),
        )

    if src_pid:
        raw = payments[src_pid].map(_tiktok_scalar_id_to_str)
        payments["tiktok_payment_id"] = raw.where(raw != "", None)
    else:
        payments["tiktok_payment_id"] = pd.Series(pd.NA, index=payments.index, dtype=object)
        _log.warning(
            "TikTok Payments: colonna «Payment ID» non trovata. "
            "Intestazioni raw (prime 30): %s | Colonne normalizzate: %s",
            raw_list[:30],
            list(payments.columns),
        )


def load_tiktok_workbook(
    path: str | Path,
    *,
    order_details_sheet: str | None = None,
    payments_sheet: str | None = None,
    payments_date_column: str | None = None,
    payments_amount_column: str | None = None,
    payments_order_id_column: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, str, str, str | None, str | None, str | None, str | None]:
    with pd.ExcelFile(path) as xls:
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
    payments_sheet_raw_headers = list(payments_raw.columns)
    payments_sheet_norm_columns = list(payments.columns)

    oid_orders = guess_tiktok_order_id_column(orders)
    if payments_order_id_column:
        try:
            oid_payments = resolve_payments_sheet_column(
                payments,
                payments_order_id_column,
                what="Order ID TikTok nel foglio Payments (→ tiktok_order_id)",
            )
        except ValueError:
            _log.warning(
                "TikTok Payments: Order ID richiesto (%r) ma non trovato nel foglio Payments. "
                "Procedo senza tiktok_order_id diretto da tiktok_payments.",
                payments_order_id_column,
            )
            oid_payments = guess_tiktok_order_id_column(payments)
    else:
        oid_payments = guess_tiktok_order_id_column(payments)

    if oid_orders:
        orders["tiktok_order_id"] = orders[oid_orders].map(_tiktok_scalar_id_to_str)
    else:
        orders["tiktok_order_id"] = None

    if oid_payments:
        payments["tiktok_order_id"] = payments[oid_payments].map(_tiktok_scalar_id_to_str)
    else:
        payments["tiktok_order_id"] = None
    if len(payments.index) > 0 and oid_payments is None:
        _log.warning(
            "TikTok Payments: colonna Order ID non rilevata; tiktok_order_id resterà vuoto "
            "(match-banca e join Shopify non funzionano). Colonne: %s",
            ", ".join(map(str, payments.columns)),
        )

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

    _attach_tiktok_payments_sheet_columns(
        payments,
        payments_sheet_raw_headers,
        payments_sheet_norm_columns,
    )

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


def repair_tiktok_payment_dates(conn: sqlite3.Connection) -> int:
    """
    Normalizza ``recon_payment_date`` / ``recon_payment_initiation_date`` da colonne raw
    (utile dopo import legacy o formati ``YYYY/MM/DD`` non ISO).
    """
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_payments'",
    )
    if cur.fetchone() is None:
        return 0
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tiktok_payments)").fetchall()}
    updated = 0
    sel = ["row_hash"]
    if "recon_payment_date" in cols:
        sel.append("recon_payment_date")
    if "recon_payment_initiation_date" in cols:
        sel.append("recon_payment_initiation_date")
    if "payment_completion_date" in cols:
        sel.append("payment_completion_date")
    if "payment_initiation_date" in cols:
        sel.append("payment_initiation_date")
    if len(sel) < 2:
        return 0
    for row in conn.execute(f"SELECT {', '.join(sel)} FROM tiktok_payments"):
        data = dict(zip(sel, row, strict=True))
        rh = data["row_hash"]
        sets: list[str] = []
        params: list[object] = []
        if "recon_payment_date" in cols:
            raw = data.get("recon_payment_date") or data.get("payment_completion_date")
            norm = parse_tiktok_payment_date(raw)
            if norm and norm != (data.get("recon_payment_date") or "").strip()[:10]:
                sets.append("recon_payment_date = ?")
                params.append(norm)
        if "recon_payment_initiation_date" in cols:
            raw = data.get("recon_payment_initiation_date") or data.get("payment_initiation_date")
            norm = parse_tiktok_payment_date(raw)
            if norm and norm != (data.get("recon_payment_initiation_date") or "").strip()[:10]:
                sets.append("recon_payment_initiation_date = ?")
                params.append(norm)
        if sets:
            params.append(rh)
            conn.execute(
                f"UPDATE tiktok_payments SET {', '.join(sets)} WHERE row_hash = ?",
                params,
            )
            updated += 1
    return updated
