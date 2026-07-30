from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.bank_sella import (
    BankMovement,
    _classify_debit_credit,
    _desc_key,
    parse_sella_statement_pdf,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


def _row_hash(m: BankMovement, *, seq: int = 1) -> str:
    payload = {
        "booking_date": m.booking_date,
        "value_date": m.value_date,
        "description": m.description,
        "debit": m.debit,
        "credit": m.credit,
        "seq": seq,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _movement_business_key(
    booking_date: str,
    value_date: str | None,
    description: str | None,
    debit: float | None,
    credit: float | None,
) -> tuple[str, str, str, float | None, float | None]:
    deb = round(float(debit), 2) if debit is not None else None
    cred = round(float(credit), 2) if credit is not None else None
    return (
        booking_date,
        (value_date or "").strip(),
        _desc_key(description or ""),
        deb,
        cred,
    )


def _movement_key(m: BankMovement) -> tuple[str, str, str, float | None, float | None]:
    return _movement_business_key(
        m.booking_date, m.value_date, m.description, m.debit, m.credit
    )


def _seq_key(
    bk: tuple[str, str, str, float | None, float | None], seq: int
) -> tuple:
    return (*bk, seq)


def _load_existing_bank_seq_keys(conn: sqlite3.Connection) -> set[tuple]:
    """Chiavi movimento + occorrenza (1°, 2°, …) in ordine di id."""
    keys: set[tuple] = set()
    counts: dict[tuple, int] = {}
    for row in conn.execute(
        "SELECT booking_date, value_date, description, debit, credit "
        "FROM bank_transactions ORDER BY id"
    ):
        bk = _movement_business_key(row[0], row[1], row[2], row[3], row[4])
        counts[bk] = counts.get(bk, 0) + 1
        keys.add(_seq_key(bk, counts[bk]))
    return keys


def _load_pdf_seq_keys(conn: sqlite3.Connection, source_pdf: str) -> set[tuple]:
    """Occorrenze già importate da questo PDF (ordine nel file, non globale)."""
    keys: set[tuple] = set()
    counts: dict[tuple, int] = {}
    for row in conn.execute(
        "SELECT booking_date, value_date, description, debit, credit "
        "FROM bank_transactions WHERE source_pdf = ? ORDER BY id",
        (source_pdf,),
    ):
        bk = _movement_business_key(row[0], row[1], row[2], row[3], row[4])
        counts[bk] = counts.get(bk, 0) + 1
        keys.add(_seq_key(bk, counts[bk]))
    return keys


def _load_existing_bank_hashes(conn: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute("SELECT row_hash FROM bank_transactions").fetchall()
    }


@dataclass
class BankImportResult:
    inserted: int
    skipped: int
    movements_seen: int
    reclassified: int = 0
    deduped: int = 0


def refresh_bank_row_hashes(conn: sqlite3.Connection) -> int:
    """Allinea row_hash al contenuto attuale (dopo riclassificazione o dedup)."""
    ensure_extended_schema(conn)
    updated = 0
    counts: dict[tuple, int] = {}
    for row in conn.execute(
        "SELECT id, booking_date, value_date, description, debit, credit, row_hash "
        "FROM bank_transactions ORDER BY id"
    ):
        rid, bd, vd, desc, deb, cred, old_h = row
        bk = _movement_business_key(bd, vd, desc, deb, cred)
        counts[bk] = counts.get(bk, 0) + 1
        m = BankMovement(
            booking_date=str(bd),
            value_date=str(vd or ""),
            description=str(desc or ""),
            debit=deb,
            credit=cred,
        )
        new_h = _row_hash(m, seq=counts[bk])
        if new_h == old_h:
            continue
        conn.execute(
            "UPDATE bank_transactions SET row_hash = ? WHERE id = ?",
            (new_h, int(rid)),
        )
        updated += 1
    return updated


def dedupe_bank_transactions(conn: sqlite3.Connection) -> int:
    """
    Rimuove movimenti duplicati tra estratti PDF diversi (stesso giorno/importo/descrizione
    riportato nel mese successivo). Non unisce righe legittime nello stesso PDF (es. due commissioni).
    """
    ensure_extended_schema(conn)
    groups = conn.execute(
        """
        SELECT
          GROUP_CONCAT(id) AS ids,
          COUNT(*) AS n,
          COUNT(DISTINCT IFNULL(statement_period, '')) AS periods,
          COUNT(DISTINCT IFNULL(source_pdf, '')) AS pdfs
        FROM bank_transactions
        GROUP BY booking_date, value_date, description,
                 IFNULL(debit, -999999.99), IFNULL(credit, -999999.99)
        HAVING COUNT(*) > 1
        """
    ).fetchall()
    removed = 0
    for ids_str, n, periods, pdfs in groups:
        if int(periods) <= 1 and int(pdfs) <= 1:
            continue
        ids = sorted(int(x) for x in str(ids_str).split(","))
        keep = ids[0]
        for i in ids:
            rv = conn.execute(
                "SELECT reg_iva FROM bank_transactions WHERE id = ?", (i,)
            ).fetchone()
            if rv and rv[0] and str(rv[0]).strip():
                keep = i
                break
        keep_reg = conn.execute(
            "SELECT reg_iva FROM bank_transactions WHERE id = ?", (keep,)
        ).fetchone()
        for i in ids:
            if i == keep:
                continue
            rv = conn.execute(
                "SELECT reg_iva FROM bank_transactions WHERE id = ?", (i,)
            ).fetchone()
            dup_reg = str(rv[0] or "").strip() if rv else ""
            keep_has = keep_reg and keep_reg[0] and str(keep_reg[0]).strip()
            if dup_reg and not keep_has:
                conn.execute(
                    "UPDATE bank_transactions SET reg_iva = ? WHERE id = ?",
                    (dup_reg, keep),
                )
                keep_reg = (dup_reg,)
            conn.execute(
                "UPDATE reconciliation_matches SET bank_transaction_id = ? "
                "WHERE bank_transaction_id = ?",
                (keep, i),
            )
            conn.execute("DELETE FROM bank_transactions WHERE id = ?", (i,))
            removed += 1
    return removed


def import_bank_pdf(
    *,
    pdf_path: Path,
    db_path: Path,
    statement_period: str | None = None,
) -> BankImportResult:
    """statement_period es. 2025-04 (opzionale; default dal nome file o 'unknown')."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    movements = parse_sella_statement_pdf(pdf_path)
    period = statement_period
    if not period:
        stem = pdf_path.stem
        period = stem[:7] if len(stem) >= 7 else "unknown"

    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        imported_at = datetime.now(timezone.utc).isoformat()
        src = str(pdf_path.resolve())
        existing_hashes = _load_existing_bank_hashes(conn)
        existing_seq_keys = _load_existing_bank_seq_keys(conn)
        pdf_seq_keys = _load_pdf_seq_keys(conn, src)
        batch_seq: dict[tuple, int] = {}
        ins, skip = 0, 0
        for m in movements:
            bk = _movement_key(m)
            batch_seq[bk] = batch_seq.get(bk, 0) + 1
            pdf_seq = batch_seq[bk]
            pdf_sk = _seq_key(bk, pdf_seq)
            if pdf_sk in pdf_seq_keys:
                skip += 1
                continue
            seq = pdf_seq
            while _seq_key(bk, seq) in existing_seq_keys:
                seq += 1
            sk = _seq_key(bk, seq)
            rh = _row_hash(m, seq=seq)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, statement_period, booking_date, value_date,
                  description, debit, credit, source_pdf, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rh,
                    period,
                    m.booking_date,
                    m.value_date,
                    m.description,
                    m.debit,
                    m.credit,
                    src,
                    imported_at,
                ),
            )
            existing_hashes.add(rh)
            existing_seq_keys.add(sk)
            pdf_seq_keys.add(pdf_sk)
            batch_seq[bk] = pdf_seq
            ins += 1
        n_reclass = reclassify_bank_transactions(conn)
        n_dedupe = dedupe_bank_transactions(conn)
        refresh_bank_row_hashes(conn)
        curv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if curv.fetchone():
            rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()
    return BankImportResult(
        inserted=ins,
        skipped=skip,
        movements_seen=len(movements),
        reclassified=n_reclass,
        deduped=n_dedupe,
    )


def reclassify_bank_transactions(conn: sqlite3.Connection) -> int:
    """Ricalcola debit/credit dalle descrizioni (dopo fix euristica parser)."""
    ensure_extended_schema(conn)
    updated = 0
    for row in conn.execute(
        "SELECT id, description, debit, credit FROM bank_transactions"
    ):
        rid, desc, deb, cred = row
        amt = deb if deb is not None else cred
        if amt is None:
            continue
        new_deb, new_cred = _classify_debit_credit(str(desc or ""), float(amt))
        if (new_deb, new_cred) != (deb, cred):
            conn.execute(
                "UPDATE bank_transactions SET debit = ?, credit = ? WHERE id = ?",
                (new_deb, new_cred, int(rid)),
            )
            updated += 1
    from tiktok_shopify_reconcile.bank_match import clear_shopify_match_from_outgoing_bank_rows

    clear_shopify_match_from_outgoing_bank_rows(conn)
    return updated


def reclassify_bank_db(db_path: Path) -> int:
    """Ricalcola addebiti/accrediti su tutte le righe banca (senza re-import PDF)."""
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        n = reclassify_bank_transactions(conn)
        dedupe_bank_transactions(conn)
        refresh_bank_row_hashes(conn)
        curv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if curv.fetchone() and n:
            rebuild_reconciliation_detail_view(conn)
        conn.commit()
        return n
    finally:
        conn.close()


def dedupe_bank_db(db_path: Path) -> int:
    """Rimuove duplicati banca e aggiorna row_hash (senza re-import PDF)."""
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        n = dedupe_bank_transactions(conn)
        refresh_bank_row_hashes(conn)
        curv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if curv.fetchone() and n:
            rebuild_reconciliation_detail_view(conn)
        conn.commit()
        return n
    finally:
        conn.close()
