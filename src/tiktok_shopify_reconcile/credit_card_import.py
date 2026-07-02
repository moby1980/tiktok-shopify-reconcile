"""Import movimenti carta di credito da export Excel o CSV (ListaMovimentiCarta)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "operation_date": ("data operazione",),
    "booking_date": ("data contabile",),
    "card_reference": ("riferimento",),
    "amount_eur": ("importo in euro",),
    "description": ("descrizione",),
    "currency_original": ("divisa originale",),
    "amount_original": ("importo originale",),
    "commission": ("commissione",),
    "exchange_rate_eur": ("cambio eur",),
    "exchange_rate_usd": ("cambio usd",),
    "exchange_markup": ("maggiorazione cambio",),
}


@dataclass
class CreditCardMovement:
    operation_date: str
    booking_date: str | None
    card_reference: str
    amount_eur: float
    description: str | None
    currency_original: str | None
    amount_original: float | None
    commission: float | None
    exchange_rate_eur: float | None
    exchange_rate_usd: float | None
    exchange_markup: float | None
    debit: float | None
    credit: float | None


@dataclass
class CreditCardImportResult:
    inserted: int
    updated: int
    skipped: int
    movements_seen: int


def _norm_header(value: object) -> str:
    s = str(value or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def _find_header_row(raw: pd.DataFrame) -> int:
    for i in range(min(8, len(raw))):
        cells = [_norm_header(raw.iloc[i, j]) for j in range(min(raw.shape[1], 12))]
        if any("data operazione" in c for c in cells):
            return i
    return 0


def _map_columns(columns: list[object]) -> dict[str, str]:
    out: dict[str, str] = {}
    for col in columns:
        key = _norm_header(col)
        if not key or key.startswith("unnamed"):
            continue
        for field, aliases in HEADER_ALIASES.items():
            if key in aliases and field not in out:
                out[field] = str(col)
                break
    missing = {"operation_date", "card_reference", "amount_eur", "description"} - set(out)
    if missing:
        raise ValueError(
            "Colonne export carta non riconosciute "
            f"(mancano: {', '.join(sorted(missing))}). "
            "Atteso export «ListaMovimentiCarta» con Data Operazione, Riferimento, Importo in Euro, Descrizione."
        )
    return out


def _iso_date(value: object) -> str | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, (datetime, date, pd.Timestamp)):
        if pd.isna(value):
            return None
        return pd.Timestamp(value).strftime("%Y-%m-%d")
    s = str(value).strip()
    if not s or s.lower() == "nan":
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    try:
        parsed = pd.to_datetime(value, dayfirst=True, errors="coerce")
    except (TypeError, ValueError):
        return None
    if pd.isna(parsed):
        return None
    return parsed.strftime("%Y-%m-%d")


def _float_or_none(value: object) -> float | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    s = str(value).strip().replace(",", ".")
    if not s or s.lower() == "nan":
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _reference_str(value: object) -> str | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        s = str(value).strip()
    else:
        s = str(value).strip()
    if not s or s.lower() == "nan":
        return None
    if re.fullmatch(r"\d+\.0+", s):
        return s.split(".", 1)[0]
    return s


def _str_or_none(value: object) -> str | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    s = str(value).strip()
    return s if s and s.lower() != "nan" else None


def _debit_credit(amount_eur: float) -> tuple[float | None, float | None]:
    if amount_eur < 0:
        return abs(amount_eur), None
    if amount_eur > 0:
        return None, amount_eur
    return None, None


def _row_hash(m: CreditCardMovement) -> str:
    payload = {
        "operation_date": m.operation_date,
        "booking_date": m.booking_date,
        "card_reference": m.card_reference,
        "amount_eur": round(m.amount_eur, 2),
        "description": m.description,
        "currency_original": m.currency_original,
        "amount_original": round(m.amount_original, 2) if m.amount_original is not None else None,
        "commission": round(m.commission, 2) if m.commission is not None else None,
        "exchange_rate_eur": m.exchange_rate_eur,
        "exchange_rate_usd": m.exchange_rate_usd,
        "exchange_markup": m.exchange_markup,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _movements_from_dataframe(df: pd.DataFrame) -> list[CreditCardMovement]:
    first = df.columns[0]
    if _norm_header(first).startswith("unnamed") or str(first).strip() == "":
        df = df.iloc[:, 1:]
    colmap = _map_columns(list(df.columns))
    movements: list[CreditCardMovement] = []
    for _, row in df.iterrows():
        ref = _reference_str(row.get(colmap["card_reference"]))
        if not ref or not re.fullmatch(r"\d+", ref):
            continue
        op_date = _iso_date(row.get(colmap["operation_date"]))
        amount = _float_or_none(row.get(colmap["amount_eur"]))
        if not op_date or amount is None:
            continue
        book_date = _iso_date(row.get(colmap.get("booking_date", ""))) if "booking_date" in colmap else None
        desc = _str_or_none(row.get(colmap["description"]))
        debit, credit = _debit_credit(amount)
        movements.append(
            CreditCardMovement(
                operation_date=op_date,
                booking_date=book_date,
                card_reference=ref,
                amount_eur=amount,
                description=desc,
                currency_original=_str_or_none(row.get(colmap.get("currency_original", "")))
                if "currency_original" in colmap
                else None,
                amount_original=_float_or_none(row.get(colmap.get("amount_original", "")))
                if "amount_original" in colmap
                else None,
                commission=_float_or_none(row.get(colmap.get("commission", "")))
                if "commission" in colmap
                else None,
                exchange_rate_eur=_float_or_none(row.get(colmap.get("exchange_rate_eur", "")))
                if "exchange_rate_eur" in colmap
                else None,
                exchange_rate_usd=_float_or_none(row.get(colmap.get("exchange_rate_usd", "")))
                if "exchange_rate_usd" in colmap
                else None,
                exchange_markup=_float_or_none(row.get(colmap.get("exchange_markup", "")))
                if "exchange_markup" in colmap
                else None,
                debit=debit,
                credit=credit,
            )
        )
    return movements


def _load_credit_card_dataframe(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        raw = pd.read_csv(path, header=None, dtype=object)
        header_row = _find_header_row(raw)
        return pd.read_csv(path, header=header_row, dtype=object)
    raw = pd.read_excel(path, header=None)
    header_row = _find_header_row(raw)
    return pd.read_excel(path, header=header_row)


def parse_credit_card_file(path: Path) -> list[CreditCardMovement]:
    return _movements_from_dataframe(_load_credit_card_dataframe(path))


def parse_credit_card_xlsx(path: Path) -> list[CreditCardMovement]:
    return parse_credit_card_file(path)


def parse_credit_card_csv(path: Path) -> list[CreditCardMovement]:
    return parse_credit_card_file(path)


def import_credit_card_file(
    db_path: Path,
    path: Path,
) -> CreditCardImportResult:
    movements = parse_credit_card_file(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        imported_at = datetime.now(timezone.utc).isoformat()
        src = str(path.resolve())
        existing_by_ref = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT card_reference, row_hash, id FROM credit_card_transactions"
            ).fetchall()
        }
        existing_hashes = {
            r[0]
            for r in conn.execute("SELECT row_hash FROM credit_card_transactions").fetchall()
        }
        ins, upd, skip = 0, 0, 0
        for m in movements:
            rh = _row_hash(m)
            prev = existing_by_ref.get(m.card_reference)
            if prev is not None:
                old_hash, _row_id = prev
                if old_hash == rh:
                    skip += 1
                    continue
                conn.execute(
                    """
                    UPDATE credit_card_transactions SET
                      row_hash = ?, operation_date = ?, booking_date = ?,
                      amount_eur = ?, description = ?, currency_original = ?,
                      amount_original = ?, commission = ?, exchange_rate_eur = ?,
                      exchange_rate_usd = ?, exchange_markup = ?,
                      debit = ?, credit = ?, source_file = ?, imported_at = ?
                    WHERE card_reference = ?
                    """,
                    (
                        rh,
                        m.operation_date,
                        m.booking_date,
                        m.amount_eur,
                        m.description,
                        m.currency_original,
                        m.amount_original,
                        m.commission,
                        m.exchange_rate_eur,
                        m.exchange_rate_usd,
                        m.exchange_markup,
                        m.debit,
                        m.credit,
                        src,
                        imported_at,
                        m.card_reference,
                    ),
                )
                existing_hashes.discard(old_hash)
                existing_hashes.add(rh)
                existing_by_ref[m.card_reference] = (rh, _row_id)
                upd += 1
                continue
            if rh in existing_hashes:
                skip += 1
                continue
            conn.execute(
                """
                INSERT INTO credit_card_transactions (
                  row_hash, card_reference, operation_date, booking_date,
                  amount_eur, description, currency_original, amount_original,
                  commission, exchange_rate_eur, exchange_rate_usd, exchange_markup,
                  debit, credit, source_file, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rh,
                    m.card_reference,
                    m.operation_date,
                    m.booking_date,
                    m.amount_eur,
                    m.description,
                    m.currency_original,
                    m.amount_original,
                    m.commission,
                    m.exchange_rate_eur,
                    m.exchange_rate_usd,
                    m.exchange_markup,
                    m.debit,
                    m.credit,
                    src,
                    imported_at,
                ),
            )
            existing_by_ref[m.card_reference] = (rh, conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            existing_hashes.add(rh)
            ins += 1
        conn.commit()
    finally:
        conn.close()
    return CreditCardImportResult(
        inserted=ins,
        updated=upd,
        skipped=skip,
        movements_seen=len(movements),
    )


def import_credit_card_xlsx(
    db_path: Path,
    xlsx_path: Path,
) -> CreditCardImportResult:
    return import_credit_card_file(db_path, xlsx_path)
