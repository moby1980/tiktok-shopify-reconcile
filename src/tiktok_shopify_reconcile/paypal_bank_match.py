"""Abbina bonifici banca da PayPal ai trasferimenti PayPal verso banca.

Criteri: stesso importo (al centesimo) e stessa data (con piccolo slack
per l'accredito banca, tipicamente +1 giorno lavorativo).

Per ogni abbinamento crea **una** nota PN (data PayPal + importo) e scrive lo
**stesso** progressivo (id nota) sul campo Reg PN (``reg_iva``) di banca e
PayPal: il progressivo è volutamente duplicabile su più estratti collegati
allo stesso giroconto (non è una chiave univoca per riga).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from tiktok_shopify_reconcile.pn_notes import (
    STATEMENT_PAYPAL,
    create_pn_note,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


@dataclass
class PaypalBankMatchSummary:
    matched: int
    ambiguous: int
    unmatched_paypal: int
    paypal_payouts_total: int
    bank_paypal_credits_total: int
    pn_notes_created: int = 0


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


def is_paypal_bank_credit_description(description: object) -> bool:
    """True se il movimento banca è un accredito da PayPal."""
    return "PAYPAL" in str(description or "").upper()


def paypal_bank_pn_progressive_from_note(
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


def _create_transfer_pn_note(
    conn: sqlite3.Connection,
    *,
    paypal_date: str,
    amount: float,
    pp_id: int,
    bank_id: int,
    bank_date: str | None,
) -> tuple[int, str]:
    """Crea nota PN (progressivo annuale automatico) e restituisce (note_id, progressivo)."""
    bank_bit = f" · banca {bank_date}" if bank_date and bank_date != paypal_date else ""
    notes = (
        f"Trasferimento PayPal→banca · data PayPal {paypal_date}{bank_bit} "
        f"· €{amount:.2f} · PP#{pp_id} · bank#{bank_id}"
    )
    note_id = create_pn_note(
        conn,
        note_date=paypal_date,
        amount=amount,
        statement_source=STATEMENT_PAYPAL,
        notes=notes,
    )
    progressive = paypal_bank_pn_progressive_from_note(conn, note_id)
    return note_id, progressive


def _is_auto_bank_ref(ref: object) -> bool:
    s = str(ref or "").strip()
    if not s:
        return True
    if s.startswith(("TT:", "SP:", "KL:", "PP:", "BK:", "YT:")):
        return True
    parts = [p.strip() for p in s.split("|") if p.strip()]
    if not parts:
        return True
    return all(p.startswith("SH:") and p[3:].isdigit() for p in parts)


def _is_auto_paypal_ref(ref: object) -> bool:
    """Ref automatico su riga PayPal (payout→banca o ordine SH:)."""
    s = str(ref or "").strip()
    if not s:
        return True
    if s.startswith("BK:"):
        return True
    parts = [p.strip() for p in s.split("|") if p.strip()]
    if not parts:
        return True
    return all(p.startswith("SH:") and p[3:].isdigit() for p in parts)


def _already_linked_to_paypal(ref: object) -> bool:
    s = str(ref or "").strip().upper()
    return s.startswith("PP:") or "|PP:" in f"|{s}"


def _already_linked_to_bank(ref: object) -> bool:
    s = str(ref or "").strip().upper()
    return s.startswith("BK:")


def _parse_bk_bank_id(ref: object) -> int | None:
    s = str(ref or "").strip()
    if not s.upper().startswith("BK:"):
        return None
    body = s[3:].strip().split("|")[0].strip()
    return int(body) if body.isdigit() else None


def _set_reg_pn_progressive(
    conn: sqlite3.Connection,
    *,
    bank_id: int,
    pp_id: int,
    progressive: str,
) -> None:
    """Scrive il progressivo nel campo Reg PN (``reg_iva``) su banca e PayPal."""
    for table, row_id in (
        ("bank_transactions", bank_id),
        ("paypal_transactions", pp_id),
    ):
        row = conn.execute(
            f"""
            SELECT TRIM(COALESCE(reg_iva, '')), TRIM(COALESCE(report_note, ''))
            FROM {table} WHERE id = ?
            """,
            (row_id,),
        ).fetchone()
        if not row:
            continue
        reg, note = str(row[0] or ""), str(row[1] or "")
        # Sempre allinea Reg PN al progressivo condiviso se vuoto o diverso
        # solo quando il lato è ancora vuoto (non sovrascrivere reg manuali
        # non-numerici / già impostati dal commercialista in modo diverso).
        if not reg:
            conn.execute(
                f"UPDATE {table} SET reg_iva = ? WHERE id = ?",
                (progressive, row_id),
            )
        if not note:
            conn.execute(
                f"UPDATE {table} SET report_note = ? WHERE id = ?",
                (f"Nota PN {progressive}", row_id),
            )


def _pair_needs_reg_pn(
    conn: sqlite3.Connection, *, bank_id: int, pp_id: int
) -> bool:
    for table, row_id in (
        ("bank_transactions", bank_id),
        ("paypal_transactions", pp_id),
    ):
        row = conn.execute(
            f"SELECT TRIM(COALESCE(reg_iva, '')) FROM {table} WHERE id = ?",
            (row_id,),
        ).fetchone()
        if not row or not str(row[0] or "").strip():
            return True
    return False


def _ensure_reg_pn_for_pair(
    conn: sqlite3.Connection,
    *,
    bank_id: int,
    pp_id: int,
    paypal_date: str,
    amount: float,
    bank_date: str | None,
) -> int | None:
    """
    Garantisce lo stesso progressivo in Reg PN su banca e PayPal.
    Crea la nota PN se serve; restituisce note_id se creata.
    """
    bank_reg = conn.execute(
        "SELECT TRIM(COALESCE(reg_iva, '')) FROM bank_transactions WHERE id = ?",
        (bank_id,),
    ).fetchone()
    pp_reg = conn.execute(
        "SELECT TRIM(COALESCE(reg_iva, '')) FROM paypal_transactions WHERE id = ?",
        (pp_id,),
    ).fetchone()
    existing_bank = str(bank_reg[0] if bank_reg else "") or ""
    existing_pp = str(pp_reg[0] if pp_reg else "") or ""

    shared = ""
    if existing_bank.isdigit():
        shared = existing_bank
    elif existing_pp.isdigit():
        shared = existing_pp

    note_id: int | None = None
    if not shared:
        note_id, shared = _create_transfer_pn_note(
            conn,
            paypal_date=paypal_date,
            amount=amount,
            pp_id=pp_id,
            bank_id=bank_id,
            bank_date=bank_date,
        )

    _set_reg_pn_progressive(
        conn, bank_id=bank_id, pp_id=pp_id, progressive=shared
    )
    return note_id


def run_paypal_bank_match(
    db_path: Path | sqlite3.Connection,
    *,
    amount_tolerance: float = 0.02,
    day_slack: int = 3,
) -> PaypalBankMatchSummary:
    """
    Abbina trasferimenti PayPal verso banca (``is_payout_transfer`` + debit)
    agli accrediti banca «BONIFICO … PAYPAL …».

    - Importo: differenza ≤ ``amount_tolerance`` (default 2 centesimi).
    - Data: accredito banca nello stesso giorno del trasferimento PayPal, oppure
      fino a ``day_slack`` giorni dopo (default 3: weekend / festivi).
    - Per ogni match: nota PN + **stesso progressivo nel campo Reg PN**
      (``reg_iva``) su banca e PayPal.
    """
    own_conn = not isinstance(db_path, sqlite3.Connection)
    conn: sqlite3.Connection = (
        db_path if isinstance(db_path, sqlite3.Connection) else sqlite3.connect(db_path)
    )
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)

        paypal_rows = conn.execute(
            """
            SELECT id, booking_date, debit, COALESCE(reconcile_ref, '') AS reconcile_ref
            FROM paypal_transactions
            WHERE COALESCE(is_payout_transfer, 0) = 1
              AND debit IS NOT NULL AND debit > 0
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()

        bank_rows = conn.execute(
            """
            SELECT id, booking_date, credit, description,
                   COALESCE(reconcile_ref, '') AS reconcile_ref
            FROM bank_transactions
            WHERE credit IS NOT NULL AND credit > 0
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()

        bank_paypal = [
            r for r in bank_rows if is_paypal_bank_credit_description(r["description"])
        ]
        bank_by_id = {int(r["id"]): r for r in bank_paypal}

        used_bank: set[int] = set()
        for brow in bank_paypal:
            if _already_linked_to_paypal(brow["reconcile_ref"]):
                used_bank.add(int(brow["id"]))

        matched = 0
        ambiguous = 0
        unmatched = 0
        pn_notes_created = 0

        for prow in paypal_rows:
            pp_id = int(prow["id"])
            amount = _float_or_none(prow["debit"])
            piso = _iso_date(prow["booking_date"])
            if amount is None or not piso:
                if not _already_linked_to_bank(prow["reconcile_ref"]):
                    unmatched += 1
                continue

            # Già collegato: backfill Reg PN se manca su uno dei due lati.
            if _already_linked_to_bank(prow["reconcile_ref"]):
                bid = _parse_bk_bank_id(prow["reconcile_ref"])
                if bid is not None and _pair_needs_reg_pn(
                    conn, bank_id=bid, pp_id=pp_id
                ):
                    brow = bank_by_id.get(bid)
                    bank_date = _iso_date(brow["booking_date"]) if brow else None
                    created = _ensure_reg_pn_for_pair(
                        conn,
                        bank_id=bid,
                        pp_id=pp_id,
                        paypal_date=piso,
                        amount=amount,
                        bank_date=bank_date,
                    )
                    if created is not None:
                        pn_notes_created += 1
                continue

            try:
                pday = date.fromisoformat(piso)
            except ValueError:
                unmatched += 1
                continue

            candidates: list[tuple[int, int, float, str | None]] = []
            for brow in bank_paypal:
                bid = int(brow["id"])
                if bid in used_bank:
                    continue
                if not _is_auto_bank_ref(brow["reconcile_ref"]):
                    continue
                if _already_linked_to_paypal(brow["reconcile_ref"]):
                    continue
                credit = _float_or_none(brow["credit"])
                biso = _iso_date(brow["booking_date"])
                if credit is None or not biso:
                    continue
                if abs(credit - amount) > amount_tolerance:
                    continue
                try:
                    bday = date.fromisoformat(biso)
                except ValueError:
                    continue
                delta = (bday - pday).days
                if delta < 0 or delta > day_slack:
                    continue
                candidates.append((bid, delta, credit, biso))

            if not candidates:
                unmatched += 1
                continue

            candidates.sort(key=lambda x: (x[1], x[0]))
            best_delta = candidates[0][1]
            best = [c for c in candidates if c[1] == best_delta]
            if len(best) > 1:
                ambiguous += 1
                unmatched += 1
                continue

            bid, _delta, _credit, bank_date = best[0]
            used_bank.add(bid)

            created = _ensure_reg_pn_for_pair(
                conn,
                bank_id=bid,
                pp_id=pp_id,
                paypal_date=piso,
                amount=amount,
                bank_date=bank_date,
            )
            if created is not None:
                pn_notes_created += 1

            conn.execute(
                "UPDATE bank_transactions SET reconcile_ref = ? WHERE id = ?",
                (f"PP:{pp_id}", bid),
            )
            if _is_auto_paypal_ref(prow["reconcile_ref"]):
                conn.execute(
                    "UPDATE paypal_transactions SET reconcile_ref = ? WHERE id = ?",
                    (f"BK:{bid}", pp_id),
                )
            matched += 1

        if own_conn:
            conn.commit()

        return PaypalBankMatchSummary(
            matched=matched,
            ambiguous=ambiguous,
            unmatched_paypal=unmatched,
            paypal_payouts_total=len(paypal_rows),
            bank_paypal_credits_total=len(bank_paypal),
            pn_notes_created=pn_notes_created,
        )
    finally:
        if own_conn:
            conn.close()
