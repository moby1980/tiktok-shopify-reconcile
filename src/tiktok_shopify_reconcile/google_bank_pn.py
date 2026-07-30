"""Note PN per accrediti banca da Google Ireland (pubblicità YouTube).

Non c'è un estratto Google separato: per ogni bonifico
``BONIFICO DALL'ESTERO GOOGLE IRELAND …`` senza Reg PN crea una nota PN
(data + importo) e scrive il progressivo nel campo Reg PN della riga banca.

Il progressivo Reg PN è annuale (riparte da 1 ogni anno) e può essere lo stesso
su più estratti quando ha senso condividerlo; qui tipicamente è 1:1 banca↔nota.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from tiktok_shopify_reconcile.bank_bonifico_suggest import is_google_bank_transfer
from tiktok_shopify_reconcile.pn_notes import (
    STATEMENT_BANK,
    create_pn_note,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


@dataclass
class GoogleBankPnSummary:
    google_credits_total: int
    pn_notes_created: int
    already_had_reg_pn: int
    skipped: int = 0


def _iso_date(val: object) -> str | None:
    s = str(val).strip() if val is not None else ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _float_or_none(val: object) -> float | None:
    if val is None:
        return None
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return None


def google_bank_pn_progressive_from_note(
    conn: sqlite3.Connection, note_id: int
) -> str:
    """Progressivo Reg PN della nota (assegnato annualmente in ``create_pn_note``)."""
    row = conn.execute(
        "SELECT TRIM(COALESCE(reg_pn, '')) FROM pn_notes WHERE id = ?",
        (int(note_id),),
    ).fetchone()
    reg = str(row[0] if row else "").strip()
    if reg:
        return reg
    return str(int(note_id))


def run_google_bank_pn_notes(
    db_path: Path | sqlite3.Connection,
) -> GoogleBankPnSummary:
    """
    Per ogni accredito banca Google Ireland senza ``reg_iva``:
    crea nota PN e imposta Reg PN = progressivo (id nota).
    """
    own_conn = not isinstance(db_path, sqlite3.Connection)
    conn: sqlite3.Connection = (
        db_path if isinstance(db_path, sqlite3.Connection) else sqlite3.connect(db_path)
    )
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        rows = conn.execute(
            """
            SELECT id, booking_date, credit, description,
                   TRIM(COALESCE(reg_iva, '')) AS reg_iva,
                   TRIM(COALESCE(reconcile_ref, '')) AS reconcile_ref,
                   TRIM(COALESCE(report_note, '')) AS report_note
            FROM bank_transactions
            WHERE credit IS NOT NULL AND credit > 0
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()

        google_rows = [
            r for r in rows if is_google_bank_transfer(r["description"])
        ]
        created = 0
        already = 0
        skipped = 0

        for row in google_rows:
            bank_id = int(row["id"])
            reg = str(row["reg_iva"] or "").strip()
            if reg:
                already += 1
                continue
            amount = _float_or_none(row["credit"])
            bdate = _iso_date(row["booking_date"])
            if amount is None or not bdate:
                skipped += 1
                continue

            notes = (
                f"Incasso pubblicità YouTube · Google Ireland "
                f"· data {bdate} · €{amount:.2f} · bank#{bank_id}"
            )
            note_id = create_pn_note(
                conn,
                note_date=bdate,
                amount=amount,
                statement_source=STATEMENT_BANK,
                notes=notes,
            )
            progressive = google_bank_pn_progressive_from_note(conn, note_id)

            conn.execute(
                """
                UPDATE bank_transactions
                SET reg_iva = ?,
                    reconcile_ref = COALESCE(NULLIF(TRIM(reconcile_ref), ''), ?),
                    report_note = COALESCE(NULLIF(TRIM(report_note), ''), ?)
                WHERE id = ?
                """,
                (
                    progressive,
                    f"YT:{note_id}",
                    f"Nota PN {progressive}",
                    bank_id,
                ),
            )
            created += 1

        if own_conn:
            conn.commit()

        return GoogleBankPnSummary(
            google_credits_total=len(google_rows),
            pn_notes_created=created,
            already_had_reg_pn=already,
            skipped=skipped,
        )
    finally:
        if own_conn:
            conn.close()
