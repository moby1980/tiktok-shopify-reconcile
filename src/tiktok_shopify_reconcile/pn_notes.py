"""Prime note PN: promemoria contabili con allegato e riferimento estratto conto."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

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


def create_pn_note(
    conn: sqlite3.Connection,
    *,
    note_date: str,
    amount: float | None = None,
    statement_source: str | None = None,
    reg_pn: str | None = None,
    notes: str | None = None,
) -> int:
    ensure_extended_schema(conn)
    nd = _normalize_date(note_date)
    if not nd:
        raise ValueError("Data obbligatoria.")
    src = _normalize_source(statement_source)
    now = _now_iso()
    cur = conn.execute(
        """
        INSERT INTO pn_notes (
          note_date, amount, statement_source, reg_pn, notes,
          resolved, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
        """,
        (
            nd,
            amount,
            src,
            (reg_pn or "").strip() or None,
            (notes or "").strip() or None,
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
        "SELECT attachment_stored_name FROM pn_notes WHERE id = ?", (note_id,)
    ).fetchone()
    if not row:
        return False
    stored = row[0]
    conn.execute("DELETE FROM pn_notes WHERE id = ?", (note_id,))
    if stored:
        path = pn_notes_dir(storage_root, note_id) / str(stored)
        if path.is_file():
            path.unlink()
    note_dir = storage_root / "pn_notes" / str(note_id)
    if note_dir.is_dir() and not any(note_dir.iterdir()):
        note_dir.rmdir()
    return True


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
) -> dict[str, int]:
    """Mappa reg_pn → id nota (priorità: da fare, data più recente)."""
    ensure_extended_schema(conn)
    regs = sorted({str(v).strip() for v in reg_values if str(v or "").strip()})
    if not regs:
        return {}
    placeholders = ",".join("?" * len(regs))
    rows = conn.execute(
        f"""
        SELECT id, TRIM(reg_pn) AS reg_pn
        FROM pn_notes
        WHERE TRIM(COALESCE(reg_pn, '')) IN ({placeholders})
        ORDER BY resolved ASC, note_date DESC, id DESC
        """,
        regs,
    ).fetchall()
    out: dict[str, int] = {}
    for note_id, reg in rows:
        key = str(reg or "").strip()
        if key and key not in out:
            out[key] = int(note_id)
    return out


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
