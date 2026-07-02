"""Segnalibro riconciliazione Reg PN (banca → carta → PayPal)."""

from __future__ import annotations

import calendar
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

SOURCE_BANK = "bank"
SOURCE_CREDIT_CARD = "credit_card"
SOURCE_PAYPAL = "paypal"

SOURCE_ORDER = (SOURCE_BANK, SOURCE_CREDIT_CARD, SOURCE_PAYPAL)

SOURCE_LABELS: dict[str, str] = {
    SOURCE_BANK: "Banca",
    SOURCE_CREDIT_CARD: "Carta di credito",
    SOURCE_PAYPAL: "PayPal",
}

SOURCE_BROWSE_PATH: dict[str, str] = {
    SOURCE_BANK: "/browse/bank_transactions",
    SOURCE_CREDIT_CARD: "/browse/credit_card_transactions",
    SOURCE_PAYPAL: "/browse/paypal_transactions",
}

MONTH_NAMES_IT = (
    "",
    "Gennaio",
    "Febbraio",
    "Marzo",
    "Aprile",
    "Maggio",
    "Giugno",
    "Luglio",
    "Agosto",
    "Settembre",
    "Ottobre",
    "Novembre",
    "Dicembre",
)


def ensure_reconciliation_bookmark_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reconciliation_bookmark (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          work_month TEXT NOT NULL DEFAULT '',
          next_source TEXT NOT NULL DEFAULT 'bank',
          last_reg_pn TEXT,
          last_tx_source TEXT,
          last_tx_id INTEGER,
          last_tx_date TEXT,
          last_tx_label TEXT,
          note TEXT,
          updated_at TEXT NOT NULL
        )
        """
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _short_label(text: object, *, max_len: int = 72) -> str:
    s = re.sub(r"\s+", " ", str(text or "").strip())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def _month_bounds(work_month: str) -> tuple[str, str] | None:
    wm = (work_month or "").strip()
    if len(wm) != 7 or wm[4] != "-":
        return None
    try:
        year = int(wm[:4])
        month = int(wm[5:7])
        if not (1 <= month <= 12):
            return None
        last_day = calendar.monthrange(year, month)[1]
        return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"
    except ValueError:
        return None


def work_month_label(work_month: str) -> str:
    wm = (work_month or "").strip()
    if len(wm) != 7 or wm[4] != "-":
        return wm or "—"
    try:
        month = int(wm[5:7])
        year = int(wm[:4])
        if 1 <= month <= 12:
            return f"{MONTH_NAMES_IT[month]} {year}"
    except ValueError:
        pass
    return wm


def default_work_month(*, work_year: int | None = None) -> str:
    now = datetime.now(timezone.utc)
    if work_year is not None:
        return f"{work_year:04d}-{now.month:02d}"
    return f"{now.year:04d}-{now.month:02d}"


def get_bookmark(conn: sqlite3.Connection) -> dict[str, Any] | None:
    ensure_reconciliation_bookmark_schema(conn)
    row = conn.execute(
        """
        SELECT work_month, next_source, last_reg_pn, last_tx_source, last_tx_id,
               last_tx_date, last_tx_label, note, updated_at
        FROM reconciliation_bookmark WHERE id = 1
        """
    ).fetchone()
    if not row:
        return None
    return {
        "work_month": str(row[0] or ""),
        "next_source": str(row[1] or SOURCE_BANK),
        "last_reg_pn": row[2],
        "last_tx_source": row[3],
        "last_tx_id": row[4],
        "last_tx_date": row[5],
        "last_tx_label": row[6],
        "note": row[7],
        "updated_at": row[8],
    }


def save_bookmark(conn: sqlite3.Connection, data: dict[str, Any]) -> None:
    ensure_reconciliation_bookmark_schema(conn)
    next_source = str(data.get("next_source") or SOURCE_BANK).strip()
    if next_source not in SOURCE_LABELS:
        next_source = SOURCE_BANK
    conn.execute(
        """
        INSERT INTO reconciliation_bookmark (
          id, work_month, next_source, last_reg_pn, last_tx_source, last_tx_id,
          last_tx_date, last_tx_label, note, updated_at
        ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
          work_month = excluded.work_month,
          next_source = excluded.next_source,
          last_reg_pn = excluded.last_reg_pn,
          last_tx_source = excluded.last_tx_source,
          last_tx_id = excluded.last_tx_id,
          last_tx_date = excluded.last_tx_date,
          last_tx_label = excluded.last_tx_label,
          note = excluded.note,
          updated_at = excluded.updated_at
        """,
        (
            str(data.get("work_month") or "").strip(),
            next_source,
            (str(data.get("last_reg_pn")).strip() if data.get("last_reg_pn") else None),
            (str(data.get("last_tx_source")).strip() if data.get("last_tx_source") else None),
            data.get("last_tx_id"),
            (str(data.get("last_tx_date")).strip() if data.get("last_tx_date") else None),
            (str(data.get("last_tx_label")).strip() if data.get("last_tx_label") else None),
            (str(data.get("note")).strip() if data.get("note") else None),
            str(data.get("updated_at") or _now_iso()),
        ),
    )


def save_bookmark_manual(
    conn: sqlite3.Connection,
    *,
    work_month: str,
    next_source: str,
    last_reg_pn: str = "",
    note: str = "",
) -> None:
    existing = get_bookmark(conn) or {}
    data = dict(existing)
    data["work_month"] = (work_month or "").strip()
    data["next_source"] = (next_source or SOURCE_BANK).strip()
    if last_reg_pn.strip():
        data["last_reg_pn"] = last_reg_pn.strip()
    data["note"] = note.strip() or None
    data["updated_at"] = _now_iso()
    save_bookmark(conn, data)


def _fetch_tx(conn: sqlite3.Connection, source: str, tx_id: int) -> dict[str, Any] | None:
    if source == SOURCE_BANK:
        row = conn.execute(
            "SELECT id, booking_date, description FROM bank_transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()
        if not row:
            return None
        return {"id": row[0], "booking_date": row[1], "description": row[2]}
    if source == SOURCE_CREDIT_CARD:
        row = conn.execute(
            """
            SELECT id, COALESCE(booking_date, operation_date), description
            FROM credit_card_transactions WHERE id = ?
            """,
            (tx_id,),
        ).fetchone()
        if not row:
            return None
        return {"id": row[0], "booking_date": row[1], "description": row[2]}
    if source == SOURCE_PAYPAL:
        row = conn.execute(
            "SELECT id, booking_date, description FROM paypal_transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()
        if not row:
            return None
        return {"id": row[0], "booking_date": row[1], "description": row[2]}
    return None


def update_bookmark_from_regiva_saves(
    conn: sqlite3.Connection,
    *,
    source: str,
    saves: list[tuple[int, str]],
) -> None:
    """Aggiorna il segnalibro dopo Salva reg PN (solo valori non vuoti)."""
    if source not in SOURCE_LABELS:
        return
    meaningful = [(tx_id, reg.strip()) for tx_id, reg in saves if reg and reg.strip()]
    if not meaningful:
        return

    best_tx: dict[str, Any] | None = None
    best_reg = ""
    for tx_id, reg in meaningful:
        tx = _fetch_tx(conn, source, tx_id)
        if not tx:
            continue
        bdate = str(tx.get("booking_date") or "")[:10]
        key = (bdate, int(tx["id"]))
        if best_tx is None or key >= (str(best_tx.get("booking_date") or "")[:10], int(best_tx["id"])):
            best_tx = tx
            best_reg = reg

    if not best_tx:
        return

    existing = get_bookmark(conn) or {}
    bdate = str(best_tx.get("booking_date") or "")[:10]
    work_month = bdate[:7] if len(bdate) >= 7 else str(existing.get("work_month") or "")
    data = dict(existing)
    data.update(
        {
            "work_month": work_month or str(existing.get("work_month") or ""),
            "next_source": source,
            "last_reg_pn": best_reg,
            "last_tx_source": source,
            "last_tx_id": best_tx["id"],
            "last_tx_date": bdate or None,
            "last_tx_label": _short_label(best_tx.get("description")),
            "updated_at": _now_iso(),
        }
    )
    save_bookmark(conn, data)


DEFAULT_RESUME_PAGE_SIZE = 50


def _tx_reg_pn_filled(conn: sqlite3.Connection, source: str, tx_id: int) -> bool:
    if source == SOURCE_BANK:
        row = conn.execute(
            "SELECT reg_iva FROM bank_transactions WHERE id = ?", (tx_id,)
        ).fetchone()
    elif source == SOURCE_CREDIT_CARD:
        row = conn.execute(
            "SELECT reg_iva FROM credit_card_transactions WHERE id = ?", (tx_id,)
        ).fetchone()
    elif source == SOURCE_PAYPAL:
        row = conn.execute(
            "SELECT reg_iva FROM paypal_transactions WHERE id = ?", (tx_id,)
        ).fetchone()
    else:
        return False
    return bool(row and str(row[0] or "").strip())


def page_for_tx_in_month(
    conn: sqlite3.Connection,
    source: str,
    tx_id: int,
    work_month: str,
    *,
    page_size: int = DEFAULT_RESUME_PAGE_SIZE,
) -> int:
    """Pagina browse (1-based) che contiene la transazione nel mese del segnalibro."""
    bounds = _month_bounds(work_month)
    if not bounds or page_size < 1:
        return 1
    fd, td = bounds
    if source == SOURCE_BANK:
        row = conn.execute(
            "SELECT substr(booking_date, 1, 10), id FROM bank_transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()
        if not row:
            return 1
        bdate, tid = str(row[0] or "")[:10], int(row[1])
        if bdate < fd or bdate > td:
            return 1
        count = conn.execute(
            """
            SELECT COUNT(*) FROM bank_transactions
            WHERE substr(booking_date, 1, 10) >= ? AND substr(booking_date, 1, 10) <= ?
              AND (
                substr(booking_date, 1, 10) < ?
                OR (substr(booking_date, 1, 10) = ? AND id < ?)
              )
            """,
            (fd, td, bdate, bdate, tid),
        ).fetchone()[0]
    elif source == SOURCE_CREDIT_CARD:
        row = conn.execute(
            """
            SELECT substr(COALESCE(booking_date, operation_date), 1, 10), id
            FROM credit_card_transactions WHERE id = ?
            """,
            (tx_id,),
        ).fetchone()
        if not row:
            return 1
        bdate, tid = str(row[0] or "")[:10], int(row[1])
        if bdate < fd or bdate > td:
            return 1
        count = conn.execute(
            """
            SELECT COUNT(*) FROM credit_card_transactions
            WHERE substr(COALESCE(booking_date, operation_date), 1, 10) >= ?
              AND substr(COALESCE(booking_date, operation_date), 1, 10) <= ?
              AND (
                substr(COALESCE(booking_date, operation_date), 1, 10) < ?
                OR (
                  substr(COALESCE(booking_date, operation_date), 1, 10) = ?
                  AND id < ?
                )
              )
            """,
            (fd, td, bdate, bdate, tid),
        ).fetchone()[0]
    elif source == SOURCE_PAYPAL:
        row = conn.execute(
            "SELECT substr(booking_date, 1, 10), id FROM paypal_transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()
        if not row:
            return 1
        bdate, tid = str(row[0] or "")[:10], int(row[1])
        if bdate < fd or bdate > td:
            return 1
        count = conn.execute(
            """
            SELECT COUNT(*) FROM paypal_transactions
            WHERE substr(booking_date, 1, 10) >= ? AND substr(booking_date, 1, 10) <= ?
              AND (
                substr(booking_date, 1, 10) < ?
                OR (substr(booking_date, 1, 10) = ? AND id < ?)
              )
            """,
            (fd, td, bdate, bdate, tid),
        ).fetchone()[0]
    else:
        return 1
    return max(1, (int(count) // page_size) + 1)


def _next_work_month(work_month: str) -> str | None:
    wm = (work_month or "").strip()
    if len(wm) != 7 or wm[4] != "-":
        return None
    try:
        year = int(wm[:4])
        month = int(wm[5:7])
    except ValueError:
        return None
    if not (1 <= month <= 12):
        return None
    month += 1
    if month > 12:
        year += 1
        month = 1
    if year > 2100:
        return None
    return f"{year:04d}-{month:02d}"


def find_next_unnumbered_forward(
    conn: sqlite3.Connection,
    source: str,
    start_work_month: str,
    *,
    max_months: int = 36,
) -> tuple[dict[str, Any] | None, str]:
    """Primo movimento senza reg PN dal mese indicato in avanti."""
    wm = (start_work_month or "").strip()
    if not wm:
        return None, start_work_month
    for _ in range(max(1, max_months)):
        hit = find_next_unnumbered(conn, source, wm)
        if hit:
            return hit, wm
        nxt = _next_work_month(wm)
        if not nxt:
            break
        wm = nxt
    return None, start_work_month


def find_next_unnumbered(
    conn: sqlite3.Connection,
    source: str,
    work_month: str,
) -> dict[str, Any] | None:
    bounds = _month_bounds(work_month)
    if not bounds:
        return None
    fd, td = bounds
    if source == SOURCE_BANK:
        row = conn.execute(
            """
            SELECT id, booking_date, description
            FROM bank_transactions
            WHERE substr(booking_date, 1, 10) >= ? AND substr(booking_date, 1, 10) <= ?
              AND (reg_iva IS NULL OR TRIM(reg_iva) = '')
            ORDER BY substr(booking_date, 1, 10) ASC, id ASC
            LIMIT 1
            """,
            (fd, td),
        ).fetchone()
    elif source == SOURCE_CREDIT_CARD:
        row = conn.execute(
            """
            SELECT id, COALESCE(booking_date, operation_date), description
            FROM credit_card_transactions
            WHERE substr(COALESCE(booking_date, operation_date), 1, 10) >= ?
              AND substr(COALESCE(booking_date, operation_date), 1, 10) <= ?
              AND (reg_iva IS NULL OR TRIM(reg_iva) = '')
            ORDER BY substr(COALESCE(booking_date, operation_date), 1, 10) ASC, id ASC
            LIMIT 1
            """,
            (fd, td),
        ).fetchone()
    elif source == SOURCE_PAYPAL:
        row = conn.execute(
            """
            SELECT id, booking_date, description
            FROM paypal_transactions
            WHERE substr(booking_date, 1, 10) >= ? AND substr(booking_date, 1, 10) <= ?
              AND (reg_iva IS NULL OR TRIM(reg_iva) = '')
            ORDER BY substr(booking_date, 1, 10) ASC, id ASC
            LIMIT 1
            """,
            (fd, td),
        ).fetchone()
    else:
        return None
    if not row:
        return None
    return {
        "id": row[0],
        "booking_date": str(row[1] or "")[:10],
        "description": _short_label(row[2]),
    }


def find_next_unnumbered_after(
    conn: sqlite3.Connection,
    source: str,
    after_tx_id: int,
) -> dict[str, Any] | None:
    """Prima riga senza reg PN dopo l'ultima lavorata (ordine data contabile, id)."""
    tx = _fetch_tx(conn, source, after_tx_id)
    if not tx:
        return None
    after_date = str(tx.get("booking_date") or "")[:10]
    if not after_date:
        return None
    if source == SOURCE_BANK:
        row = conn.execute(
            """
            SELECT id, booking_date, description
            FROM bank_transactions
            WHERE (reg_iva IS NULL OR TRIM(reg_iva) = '')
              AND (
                substr(booking_date, 1, 10) > ?
                OR (substr(booking_date, 1, 10) = ? AND id > ?)
              )
            ORDER BY substr(booking_date, 1, 10) ASC, id ASC
            LIMIT 1
            """,
            (after_date, after_date, after_tx_id),
        ).fetchone()
    elif source == SOURCE_CREDIT_CARD:
        row = conn.execute(
            """
            SELECT id, COALESCE(booking_date, operation_date), description
            FROM credit_card_transactions
            WHERE (reg_iva IS NULL OR TRIM(reg_iva) = '')
              AND (
                substr(COALESCE(booking_date, operation_date), 1, 10) > ?
                OR (
                  substr(COALESCE(booking_date, operation_date), 1, 10) = ?
                  AND id > ?
                )
              )
            ORDER BY substr(COALESCE(booking_date, operation_date), 1, 10) ASC, id ASC
            LIMIT 1
            """,
            (after_date, after_date, after_tx_id),
        ).fetchone()
    elif source == SOURCE_PAYPAL:
        row = conn.execute(
            """
            SELECT id, booking_date, description
            FROM paypal_transactions
            WHERE (reg_iva IS NULL OR TRIM(reg_iva) = '')
              AND (
                substr(booking_date, 1, 10) > ?
                OR (substr(booking_date, 1, 10) = ? AND id > ?)
              )
            ORDER BY substr(booking_date, 1, 10) ASC, id ASC
            LIMIT 1
            """,
            (after_date, after_date, after_tx_id),
        ).fetchone()
    else:
        return None
    if not row:
        return None
    return {
        "id": row[0],
        "booking_date": str(row[1] or "")[:10],
        "description": _short_label(row[2]),
    }


def resume_browse_url(
    source: str,
    work_month: str,
    *,
    resume_id: int | None = None,
    page: int = 1,
) -> str:
    path = SOURCE_BROWSE_PATH.get(source, SOURCE_BROWSE_PATH[SOURCE_BANK])
    bounds = _month_bounds(work_month)
    qs: dict[str, str] = {
        "apply_filter": "1",
        "page": str(max(1, page)),
        "page_size": str(DEFAULT_RESUME_PAGE_SIZE),
        # Ignora cookie anno in header: il mese del segnalibro può essere ≠ work_year.
        "nocookie": "1",
    }
    if bounds:
        qs["from_date"], qs["to_date"] = bounds
    if resume_id is not None:
        qs["resume_id"] = str(resume_id)
    return path + "?" + urlencode(qs)


def bookmark_view(
    conn: sqlite3.Connection,
    *,
    work_year: int | None = None,
) -> dict[str, Any]:
    """Dati arricchiti per template."""
    raw = get_bookmark(conn)
    empty = raw is None or not (
        (raw.get("work_month") or "").strip()
        or (raw.get("last_reg_pn") or "").strip()
        or (raw.get("note") or "").strip()
    )
    if raw is None:
        raw = {
            "work_month": default_work_month(work_year=work_year),
            "next_source": SOURCE_BANK,
            "last_reg_pn": None,
            "last_tx_source": None,
            "last_tx_id": None,
            "last_tx_date": None,
            "last_tx_label": None,
            "note": None,
            "updated_at": None,
        }

    next_source = str(raw.get("next_source") or SOURCE_BANK)
    if next_source not in SOURCE_LABELS:
        next_source = SOURCE_BANK
    work_month = str(raw.get("work_month") or "")
    resume_work_month = work_month
    suggested: dict[str, Any] | None = None
    if (
        raw.get("last_tx_source") == next_source
        and raw.get("last_tx_id")
    ):
        suggested = find_next_unnumbered_after(
            conn, next_source, int(raw["last_tx_id"])
        )
        if suggested:
            resume_work_month = str(suggested["booking_date"])[:7]
    if not suggested and work_month:
        suggested = find_next_unnumbered(conn, next_source, work_month)
        resume_work_month = work_month
    if not suggested and work_month:
        suggested, resume_work_month = find_next_unnumbered_forward(
            conn, next_source, work_month
        )
    resume_id = None
    if suggested:
        resume_id = suggested["id"]
    elif raw.get("last_tx_source") == next_source and raw.get("last_tx_id"):
        last_id = int(raw["last_tx_id"])
        if not _tx_reg_pn_filled(conn, next_source, last_id):
            resume_id = last_id

    resume_page = 1
    if resume_id is not None and resume_work_month:
        resume_page = page_for_tx_in_month(
            conn, next_source, resume_id, resume_work_month
        )

    last_source = str(raw.get("last_tx_source") or "")
    return {
        **raw,
        "empty": empty,
        "work_month_label": work_month_label(work_month),
        "resume_work_month": resume_work_month,
        "resume_work_month_label": work_month_label(resume_work_month),
        "next_source": next_source,
        "next_source_label": SOURCE_LABELS[next_source],
        "last_tx_source_label": SOURCE_LABELS.get(last_source, ""),
        "last_tx_date_it": _format_date_it(str(raw.get("last_tx_date") or "")),
        "suggested_next": suggested,
        "suggested_next_date_it": _format_date_it(str(suggested["booking_date"])) if suggested else "",
        "resume_url": resume_browse_url(
            next_source,
            resume_work_month,
            resume_id=resume_id,
            page=resume_page,
        ),
        "source_choices": [(k, SOURCE_LABELS[k]) for k in SOURCE_ORDER],
    }


def _format_date_it(iso: str) -> str:
    s = (iso or "").strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            dt = datetime.strptime(s, "%Y-%m-%d")
            return dt.strftime("%d/%m/%Y")
        except ValueError:
            pass
    return s
