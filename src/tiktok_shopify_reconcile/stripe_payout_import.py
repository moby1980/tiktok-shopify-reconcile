"""Import export Stripe Dashboard (payout verso banca) e abbinamento estratto conto."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

from tiktok_shopify_reconcile.goodbarber_stripe_match import rematch_goodbarber_payment_chain

_AMOUNT_TOL = 0.02
_BANK_DAY_SLACK = 7


@dataclass
class StripePayoutRow:
    payout_id: str
    amount_eur: float
    currency: str
    created_date: str | None
    arrival_date: str
    status: str | None
    source_type: str | None
    payout_type: str | None
    method: str | None
    balance_transaction: str | None
    destination_name: str | None
    row_hash: str = ""


@dataclass
class StripePayoutImportSummary:
    rows_seen: int = 0
    inserted: int = 0
    updated: int = 0
    bank_matched: int = 0
    bank_unmatched: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class StripeBankMatchSummary:
    matched: int = 0
    unmatched: int = 0
    ambiguous: int = 0


def _parse_amount(value: object) -> float:
    s = str(value or "").strip().strip('"')
    if not s:
        raise ValueError("importo mancante")
    return float(s.replace(",", "."))


def _iso_date(value: object) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _row_hash(payload: dict[str, object]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _is_stripe_bank_description(description: object) -> bool:
    return "STRIPE" in str(description or "").upper()


def _amount_matches(expected: float, actual: float, *, tol: float = _AMOUNT_TOL) -> bool:
    return abs(expected - actual) <= tol


def parse_stripe_payouts_csv(path: Path) -> list[StripePayoutRow]:
    out: list[StripePayoutRow] = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "id" not in reader.fieldnames:
            raise ValueError("CSV Stripe payouts: colonna id mancante")
        for raw in reader:
            payout_id = (raw.get("id") or "").strip()
            if not payout_id.startswith("po_"):
                continue
            arrival = _iso_date(raw.get("Arrival Date (UTC)"))
            if not arrival:
                continue
            row = StripePayoutRow(
                payout_id=payout_id,
                amount_eur=_parse_amount(raw.get("Amount")),
                currency=(raw.get("Currency") or "eur").strip().lower() or "eur",
                created_date=_iso_date(raw.get("Created (UTC)")),
                arrival_date=arrival,
                status=(raw.get("Status") or "").strip() or None,
                source_type=(raw.get("Source Type") or "").strip() or None,
                payout_type=(raw.get("Type") or "").strip() or None,
                method=(raw.get("Method") or "").strip() or None,
                balance_transaction=(raw.get("Balance Transaction") or "").strip() or None,
                destination_name=(raw.get("Destination Name") or "").strip() or None,
            )
            row.row_hash = _row_hash(
                {
                    "payout_id": row.payout_id,
                    "amount_eur": row.amount_eur,
                    "arrival_date": row.arrival_date,
                    "status": row.status,
                }
            )
            out.append(row)
    return out


def match_stripe_payouts_to_bank(
    conn: sqlite3.Connection,
    *,
    amount_tolerance: float = _AMOUNT_TOL,
    bank_day_slack: int = _BANK_DAY_SLACK,
) -> StripeBankMatchSummary:
    """Abbina payout Stripe a movimenti banca (STRIPE, accredito)."""
    ensure_extended_schema(conn)
    summary = StripeBankMatchSummary()
    payouts = conn.execute(
        """
        SELECT id, payout_id, amount_eur, arrival_date, bank_transaction_id
        FROM stripe_payouts
        ORDER BY arrival_date ASC, id ASC
        """
    ).fetchall()
    bank_rows = conn.execute(
        """
        SELECT id, booking_date, credit, description
        FROM bank_transactions
        WHERE credit IS NOT NULL AND credit > 0
        ORDER BY booking_date ASC, id ASC
        """
    ).fetchall()
    used_bank: set[int] = set(
        int(r[0])
        for r in conn.execute(
            """
            SELECT bank_transaction_id FROM stripe_payouts
            WHERE bank_transaction_id IS NOT NULL
            """
        ).fetchall()
        if r[0] is not None
    )

    for pid, payout_id, amount, arrival, existing_bank in payouts:
        amount_f = float(amount)
        arrival_iso = str(arrival)[:10]
        if existing_bank is not None:
            conn.execute(
                "UPDATE stripe_payouts SET bank_matched = 1 WHERE id = ?",
                (int(pid),),
            )
            summary.matched += 1
            continue

        candidates: list[tuple[int, int]] = []
        for brow in bank_rows:
            bid = int(brow[0])
            if bid in used_bank:
                continue
            if not _is_stripe_bank_description(brow[3]):
                continue
            try:
                credit = float(brow[2])
            except (TypeError, ValueError):
                continue
            if not _amount_matches(amount_f, credit, tol=amount_tolerance):
                continue
            biso = _iso_date(brow[1])
            if not biso:
                continue
            delta = (date.fromisoformat(biso) - date.fromisoformat(arrival_iso)).days
            if delta < 0 or delta > bank_day_slack:
                continue
            candidates.append((bid, abs(delta)))

        if not candidates:
            conn.execute(
                """
                UPDATE stripe_payouts
                SET bank_transaction_id = NULL, bank_matched = 0
                WHERE id = ?
                """,
                (int(pid),),
            )
            summary.unmatched += 1
            continue

        candidates.sort(key=lambda x: x[1])
        bid = candidates[0][0]
        if len(candidates) > 1:
            summary.ambiguous += 1
        used_bank.add(bid)
        conn.execute(
            """
            UPDATE stripe_payouts
            SET bank_transaction_id = ?, bank_matched = 1
            WHERE id = ?
            """,
            (bid, int(pid)),
        )
        summary.matched += 1
    return summary


def import_stripe_payouts_csv(
    db_path: Path,
    csv_path: Path,
    *,
    rematch_bank: bool = True,
) -> StripePayoutImportSummary:
    summary = StripePayoutImportSummary()
    try:
        rows = parse_stripe_payouts_csv(csv_path)
    except Exception as exc:
        summary.errors.append(str(exc))
        return summary
    summary.rows_seen = len(rows)
    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        for row in rows:
            existing = conn.execute(
                "SELECT id FROM stripe_payouts WHERE payout_id = ?",
                (row.payout_id,),
            ).fetchone()
            params = (
                row.amount_eur,
                row.currency,
                row.created_date,
                row.arrival_date,
                row.status,
                row.source_type,
                row.payout_type,
                row.method,
                row.balance_transaction,
                row.destination_name,
                csv_path.name,
                row.row_hash,
                imported_at,
            )
            if existing:
                conn.execute(
                    """
                    UPDATE stripe_payouts SET
                      amount_eur = ?, currency = ?, created_date = ?, arrival_date = ?,
                      status = ?, source_type = ?, payout_type = ?, method = ?,
                      balance_transaction = ?, destination_name = ?,
                      source_file = ?, row_hash = ?, imported_at = ?
                    WHERE payout_id = ?
                    """,
                    (*params, row.payout_id),
                )
                summary.updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO stripe_payouts (
                      payout_id, amount_eur, currency, created_date, arrival_date,
                      status, source_type, payout_type, method, balance_transaction,
                      destination_name, source_file, row_hash, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row.payout_id,
                        *params,
                    ),
                )
                summary.inserted += 1
        if rematch_bank:
            bm = match_stripe_payouts_to_bank(conn)
            summary.bank_matched = bm.matched
            summary.bank_unmatched = bm.unmatched
        rematch_goodbarber_payment_chain(conn)
        conn.commit()
    finally:
        conn.close()
    return summary


def fetch_stripe_payouts_page(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None = None,
    to_date: str | None = None,
    query: str = "",
    only_unmatched_bank: bool = False,
) -> tuple[list[dict[str, object]], bool]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where: list[str] = []
        params: list[object] = []
        if from_date:
            where.append("substr(sp.arrival_date, 1, 10) >= ?")
            params.append(from_date[:10])
        if to_date:
            where.append("substr(sp.arrival_date, 1, 10) <= ?")
            params.append(to_date[:10])
        if query:
            q = f"%{query}%"
            where.append(
                """(
                  sp.payout_id LIKE ? OR
                  COALESCE(sp.destination_name, '') LIKE ? OR
                  CAST(sp.amount_eur AS TEXT) LIKE ? OR
                  CAST(g.order_num AS TEXT) LIKE ?
                )"""
            )
            params.extend([q, q, q, q])
        if only_unmatched_bank:
            where.append("COALESCE(sp.bank_matched, 0) = 0")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            f"""
            SELECT
              sp.id, sp.payout_id, sp.amount_eur, sp.created_date, sp.arrival_date,
              sp.status, sp.bank_matched, sp.bank_transaction_id,
              bt.booking_date AS bank_booking_date, bt.credit AS bank_credit,
              sp.goodbarber_order_id, g.order_num AS gb_order_num,
              g.regiva_display AS gb_regiva
            FROM stripe_payouts sp
            LEFT JOIN bank_transactions bt ON bt.id = sp.bank_transaction_id
            LEFT JOIN goodbarber_orders g ON g.id = sp.goodbarber_order_id
            {clause}
            ORDER BY sp.arrival_date DESC, sp.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit + 1, offset],
        ).fetchall()
        has_next = len(rows) > limit
        if has_next:
            rows = rows[:limit]
        out: list[dict[str, object]] = []
        for r in rows:
            out.append(
                {
                    "id": r[0],
                    "payout_id": r[1],
                    "amount_eur": r[2],
                    "created_date": r[3],
                    "arrival_date": r[4],
                    "status": r[5],
                    "bank_matched": bool(r[6]),
                    "bank_transaction_id": r[7],
                    "bank_booking_date": r[8],
                    "bank_credit": r[9],
                    "goodbarber_order_id": r[10],
                    "gb_order_num": r[11],
                    "gb_regiva": r[12] or "",
                }
            )
        return out, has_next
    finally:
        conn.close()
