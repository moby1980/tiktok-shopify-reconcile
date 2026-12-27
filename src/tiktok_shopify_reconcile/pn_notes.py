"""Prime note PN: promemoria contabili con allegato e riferimento estratto conto."""

from __future__ import annotations

import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from tiktok_shopify_reconcile.receipt_archive_import import plain_regiva_number
from tiktok_shopify_reconcile.reconciliation_bookmark import _month_bounds
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_REG_PN_STANDARD = re.compile(r"^\d+$")
_REG_PN_PREFIXED = re.compile(r"^[A-Za-z]+\d+$")

STATEMENT_BANK = "B"
STATEMENT_CARD = "C"
STATEMENT_PAYPAL = "P"
STATEMENT_SOURCES = (STATEMENT_BANK, STATEMENT_CARD, STATEMENT_PAYPAL)
STATEMENT_LABELS = {
    STATEMENT_BANK: "Banca",
    STATEMENT_CARD: "Carta",
    STATEMENT_PAYPAL: "PayPal",
}

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True)
class PnNoteUpload:
    original_name: str
    content: bytes
    mime_type: str | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def reg_pn_is_anomaly(value: object) -> bool:
    """True se reg PN non è solo cifre né prefisso+numero (es. ``?1``, ``foo``)."""
    s = str(value or "").strip()
    if not s:
        return False
    if _REG_PN_STANDARD.fullmatch(s) or _REG_PN_PREFIXED.fullmatch(s):
        return False
    return True


