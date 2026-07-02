from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from tiktok_shopify_reconcile.paypal_api import PayPalCredentials, paypal_datetime_iso, paypal_get
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


PAGE_SIZE = 500
MAX_WINDOW_DAYS = 31
# Transaction Search API: storico disponibile circa 3 anni (finestre da 31 giorni).
MAX_HISTORY_YEARS = 3


def since_date_years_ago(years: int = MAX_HISTORY_YEARS) -> str:
    """Prima data scaricabile (circa N anni fa, limite PayPal)."""
    n = min(max(1, years), MAX_HISTORY_YEARS)
    d = datetime.now(timezone.utc).date() - timedelta(days=365 * n)
    return d.isoformat()


def resolve_since_date(
    *,
    since: str | None = None,
    years: int | None = None,
    work_year: int | None = None,
) -> str:
    """Data inizio sync: --years, --since, anno di lavoro, o default anno corrente."""
    if years is not None:
        return since_date_years_ago(years)
    if since and since.strip():
        s = since.strip()[:10]
        earliest = since_date_years_ago(MAX_HISTORY_YEARS)
        return earliest if s < earliest else s
    if work_year is not None:
        return f"{work_year:04d}-01-01"
    y = datetime.now(timezone.utc).year
    return f"{y:04d}-01-01"


@dataclass
class PayPalImportSummary:
    windows: int
    fetched: int
    inserted: int
    skipped: int
    updated: int
    dry_run: bool