def pn_notes_dir(storage_root: Path, note_id: int) -> Path:
    path = storage_root / "pn_notes" / str(note_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _normalize_date(value: str | None) -> str | None:
    s = (value or "").strip()
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        year = int(s[:4])
        # Corregge typo browser/campo data (es. 0025-04-28 → 2025-04-28).
        if 0 < year < 100:
            year = 2000 + year
        if year < 2000 or year > 2099:
            raise ValueError(f"Anno data non valido: {s[:4]} (usa formato AAAA-MM-GG).")
        return f"{year:04d}-{s[5:10]}"
    return None


def repair_pn_note_typo_years(conn: sqlite3.Connection) -> int:
    """Corregge date salvate con anno typo (es. 0025 → 2025)."""
    fixed = 0
    rows = conn.execute(
        "SELECT id, note_date FROM pn_notes WHERE note_date GLOB '00[0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"
    ).fetchall()
    for note_id, note_date in rows:
        nd = _normalize_date(str(note_date))
        if nd and nd != str(note_date)[:10]:
            conn.execute(
                "UPDATE pn_notes SET note_date = ?, updated_at = ? WHERE id = ?",
                (nd, _now_iso(), int(note_id)),
            )
            fixed += 1
    return fixed


def _normalize_source(value: str | None) -> str | None:
    s = (value or "").strip().upper()
    if s in STATEMENT_SOURCES:
        return s
    return None


def _parse_amount(value: str | None) -> float | None:
    s = (value or "").strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def next_reg_pn_number(
    conn: sqlite3.Connection,
    year: int,
    *,
    exclude_note_id: int | None = None,
) -> int:
    """Prossimo progressivo Reg PN numerico per l'anno (riparte da 1 ogni anno).

    Considera solo ``reg_pn`` interamente numerici delle note con data in ``year``.
    Valori prefissati (es. ``P7``) o anomali non entrano nella sequenza.
    Se ``exclude_note_id`` è valorizzato (nota in modifica/riassegnazione), quel
    progressivo non conta: così svuotando 100 con max altri = 66 si ottiene 67.
    """
    ensure_extended_schema(conn)
    y = int(year)
    sql = """
        SELECT TRIM(reg_pn) AS reg_pn
        FROM pn_notes
        WHERE substr(note_date, 1, 4) = ?
          AND TRIM(COALESCE(reg_pn, '')) GLOB '[0-9]*'
          AND TRIM(COALESCE(reg_pn, '')) != ''
    """
    params: list[object] = [f"{y:04d}"]
    if exclude_note_id is not None:
        sql += " AND id != ?"
        params.append(int(exclude_note_id))
    row = conn.execute(sql, params).fetchall()
    max_n = 0
    for (reg,) in row:
        s = str(reg or "").strip()
        if s.isdigit():
            max_n = max(max_n, int(s))
    return max_n + 1


def next_reg_pn_for_date(
    conn: sqlite3.Connection,
    note_date: str,
    *,
    exclude_note_id: int | None = None,
) -> str:
    """Progressivo suggerito (stringa) in base all'anno della data nota."""
    nd = _normalize_date(note_date)
    if not nd:
        raise ValueError("Data obbligatoria per il progressivo Reg PN.")
    return str(
        next_reg_pn_number(
            conn, int(nd[:4]), exclude_note_id=exclude_note_id
        )
    )


def resolve_reg_pn_from_form(
    conn: sqlite3.Connection,
    *,
    note_date: str | None,
    reg_pn: str | None,
    reassign_if_empty: bool = True,
    exclude_note_id: int | None = None,
) -> str | None:
    """Valore Reg PN da form: se vuoto e ``reassign_if_empty``, prossimo progressivo."""
    reg = (reg_pn or "").strip()
    if reg:
        return reg
    if not reassign_if_empty:
        return None
    nd = _normalize_date(note_date or "")
    if not nd:
        raise ValueError("Data obbligatoria per riassegnare il progressivo Reg PN.")
    return next_reg_pn_for_date(conn, nd, exclude_note_id=exclude_note_id)


def propagate_pn_note_reg_to_links(
    conn: sqlite3.Connection,
    note_id: int,
    *,
    old_reg: str | None,
    new_reg: str,
) -> int:
    """Propaga il nuovo Reg PN su estratti (e ordine Shopify) collegati alla nota."""
    ensure_extended_schema(conn)
    nid = int(note_id)
    new = (new_reg or "").strip()
    if not new:
        return 0
    old = (old_reg or "").strip()
    if old == new:
        return 0
    refs = (f"PN:{nid}", f"YT:{nid}", f"PP:{nid}")
    old_report = f"Nota PN {old}" if old else None
    new_report = f"Nota PN {new}"
    updated = 0
    for table in STATEMENT_TABLES:
        if old and old_report:
            cur = conn.execute(
                f"""
                UPDATE {table}
                SET reg_iva = ?,
                    report_note = CASE
                      WHEN TRIM(COALESCE(report_note, '')) = ? THEN ?
                      WHEN TRIM(COALESCE(reconcile_ref, '')) IN (?, ?, ?)
                           AND (
                             TRIM(COALESCE(report_note, '')) = ''
                             OR TRIM(COALESCE(report_note, '')) LIKE 'Nota PN %'
                           )
                      THEN ?
                      ELSE report_note
                    END,
                    reconcile_ref = COALESCE(NULLIF(TRIM(reconcile_ref), ''), ?)
                WHERE TRIM(COALESCE(reconcile_ref, '')) IN (?, ?, ?)
                   OR TRIM(COALESCE(reg_iva, '')) = ?
                """,
                (
                    new,
                    old_report,
                    new_report,
                    *refs,
                    new_report,
                    f"PN:{nid}",
                    *refs,
                    old,
                ),
            )
        else:
            cur = conn.execute(
                f"""
                UPDATE {table}
                SET reg_iva = ?,
                    report_note = CASE
                      WHEN TRIM(COALESCE(reconcile_ref, '')) IN (?, ?, ?)
                           AND (
                             TRIM(COALESCE(report_note, '')) = ''
                             OR TRIM(COALESCE(report_note, '')) LIKE 'Nota PN %'
                           )
                      THEN ?
                      ELSE report_note
                    END,
                    reconcile_ref = COALESCE(NULLIF(TRIM(reconcile_ref), ''), ?)
                WHERE TRIM(COALESCE(reconcile_ref, '')) IN (?, ?, ?)
                """,
                (new, *refs, new_report, f"PN:{nid}", *refs),
            )
        updated += int(cur.rowcount or 0)

    note_text = ""
    got = conn.execute(
        "SELECT COALESCE(notes, '') FROM pn_notes WHERE id = ?", (nid,)
    ).fetchone()
    if got:
        note_text = str(got[0] or "")
    oid_m = re.search(r"shopify:(\d+)", note_text, re.IGNORECASE)
    if oid_m:
        oid = int(oid_m.group(1))
        if old:
            cur = conn.execute(
                """
                UPDATE shopify_orders
                SET reg_iva = ?
                WHERE shopify_order_id = ?
                  AND (
                    TRIM(COALESCE(reg_iva, '')) = ?
                    OR TRIM(COALESCE(reg_iva, '')) = ''
                  )
                """,
                (new, oid, old),
            )
        else:
            cur = conn.execute(
                """
                UPDATE shopify_orders
                SET reg_iva = ?
                WHERE shopify_order_id = ?
                  AND TRIM(COALESCE(reg_iva, '')) = ''
                """,
                (new, oid),
            )
        updated += int(cur.rowcount or 0)
    return updated


def create_pn_note(
    conn: sqlite3.Connection,
    *,
    note_date: str,
    amount: float | None = None,
    statement_source: str | None = None,
    reg_pn: str | None = None,
    notes: str | None = None,
    next_year_flag: bool = False,
    auto_reg_pn: bool = True,
) -> int:
    """Crea una nota PN.

    Se ``reg_pn`` è vuoto e ``auto_reg_pn`` è True, assegna il prossimo
    progressivo numerico dell'anno della data (campo comunque modificabile dopo).
    """
    ensure_extended_schema(conn)
    nd = _normalize_date(note_date)
    if not nd:
        raise ValueError("Data obbligatoria.")
    src = _normalize_source(statement_source)
    reg = (reg_pn or "").strip() or None
    if not reg and auto_reg_pn:
        reg = next_reg_pn_for_date(conn, nd)
    now = _now_iso()
    cur = conn.execute(
        """
        INSERT INTO pn_notes (
          note_date, amount, statement_source, reg_pn, notes,
          resolved, next_year_flag, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
        """,
        (
            nd,
            amount,
            src,
            reg,
            (notes or "").strip() or None,
            1 if next_year_flag else 0,
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


def update_pn_note(
    conn: sqlite3.Connection,
    note_id: int,
    *,
    note_date: str | None = None,
    amount: float | None = None,
    amount_set: bool = False,
    statement_source: str | None = None,
    source_set: bool = False,
    reg_pn: str | None = None,
    notes: str | None = None,
    resolved: bool | None = None,
    next_year_flag: bool | None = None,
) -> bool:
    ensure_extended_schema(conn)
    row = conn.execute("SELECT id FROM pn_notes WHERE id = ?", (note_id,)).fetchone()
    if not row:
        return False
    fields: list[str] = []
    params: list[object] = []
    if note_date is not None:
        nd = _normalize_date(note_date)
        if not nd:
            raise ValueError("Data non valida.")
        fields.append("note_date = ?")
        params.append(nd)
    if amount_set:
        fields.append("amount = ?")
        params.append(amount)
    if source_set:
        fields.append("statement_source = ?")
        params.append(_normalize_source(statement_source))
    if reg_pn is not None:
        fields.append("reg_pn = ?")
        params.append((reg_pn or "").strip() or None)
    if notes is not None:
        fields.append("notes = ?")
        params.append((notes or "").strip() or None)
    if resolved is not None:
        fields.append("resolved = ?")
        params.append(1 if resolved else 0)
    if next_year_flag is not None:
        fields.append("next_year_flag = ?")
        params.append(1 if next_year_flag else 0)
    if not fields:
        return True
    fields.append("updated_at = ?")
    params.append(_now_iso())
    params.append(note_id)
    conn.execute(f"UPDATE pn_notes SET {', '.join(fields)} WHERE id = ?", params)
    return True


def delete_pn_note(conn: sqlite3.Connection, note_id: int, storage_root: Path) -> bool:
    ensure_extended_schema(conn)
    row = conn.execute(
        """
        SELECT attachment_stored_name,
               TRIM(COALESCE(reg_pn, '')),
               COALESCE(notes, '')
        FROM pn_notes WHERE id = ?
        """,
        (note_id,),
    ).fetchone()
    if not row:
        return False
    stored, reg_pn, notes = row[0], str(row[1] or "").strip(), str(row[2] or "")
    clear_statement_links_for_pn_note(
        conn, note_id, reg_pn=reg_pn or None, notes=notes
    )
    conn.execute("DELETE FROM pn_notes WHERE id = ?", (note_id,))
    if stored:
        path = pn_notes_dir(storage_root, note_id) / str(stored)
        if path.is_file():
            path.unlink()
    note_dir = storage_root / "pn_notes" / str(note_id)
    if note_dir.is_dir() and not any(note_dir.iterdir()):
        note_dir.rmdir()
    return True


def clear_statement_links_for_pn_note(
    conn: sqlite3.Connection,
    note_id: int,
    *,
    reg_pn: str | None = None,
    notes: str | None = None,
) -> int:
    """Svuota Reg PN / ref automatici sulle righe estratto (e ordine Shopify) collegate."""
    ensure_extended_schema(conn)
    nid = int(note_id)
    reg = (reg_pn or "").strip()
    note_text = notes
    if not reg or note_text is None:
        got = conn.execute(
            """
            SELECT TRIM(COALESCE(reg_pn, '')), COALESCE(notes, '')
            FROM pn_notes WHERE id = ?
            """,
            (nid,),
        ).fetchone()
        if got:
            if not reg:
                reg = str(got[0] or "").strip()
            if note_text is None:
                note_text = str(got[1] or "")
    cleared = 0
    refs = (f"PN:{nid}", f"YT:{nid}", f"PP:{nid}")
    report = f"Nota PN {reg}" if reg else None
    for table in STATEMENT_TABLES:
        if reg and report:
            cur = conn.execute(
                f"""
                UPDATE {table}
                SET reg_iva = NULL,
                    reconcile_ref = CASE
                      WHEN TRIM(COALESCE(reconcile_ref, '')) IN (?, ?, ?) THEN NULL
                      ELSE reconcile_ref
                    END,
                    report_note = CASE
                      WHEN TRIM(COALESCE(report_note, '')) = ? THEN NULL
                      ELSE report_note
                    END
                WHERE TRIM(COALESCE(reconcile_ref, '')) IN (?, ?, ?)
                   OR (
                     TRIM(COALESCE(reg_iva, '')) = ?
                     AND TRIM(COALESCE(report_note, '')) = ?
                   )
                """,
                (*refs, report, *refs, reg, report),
            )
        else:
            cur = conn.execute(
                f"""
                UPDATE {table}
                SET reg_iva = NULL,
                    reconcile_ref = NULL
                WHERE TRIM(COALESCE(reconcile_ref, '')) IN (?, ?, ?)
                """,
                refs,
            )
        cleared += int(cur.rowcount or 0)
    # Ordine Shopify collegato da corrispettivo senza incasso.
    oid_m = re.search(r"shopify:(\d+)", str(note_text or ""), re.IGNORECASE)
    if oid_m and reg:
        cur = conn.execute(
            """
            UPDATE shopify_orders
            SET reg_iva = NULL
            WHERE shopify_order_id = ?
              AND TRIM(COALESCE(reg_iva, '')) = ?
            """,
            (int(oid_m.group(1)), reg),
        )
        cleared += int(cur.rowcount or 0)
    return cleared


def save_pn_note_attachment(
    conn: sqlite3.Connection,
    note_id: int,
    storage_root: Path,
    upload: PnNoteUpload,
) -> None:
    ensure_extended_schema(conn)
    row = conn.execute(
        "SELECT attachment_stored_name FROM pn_notes WHERE id = ?", (note_id,)
    ).fetchone()
    if not row:
        raise ValueError("Nota non trovata.")
    name = (upload.original_name or "").strip()
    if not name:
        raise ValueError("Nome file mancante.")
    if len(upload.content) > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"File troppo grande (max 10 MB): {name}")
    dest_dir = pn_notes_dir(storage_root, note_id)
    if row[0]:
        old = dest_dir / str(row[0])
        if old.is_file():
            old.unlink()
    stored = f"{uuid.uuid4().hex}{Path(name).suffix.lower()}"
    (dest_dir / stored).write_bytes(upload.content)
    conn.execute(
        """
        UPDATE pn_notes SET
          attachment_original_name = ?,
          attachment_stored_name = ?,
          attachment_mime_type = ?,
          attachment_size_bytes = ?,
          updated_at = ?
        WHERE id = ?
        """,
        (
            name,
            stored,
            (upload.mime_type or "").strip() or None,
            len(upload.content),
            _now_iso(),
            note_id,
        ),
    )


def clear_pn_note_attachment(
    conn: sqlite3.Connection, note_id: int, storage_root: Path
) -> bool:
    ensure_extended_schema(conn)
    row = conn.execute(
        "SELECT attachment_stored_name FROM pn_notes WHERE id = ?", (note_id,)
    ).fetchone()
    if not row or not row[0]:
        return False
    path = pn_notes_dir(storage_root, note_id) / str(row[0])
    if path.is_file():
        path.unlink()
    conn.execute(
        """
        UPDATE pn_notes SET
          attachment_original_name = NULL,
          attachment_stored_name = NULL,
          attachment_mime_type = NULL,
          attachment_size_bytes = NULL,
          updated_at = ?
        WHERE id = ?
        """,
        (_now_iso(), note_id),
    )
    return True


def get_pn_note(conn: sqlite3.Connection, note_id: int) -> dict[str, Any] | None:
    ensure_extended_schema(conn)
    cur = conn.execute("SELECT * FROM pn_notes WHERE id = ?", (note_id,))
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description] if cur.description else []
    return dict(zip(cols, row, strict=True))


def pn_note_attachment_path(storage_root: Path, row: dict[str, Any]) -> Path | None:
    stored = row.get("attachment_stored_name")
    if not stored:
        return None
    return pn_notes_dir(storage_root, int(row["id"])) / str(stored)


def pn_note_ids_by_reg(
    conn: sqlite3.Connection,
    reg_values: list[str] | tuple[str, ...],
    *,
    preferred_year: int | None = None,
) -> dict[str, int]:
    """Mappa reg_pn → id nota.

    Priorità: stesso anno (se ``preferred_year``), poi da fare, data più recente.
    Il progressivo riparte da 1 ogni anno, quindi lo stesso numero può esistere
    su anni diversi: in quel caso si preferisce l'anno indicato.
    """
    ensure_extended_schema(conn)
    regs = sorted({str(v).strip() for v in reg_values if str(v or "").strip()})
    if not regs:
        return {}
    placeholders = ",".join("?" * len(regs))
    year_pref = f"{int(preferred_year):04d}" if preferred_year is not None else None
    rows = conn.execute(
        f"""
        SELECT id, TRIM(reg_pn) AS reg_pn, substr(note_date, 1, 4) AS y
        FROM pn_notes
        WHERE TRIM(COALESCE(reg_pn, '')) IN ({placeholders})
        ORDER BY resolved ASC, note_date DESC, id DESC
        """,
        regs,
    ).fetchall()
    out: dict[str, int] = {}
    if year_pref:
        for note_id, reg, y in rows:
            key = str(reg or "").strip()
            if key and key not in out and str(y or "") == year_pref:
                out[key] = int(note_id)
    for note_id, reg, _y in rows:
        key = str(reg or "").strip()
        if key and key not in out:
            out[key] = int(note_id)
    return out


def sync_pn_note_reg_from_statement_reg(
    conn: sqlite3.Connection,
    *,
    note_id: int | None = None,
    old_reg: str | None = None,
    new_reg: str | None = None,
) -> bool:
    """Allinea ``reg_pn`` sulla nota PN quando cambia ``reg_iva`` su banca/carta/PayPal."""
    new_norm = (new_reg or "").strip() or None
    old_norm = (old_reg or "").strip()
    if old_norm == (new_norm or ""):
        return False
    target: int | None = None
    if note_id is not None:
        if conn.execute("SELECT 1 FROM pn_notes WHERE id = ?", (note_id,)).fetchone():
            target = int(note_id)
    if target is None and old_norm:
        target = pn_note_ids_by_reg(conn, [old_norm]).get(old_norm)
    if target is None:
        return False
    mark_resolved = (
        bool(new_norm)
        and reg_pn_is_anomaly(old_norm)
        and not reg_pn_is_anomaly(new_norm)
    )
    return update_pn_note(
        conn,
        target,
        reg_pn=new_norm or "",
        resolved=True if mark_resolved else None,
    )


def ensure_pn_note_for_anomaly_reg(
    conn: sqlite3.Connection,
    *,
    reg_pn: str,
    note_date: str,
    statement_source: str,
    amount: float | None = None,
) -> int | None:
    """Crea nota PN aperta se il reg PN è alfanumerico/anomalo e non esiste già."""
    reg = (reg_pn or "").strip()
    if not reg or not reg_pn_is_anomaly(reg):
        return None
    existing = pn_note_ids_by_reg(conn, [reg]).get(reg)
    if existing is not None:
        return existing
    return create_pn_note(
        conn,
        note_date=note_date,
        amount=amount,
        statement_source=statement_source,
        reg_pn=reg,
    )


STATEMENT_TABLES: dict[str, str] = {
    "bank_transactions": STATEMENT_BANK,
    "paypal_transactions": STATEMENT_PAYPAL,
    "credit_card_transactions": STATEMENT_CARD,
}

STATEMENT_BROWSE_PATH: dict[str, str] = {
    STATEMENT_BANK: "/browse/bank_transactions",
    STATEMENT_PAYPAL: "/browse/paypal_transactions",
    STATEMENT_CARD: "/browse/credit_card_transactions",
}

_STATEMENT_DATE_EXPR: dict[str, str] = {
    "bank_transactions": (
        "COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(value_date), ''))"
    ),
    "paypal_transactions": (
        "COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(value_date), ''))"
    ),
    "credit_card_transactions": (
        "COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(operation_date), ''))"
    ),
}


def _reg_match_keys(value: object) -> set[str]:
    s = str(value or "").strip()
    if not s:
        return set()
    keys = {s}
    plain = plain_regiva_number(s)
    if plain:
        keys.add(plain)
    return keys


def _pick_statement_tx(
    candidates: list[tuple[str, int, str]],
    *,
    statement_source: str | None = None,
    note_date: str | None = None,
) -> tuple[str, int, str] | None:
    if not candidates:
        return None
    src_pref = _normalize_source(statement_source)
    pool = candidates
    if src_pref:
        filtered = [c for c in candidates if c[0] == src_pref]
        if filtered:
            pool = filtered
    if len(pool) == 1:
        return pool[0]
    nd = str(note_date or "").strip()[:10]
    if nd:
        try:
            note_d = date.fromisoformat(nd)
        except ValueError:
            note_d = None
        if note_d is not None:
            def _dist(entry: tuple[str, int, str]) -> int:
                bd = entry[2]
                if not bd:
                    return 99999
                try:
                    return abs((date.fromisoformat(bd) - note_d).days)
                except ValueError:
                    return 99999

            return min(pool, key=_dist)
    return max(pool, key=lambda c: c[2] or "")


def _load_reg_tx_index(
    conn: sqlite3.Connection,
) -> dict[str, list[tuple[str, int, str]]]:
    index: dict[str, list[tuple[str, int, str]]] = {}
    for table, source in STATEMENT_TABLES.items():
        date_expr = _STATEMENT_DATE_EXPR[table]
        cur = conn.execute(
            f"""
            SELECT id, TRIM(COALESCE(reg_iva, '')) AS reg, {date_expr}
            FROM {table}
            WHERE TRIM(COALESCE(reg_iva, '')) != ''
            """
        )
        for tx_id, reg, booking_date in cur.fetchall():
            bdate = str(booking_date or "").strip()[:10]
            entry = (source, int(tx_id), bdate)
            for key in _reg_match_keys(reg):
                index.setdefault(key, []).append(entry)
    return index


def statement_browse_url_for_tx(
    source: str,
    tx_id: int,
    *,
    note_date: str | None = None,
) -> str:
    qs: dict[str, str] = {"apply_filter": "1", "nocookie": "1"}
    wm = str(note_date or "").strip()[:7]
    if len(wm) == 7 and wm[4] == "-":
        bounds = _month_bounds(wm)
        if bounds:
            qs["from_date"], qs["to_date"] = bounds
    if source == STATEMENT_BANK:
        qs["bank_id"] = str(tx_id)
    else:
        qs["resume_id"] = str(tx_id)
    path = STATEMENT_BROWSE_PATH.get(source, STATEMENT_BROWSE_PATH[STATEMENT_BANK])
    return path + "?" + urlencode(qs)


def _iso_to_it_date(iso: object) -> str:
    s = str(iso or "").strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s


def _amount_display_eur(amount: float | None) -> str:
    if amount is None:
        return ""
    return f"{amount:.2f}".replace(".", ",") + " €"


def search_statement_rows_by_reg(
    conn: sqlite3.Connection,
    reg: str,
) -> list[dict[str, Any]]:
    """
    Movimenti banca/carta/PayPal con reg PN corrispondente (ricerca globale).

    Match flessibile: ``186`` trova anche ``P186``/``T186`` e viceversa
    (prefisso canale ignorato). Ogni risultato include il link «riprendi» che
    apre l'estratto sul mese giusto con la riga evidenziata.
    """
    ensure_extended_schema(conn)
    keys = _reg_match_keys(reg)
    if not keys:
        return []
    out: list[dict[str, Any]] = []
    for table, source in STATEMENT_TABLES.items():
        date_expr = _STATEMENT_DATE_EXPR[table]
        amount_cols = (
            "credit, debit, amount_eur"
            if table == "credit_card_transactions"
            else "credit, debit, NULL"
        )
        cur = conn.execute(
            f"""
            SELECT id, TRIM(COALESCE(reg_iva, '')) AS reg,
                   {date_expr} AS bdate,
                   COALESCE(description, ''), {amount_cols}
            FROM {table}
            WHERE TRIM(COALESCE(reg_iva, '')) != ''
            """
        )
        for row in cur.fetchall():
            reg_val = str(row[1] or "").strip()
            if not (keys & _reg_match_keys(reg_val)):
                continue
            tx_id = int(row[0])
            bdate = str(row[2] or "").strip()[:10]
            desc = re.sub(r"\s+", " ", str(row[3] or "").strip())
            if len(desc) > 90:
                desc = desc[:89].rstrip() + "…"
            amount = _amount_from_credit_debit(row[4], row[5], fallback=row[6])
            out.append(
                {
                    "source": source,
                    "source_label": STATEMENT_LABELS[source],
                    "tx_id": tx_id,
                    "reg": reg_val,
                    "date": bdate,
                    "date_it": _iso_to_it_date(bdate),
                    "amount": amount,
                    "amount_display": _amount_display_eur(amount),
                    "description": desc,
                    "url": statement_browse_url_for_tx(
                        source, tx_id, note_date=bdate or None
                    ),
                }
            )
    out.sort(key=lambda r: (r["date"] or "", r["source"], r["tx_id"]))
    return out


def enrich_pn_notes_with_statement_links(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
) -> None:
    """Aggiunge statement_link / statement_link_label alle note PN (in-place)."""
    if not rows:
        return
    index = _load_reg_tx_index(conn)
    for row in rows:
        row["statement_link"] = ""
        row["statement_link_label"] = ""
        reg = str(row.get("reg_pn") or "").strip()
        if not reg:
            continue
        candidates: list[tuple[str, int, str]] = []
        seen: set[tuple[str, int]] = set()
        for key in _reg_match_keys(reg):
            for entry in index.get(key, ()):
                ident = (entry[0], entry[1])
                if ident in seen:
                    continue
                seen.add(ident)
                candidates.append(entry)
        best = _pick_statement_tx(
            candidates,
            statement_source=row.get("statement_source"),
            note_date=row.get("note_date"),
        )
        if not best:
            continue
        source, tx_id, _bdate = best
        nd = str(row.get("note_date") or "").strip()[:10] or None
        row["statement_link"] = statement_browse_url_for_tx(
            source,
            tx_id,
            note_date=nd,
        )
        row["statement_link_label"] = f"{STATEMENT_LABELS[source]} #{tx_id}"


def _amount_from_credit_debit(
    credit: object,
    debit: object,
    *,
    fallback: object = None,
) -> float | None:
    try:
        c = float(credit or 0)
        d = float(debit or 0)
    except (TypeError, ValueError):
        c = d = 0.0
    if c > 0:
        return c
    if d > 0:
        return d
    if fallback is not None:
        try:
            fb = abs(float(fallback))
        except (TypeError, ValueError):
            return None
        return fb if fb > 0 else None
    return None


def statement_context_for_pn_note(
    conn: sqlite3.Connection,
    *,
    table: str,
    tx_id: int,
) -> tuple[str, float | None, str] | None:
    """Data, importo e fonte estratto (B/C/P) da riga banca, PayPal o carta."""
    source = STATEMENT_TABLES.get(table)
    if not source:
        return None
    if table == "bank_transactions":
        row = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(value_date), '')),
                   credit, debit
            FROM bank_transactions WHERE id = ?
            """,
            (tx_id,),
        ).fetchone()
        if not row or not row[0]:
            return None
        return (
            str(row[0]).strip()[:10],
            _amount_from_credit_debit(row[1], row[2]),
            source,
        )
    if table == "paypal_transactions":
        row = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(value_date), '')),
                   credit, debit
            FROM paypal_transactions WHERE id = ?
            """,
            (tx_id,),
        ).fetchone()
        if not row or not row[0]:
            return None
        return (
            str(row[0]).strip()[:10],
            _amount_from_credit_debit(row[1], row[2]),
            source,
        )
    if table == "credit_card_transactions":
        row = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(operation_date), '')),
                   credit, debit, amount_eur
            FROM credit_card_transactions WHERE id = ?
            """,
            (tx_id,),
        ).fetchone()
        if not row or not row[0]:
            return None
        return (
            str(row[0]).strip()[:10],
            _amount_from_credit_debit(row[1], row[2], fallback=row[3]),
            source,
        )
    return None


def ensure_pn_note_for_anomaly_statement_reg(
    conn: sqlite3.Connection,
    *,
    table: str,
    tx_id: int,
    reg_pn: str,
) -> int | None:
    """Crea nota PN da reg anomalo su banca / PayPal / carta con data e importo della riga."""
    ctx = statement_context_for_pn_note(conn, table=table, tx_id=tx_id)
    if ctx is None:
        return None
    note_date, amount, source = ctx
    return ensure_pn_note_for_anomaly_reg(
        conn,
        reg_pn=reg_pn,
        note_date=note_date,
        statement_source=source,
        amount=amount,
    )


def list_pn_notes(
    conn: sqlite3.Connection,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    resolved: str | None = None,
    query: str = "",
) -> list[dict[str, Any]]:
    ensure_extended_schema(conn)
    where: list[str] = []
    params: list[object] = []
    if from_date and from_date.strip():
        where.append("note_date >= ?")
        params.append(from_date.strip()[:10])
    if to_date and to_date.strip():
        where.append("note_date <= ?")
        params.append(to_date.strip()[:10])
    if resolved == "open":
        where.append("resolved = 0")
    elif resolved == "done":
        where.append("resolved = 1")
    if query.strip():
        q = f"%{query.strip()}%"
        where.append(
            """(
              COALESCE(reg_pn, '') LIKE ? OR
              COALESCE(notes, '') LIKE ? OR
              COALESCE(statement_source, '') LIKE ? OR
              COALESCE(attachment_original_name, '') LIKE ?
            )"""
        )
        params.extend([q, q, q, q])
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    cur = conn.execute(
        f"""
        SELECT *
        FROM pn_notes
        {wsql}
        ORDER BY resolved ASC, note_date DESC, id DESC
        """,
        params,
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def parse_amount_field(value: str | None) -> tuple[float | None, bool]:
    s = (value or "").strip()
    if not s:
        return None, True
    amt = _parse_amount(s)
    if amt is None:
        raise ValueError(f"Importo non valido: {s}")
    return amt, True


# Slug URL ↔ tabella / codice estratto (B|P|C).
STATEMENT_SOURCE_SLUGS: dict[str, str] = {
    "bank": STATEMENT_BANK,
    "paypal": STATEMENT_PAYPAL,
    "card": STATEMENT_CARD,
}
STATEMENT_SLUG_BY_CODE: dict[str, str] = {
    v: k for k, v in STATEMENT_SOURCE_SLUGS.items()
}
STATEMENT_TABLE_BY_SLUG: dict[str, str] = {
    "bank": "bank_transactions",
    "paypal": "paypal_transactions",
    "card": "credit_card_transactions",
}


def normalize_statement_slug(value: object) -> str | None:
    raw = str(value or "").strip().lower()
    if raw in STATEMENT_TABLE_BY_SLUG:
        return raw
    code = _normalize_source(raw)
    if code and code in STATEMENT_SLUG_BY_CODE:
        return STATEMENT_SLUG_BY_CODE[code]
    return None


def statement_row_amount(
    *,
    credit: object = None,
    debit: object = None,
    amount_eur: object = None,
) -> float | None:
    for val in (credit, debit, amount_eur):
        if val is None:
            continue
        try:
            return abs(float(val))
        except (TypeError, ValueError):
            continue
    return None


def shopify_order_marker(shopify_order_id: int, order_label: str) -> str:
    lbl = (order_label or "").strip() or f"#{int(shopify_order_id)}"
    return f"[corrispettivo senza incasso · shopify:{int(shopify_order_id)} · {lbl}]"


_SHOPIFY_ORDER_MARKER_RE = re.compile(
    r"\[corrispettivo senza incasso · shopify:\d+[^\]]*\]",
    re.IGNORECASE,
)


def strip_shopify_order_marker(notes: str | None) -> str:
    """Rimuove il marker ordine dalle note (per edit in modale / aggiornamento)."""
    text = (notes or "").strip()
    if not text:
        return ""
    cleaned = _SHOPIFY_ORDER_MARKER_RE.sub("", text)
    return "\n".join(line for line in cleaned.splitlines() if line.strip()).strip()


def notes_with_shopify_order_marker(
    notes: str | None, shopify_order_id: int, order_label: str
) -> str:
    marker = shopify_order_marker(shopify_order_id, order_label)
    user_notes = strip_shopify_order_marker(notes)
    return f"{user_notes}\n{marker}".strip() if user_notes else marker


def create_pn_note_from_statement(
    conn: sqlite3.Connection,
    source_slug: str,
    row_id: int,
    *,
    note_date: str | None = None,
    amount: float | None = None,
    amount_set: bool = False,
    reg_pn: str | None = None,
    notes: str | None = None,
    next_year_flag: bool = False,
) -> tuple[int, str, bool]:
    """Crea o aggiorna una nota PN da un movimento di estratto.

    Returns:
        ``(note_id, progressive, created)`` — ``created`` è False se aggiornata.
    """
    ensure_extended_schema(conn)
    slug = normalize_statement_slug(source_slug)
    if not slug:
        raise ValueError(f"Estratto non valido: {source_slug}")
    table = STATEMENT_TABLE_BY_SLUG[slug]
    source_code = STATEMENT_SOURCE_SLUGS[slug]
    date_expr = _STATEMENT_DATE_EXPR[table]
    row = conn.execute(
        f"""
        SELECT id, {date_expr} AS note_date,
               credit, debit,
               TRIM(COALESCE(reg_iva, '')) AS reg_iva,
               TRIM(COALESCE(description, '')) AS description
               {", amount_eur" if table == "credit_card_transactions" else ""}
        FROM {table}
        WHERE id = ?
        """,
        (int(row_id),),
    ).fetchone()
    if not row:
        raise ValueError("Movimento non trovato.")
    # bank/paypal: id, date, credit, debit, reg, desc
    # card: + amount_eur at end
    existing_reg = str(row[4] or "").strip()
    pref_year: int | None = None
    yraw = str(row[1] or "").strip()[:4]
    if yraw.isdigit():
        pref_year = int(yraw)
    linked: int | None = None
    if existing_reg:
        linked = pn_note_ids_by_reg(
            conn, [existing_reg], preferred_year=pref_year
        ).get(existing_reg)
    bdate = _normalize_date(note_date) or _normalize_date(str(row[1] or ""))
    if not bdate:
        raise ValueError("Data obbligatoria.")
    if amount_set:
        amt = amount
    else:
        amount_eur = row[6] if table == "credit_card_transactions" and len(row) > 6 else None
        amt = statement_row_amount(
            credit=row[2], debit=row[3], amount_eur=amount_eur
        )
    # None = campo assente (non toccare Reg); "" = esplicito vuoto → riassegna.
    reg_field_set = reg_pn is not None
    form_reg = (reg_pn or "").strip() or None if reg_field_set else None
    created = True
    if linked:
        created = False
        note_id = int(linked)
        prev = get_pn_note(conn, note_id) or {}
        old_reg = str(prev.get("reg_pn") or existing_reg or "").strip() or None
        if not reg_field_set:
            use_reg = old_reg
        elif form_reg:
            use_reg = form_reg
        else:
            # In modifica: Reg PN vuoto → riassegna progressivo (es. carla → 56).
            use_reg = resolve_reg_pn_from_form(
                conn,
                note_date=bdate,
                reg_pn="",
                reassign_if_empty=True,
                exclude_note_id=note_id,
            )
        update_pn_note(
            conn,
            note_id,
            note_date=bdate,
            amount=amt,
            amount_set=True,
            statement_source=source_code,
            source_set=True,
            reg_pn=use_reg or "",
            notes=notes if notes is not None else "",
            next_year_flag=next_year_flag,
        )
        progressive = str(use_reg or "").strip() or str(note_id)
        if reg_field_set and (old_reg or "") != progressive:
            propagate_pn_note_reg_to_links(
                conn, note_id, old_reg=old_reg, new_reg=progressive
            )
            conn.execute(
                f"""
                UPDATE {table}
                SET reg_iva = ?,
                    reconcile_ref = COALESCE(NULLIF(TRIM(reconcile_ref), ''), ?),
                    report_note = ?
                WHERE id = ?
                """,
                (
                    progressive,
                    f"PN:{note_id}",
                    f"Nota PN {progressive}",
                    int(row_id),
                ),
            )
        else:
            conn.execute(
                f"""
                UPDATE {table}
                SET reconcile_ref = COALESCE(NULLIF(TRIM(reconcile_ref), ''), ?),
                    report_note = COALESCE(NULLIF(TRIM(report_note), ''), ?)
                WHERE id = ?
                """,
                (f"PN:{note_id}", f"Nota PN {progressive}", int(row_id)),
            )
        return note_id, progressive, created

    use_reg = form_reg or (existing_reg or None)
    note_id = create_pn_note(
        conn,
        note_date=bdate,
        amount=amt,
        statement_source=source_code,
        reg_pn=use_reg,
        notes=notes,
        next_year_flag=next_year_flag,
        auto_reg_pn=not bool(use_reg),
    )
    stored = get_pn_note(conn, note_id) or {}
    progressive = str(stored.get("reg_pn") or "").strip() or str(note_id)
    if existing_reg and not form_reg:
        # Prima creazione: reg riga già valorizzato e non cambiato dal form.
        conn.execute(
            f"""
            UPDATE {table}
            SET reconcile_ref = COALESCE(NULLIF(TRIM(reconcile_ref), ''), ?),
                report_note = COALESCE(NULLIF(TRIM(report_note), ''), ?)
            WHERE id = ?
            """,
            (f"PN:{note_id}", f"Nota PN {progressive}", int(row_id)),
        )
    else:
        conn.execute(
            f"""
            UPDATE {table}
            SET reg_iva = ?,
                reconcile_ref = COALESCE(NULLIF(TRIM(reconcile_ref), ''), ?),
                report_note = COALESCE(NULLIF(TRIM(report_note), ''), ?)
            WHERE id = ?
            """,
            (
                progressive,
                f"PN:{note_id}",
                f"Nota PN {progressive}",
                int(row_id),
            ),
        )
    return note_id, progressive, created


def create_pn_note_from_bank(
    conn: sqlite3.Connection,
    bank_id: int,
    *,
    note_date: str | None = None,
    amount: float | None = None,
    amount_set: bool = False,
    reg_pn: str | None = None,
    notes: str | None = None,
    next_year_flag: bool = False,
) -> tuple[int, str, bool]:
    """Compat: crea/aggiorna nota PN da movimento banca."""
    return create_pn_note_from_statement(
        conn,
        "bank",
        bank_id,
        note_date=note_date,
        amount=amount,
        amount_set=amount_set,
        reg_pn=reg_pn,
        notes=notes,
        next_year_flag=next_year_flag,
    )


def create_pn_note_from_shopify_order(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    *,
    note_date: str | None = None,
    amount: float | None = None,
    amount_set: bool = False,
    reg_pn: str | None = None,
    notes: str | None = None,
    next_year_flag: bool = False,
) -> tuple[int, str, bool]:
    """Crea o aggiorna nota PN da un ordine Shopify (corrispettivo senza incasso).

    Scrive il progressivo su ``shopify_orders.reg_iva`` e lascia un marker
    nelle note per scollegare in cancellazione.
    """
    ensure_extended_schema(conn)
    from tiktok_shopify_reconcile.database import ensure_shopify_table
    from tiktok_shopify_reconcile.receipt_regiva import order_date_sql_expr

    ensure_shopify_table(conn)
    oid = int(shopify_order_id)
    date_expr = order_date_sql_expr()
    row = conn.execute(
        f"""
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS order_label,
               total_sales,
               TRIM(COALESCE(reg_iva, '')) AS reg_iva,
               substr({date_expr}, 1, 10) AS order_date
        FROM shopify_orders
        WHERE shopify_order_id = ?
        """,
        (oid,),
    ).fetchone()
    if not row:
        raise ValueError("Ordine Shopify non trovato.")
    label = str(row[1] or f"#{oid}")
    existing_reg = str(row[3] or "").strip()
    order_date = str(row[4] or "").strip()[:10]
    pref_year: int | None = None
    yraw = (note_date or order_date or "")[:4]
    if yraw.isdigit():
        pref_year = int(yraw)
    linked: int | None = None
    if existing_reg:
        linked = pn_note_ids_by_reg(
            conn, [existing_reg], preferred_year=pref_year
        ).get(existing_reg)
    bdate = _normalize_date(note_date) or _normalize_date(order_date)
    if not bdate:
        raise ValueError("Data obbligatoria.")
    if amount_set:
        amt = amount
    else:
        try:
            amt = float(row[2]) if row[2] is not None else None
        except (TypeError, ValueError):
            amt = None
    reg_field_set = reg_pn is not None
    form_reg = (reg_pn or "").strip() or None if reg_field_set else None
    full_notes = notes_with_shopify_order_marker(notes, oid, label)
    created = True
    if linked:
        created = False
        note_id = int(linked)
        prev = get_pn_note(conn, note_id) or {}
        old_reg = str(prev.get("reg_pn") or existing_reg or "").strip() or None
        if not reg_field_set:
            use_reg = old_reg
        elif form_reg:
            use_reg = form_reg
        else:
            use_reg = resolve_reg_pn_from_form(
                conn,
                note_date=bdate,
                reg_pn="",
                reassign_if_empty=True,
                exclude_note_id=note_id,
            )
        update_pn_note(
            conn,
            note_id,
            note_date=bdate,
            amount=amt,
            amount_set=True,
            reg_pn=use_reg or "",
            notes=full_notes,
            next_year_flag=next_year_flag,
        )
        progressive = str(use_reg or "").strip() or str(note_id)
        if reg_field_set and (old_reg or "") != progressive:
            propagate_pn_note_reg_to_links(
                conn, note_id, old_reg=old_reg, new_reg=progressive
            )
            conn.execute(
                "UPDATE shopify_orders SET reg_iva = ? WHERE shopify_order_id = ?",
                (progressive, oid),
            )
        elif not existing_reg:
            conn.execute(
                "UPDATE shopify_orders SET reg_iva = ? WHERE shopify_order_id = ?",
                (progressive, oid),
            )
        return note_id, progressive, created

    use_reg = form_reg or (existing_reg or None)
    note_id = create_pn_note(
        conn,
        note_date=bdate,
        amount=amt,
        statement_source=None,
        reg_pn=use_reg,
        notes=full_notes,
        next_year_flag=next_year_flag,
        auto_reg_pn=not bool(use_reg),
    )
    stored = get_pn_note(conn, note_id) or {}
    progressive = str(stored.get("reg_pn") or "").strip() or str(note_id)
    if not existing_reg or form_reg:
        conn.execute(
            "UPDATE shopify_orders SET reg_iva = ? WHERE shopify_order_id = ?",
            (progressive, oid),
        )
    return note_id, progressive, created