def _iso_date_from_paypal_datetime(val: object) -> str | None:
    s = str(val).strip() if val is not None else ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _float_or_none(val: object) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _str_or_none(val: object) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _row_hash(payload: dict[str, object]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _is_payout_transfer_event(code: str) -> bool:
    """Trasferimento verso banca / prelievo (non pagamento ordine)."""
    c = code.strip().upper()
    return c.startswith("T03") or c.startswith("T04")


def _cart_item_labels(detail: dict[str, Any]) -> list[str]:
    cart = detail.get("cart_info") or {}
    items = cart.get("item_details") or []
    labels: list[str] = []
    seen: set[str] = set()
    if not isinstance(items, list):
        return labels
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("item_name", "item_description"):
            val = _str_or_none(item.get(key))
            if val and val not in seen:
                seen.add(val)
                labels.append(val)
    return labels


def _build_paypal_description(
    *,
    subject: str | None,
    note: str | None,
    cart_labels: list[str],
) -> str:
    """Colonna Descrizione/Oggetto dell'estratto PayPal (Subject, Note, articoli)."""
    parts: list[str] = []
    seen: set[str] = set()

    def add(val: str | None) -> None:
        s = (val or "").strip()
        if not s or s in seen:
            return
        seen.add(s)
        parts.append(s)

    add(subject)
    add(note)
    for label in cart_labels:
        add(label)
    return " · ".join(parts)


def _description_from_stored_legacy(
    description: object,
    transaction_event_code: object,
    payer_name: object,
) -> str:
    """Ripulisce descrizioni con codice evento o nome cliente (non sono Subject)."""
    desc = str(description or "").strip()
    code = str(transaction_event_code or "").strip()
    payer = str(payer_name or "").strip()
    if not desc:
        return ""
    if code:
        prefix = f"{code} · "
        if desc.startswith(prefix):
            desc = desc[len(prefix) :].strip()
        elif desc == code:
            return ""
    if payer and desc == payer:
        return ""
    return desc


def repair_paypal_descriptions(conn: sqlite3.Connection) -> int:
    """Allinea description al campo Subject PayPal (senza codice né nome cliente)."""
    rows = conn.execute(
        """
        SELECT id, description, transaction_event_code, payer_name
        FROM paypal_transactions
        """
    ).fetchall()
    updated = 0
    for pid, desc, code, payer in rows:
        new_desc = _description_from_stored_legacy(desc, code, payer)
        if new_desc != str(desc or "").strip():
            conn.execute(
                "UPDATE paypal_transactions SET description = ? WHERE id = ?",
                (new_desc, int(pid)),
            )
            updated += 1
    return updated


def map_transaction_detail(detail: dict[str, Any]) -> dict[str, object] | None:
    ti = detail.get("transaction_info") or {}
    tx_id = _str_or_none(ti.get("transaction_id"))
    if not tx_id:
        return None

    code = _str_or_none(ti.get("transaction_event_code")) or ""
    amount = _float_or_none((ti.get("transaction_amount") or {}).get("value"))
    currency = _str_or_none((ti.get("transaction_amount") or {}).get("currency_code")) or "EUR"
    fee = _float_or_none((ti.get("fee_amount") or {}).get("value"))

    credit: float | None = None
    debit: float | None = None
    if amount is not None:
        if amount > 0:
            credit = round(amount, 2)
        elif amount < 0:
            debit = round(abs(amount), 2)

    init_dt = ti.get("transaction_initiation_date") or ti.get("transaction_updated_date")
    booking = _iso_date_from_paypal_datetime(init_dt)
    if not booking:
        return None

    subject = _str_or_none(ti.get("transaction_subject"))
    note = _str_or_none(ti.get("transaction_note"))
    cart_labels = _cart_item_labels(detail)

    invoice_id = _str_or_none(ti.get("invoice_id"))
    custom = _str_or_none(ti.get("custom_field"))
    payer = detail.get("payer_info") or {}
    payer_name_obj = payer.get("payer_name") if isinstance(payer, dict) else None
    payer_name = None
    if isinstance(payer_name_obj, dict):
        payer_name = _str_or_none(payer_name_obj.get("alternate_full_name"))

    description = _build_paypal_description(
        subject=subject,
        note=note,
        cart_labels=cart_labels,
    )

    payload = {
        "paypal_transaction_id": tx_id,
        "booking_date": booking,
        "transaction_event_code": code,
        "amount_signed": amount,
        "credit": credit,
        "debit": debit,
        "currency": currency,
        "fee_amount": fee,
        "description": description,
        "invoice_id": invoice_id,
        "custom_field": custom,
        "payer_name": payer_name,
        "transaction_status": _str_or_none(ti.get("transaction_status")),
    }
    return {
        "paypal_transaction_id": tx_id,
        "row_hash": _row_hash(payload),
        "booking_date": booking,
        "value_date": booking,
        "description": description,
        "debit": debit,
        "credit": credit,
        "currency": currency,
        "transaction_event_code": code,
        "transaction_status": _str_or_none(ti.get("transaction_status")),
        "fee_amount": fee,
        "invoice_id": invoice_id,
        "custom_field": custom,
        "payer_name": payer_name,
        "is_payout_transfer": 1 if _is_payout_transfer_event(code) else 0,
    }


def iter_date_windows(since_date: str, *, until: date | None = None) -> Iterator[tuple[datetime, datetime]]:
    start = datetime.strptime(since_date.strip()[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_day = until or datetime.now(timezone.utc).date()
    end = datetime.combine(end_day, datetime.max.time()).replace(tzinfo=timezone.utc)
    cur = start
    while cur <= end:
        win_end = min(cur + timedelta(days=MAX_WINDOW_DAYS - 1), end)
        win_end = win_end.replace(hour=23, minute=59, second=59)
        yield cur, win_end
        cur = win_end + timedelta(seconds=1)


def iter_transactions_for_window(
    creds: PayPalCredentials,
    *,
    start: datetime,
    end: datetime,
) -> Iterator[dict[str, object]]:
    page = 1
    while True:
        data = paypal_get(
            creds,
            "/v1/reporting/transactions",
            params={
                "start_date": paypal_datetime_iso(start),
                "end_date": paypal_datetime_iso(end),
                "fields": "all",
                "page_size": str(PAGE_SIZE),
                "page": str(page),
                "balance_affecting_records_only": "Y",
            },
        )
        details = data.get("transaction_details") or []
        if not isinstance(details, list):
            break
        for raw in details:
            if not isinstance(raw, dict):
                continue
            row = map_transaction_detail(raw)
            if row:
                yield row
        total_pages = int(data.get("total_pages") or 1)
        if page >= total_pages:
            break
        page += 1


def upsert_paypal_transaction(conn: sqlite3.Connection, row: dict[str, object], *, imported_at: str, source: str) -> str:
    """Restituisce inserted | updated | skipped."""
    tx_id = str(row["paypal_transaction_id"])
    existing = conn.execute(
        "SELECT row_hash FROM paypal_transactions WHERE paypal_transaction_id = ?",
        (tx_id,),
    ).fetchone()
    if existing and existing[0] == row["row_hash"]:
        return "skipped"
    if existing:
        conn.execute(
            """
            UPDATE paypal_transactions SET
              row_hash = ?, booking_date = ?, value_date = ?, description = ?,
              debit = ?, credit = ?, currency = ?, transaction_event_code = ?,
              transaction_status = ?, fee_amount = ?, invoice_id = ?, custom_field = ?,
              payer_name = ?, is_payout_transfer = ?, source_sync = ?, imported_at = ?
            WHERE paypal_transaction_id = ?
            """,
            (
                row["row_hash"],
                row["booking_date"],
                row["value_date"],
                row["description"],
                row["debit"],
                row["credit"],
                row["currency"],
                row["transaction_event_code"],
                row["transaction_status"],
                row["fee_amount"],
                row["invoice_id"],
                row["custom_field"],
                row["payer_name"],
                row["is_payout_transfer"],
                source,
                imported_at,
                tx_id,
            ),
        )
        return "updated"
    conn.execute(
        """
        INSERT INTO paypal_transactions (
          paypal_transaction_id, row_hash, booking_date, value_date, description,
          debit, credit, currency, transaction_event_code, transaction_status,
          fee_amount, invoice_id, custom_field, payer_name, is_payout_transfer,
          source_sync, imported_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tx_id,
            row["row_hash"],
            row["booking_date"],
            row["value_date"],
            row["description"],
            row["debit"],
            row["credit"],
            row["currency"],
            row["transaction_event_code"],
            row["transaction_status"],
            row["fee_amount"],
            row["invoice_id"],
            row["custom_field"],
            row["payer_name"],
            row["is_payout_transfer"],
            source,
            imported_at,
        ),
    )
    return "inserted"


def run_paypal_statement_sync(
    db_path: Path,
    creds: PayPalCredentials,
    *,
    since_date: str = "2026-01-01",
    dry_run: bool = False,
) -> PayPalImportSummary:
    """Scarica movimenti PayPal (estratto conto) via Transaction Search API."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    source = f"api:{creds.mode}:reporting/transactions"
    imported_at = datetime.now(timezone.utc).isoformat()
    windows = 0
    fetched = inserted = skipped = updated = 0

    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        for start, end in iter_date_windows(since_date):
            windows += 1
            for row in iter_transactions_for_window(creds, start=start, end=end):
                fetched += 1
                if dry_run:
                    continue
                action = upsert_paypal_transaction(
                    conn, row, imported_at=imported_at, source=source
                )
                if action == "inserted":
                    inserted += 1
                elif action == "updated":
                    updated += 1
                else:
                    skipped += 1
        if not dry_run:
            curv = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
            )
            if curv.fetchone():
                rebuild_reconciliation_detail_view(conn)
            repair_paypal_descriptions(conn)
            conn.commit()
    finally:
        conn.close()

    return PayPalImportSummary(
        windows=windows,
        fetched=fetched,
        inserted=inserted,
        skipped=skipped,
        updated=updated,
        dry_run=dry_run,
    )
