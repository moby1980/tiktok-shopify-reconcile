"""Import ricevute REGIVA da PDF archivio (es. cartella FAT 2025)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_RE_RICEVUTA = re.compile(r"Ricevuta\s*:\s*(\d+)", re.IGNORECASE)
_RE_ORDINE = re.compile(
    r"Ordine\s+(?:(?:GB|GoodBarber)\s+)?(#[0-9]+|VS-\d+)",
    re.IGNORECASE,
)
_RE_DATA = re.compile(r"Data\s*:\s*(\d{2}/\d{2}/\d{4})", re.IGNORECASE)
_RE_RICEVUTA_A = re.compile(r"NIXXIS S\.r\.l\s+(.+)", re.IGNORECASE)


@dataclass
class ParsedReceiptArchive:
    regiva_number: int
    order_label: str
    receipt_date: str | None = None
    source_filename: str = ""
    payment_channel: str = ""
    payment_prefix: str = ""


@dataclass
class ReceiptArchiveImportSummary:
    scanned: int = 0
    parsed: int = 0
    inserted: int = 0
    updated: int = 0
    skipped_no_order: int = 0
    skipped_unreadable: int = 0
    shopify_linked: int = 0
    receipts_synced: int = 0
    bank_rows_updated: int = 0
    errors: list[str] = field(default_factory=list)


def _extract_pdf_text(path: Path) -> str:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        parts: list[str] = []
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
        return "\n".join(parts)


def parse_payment_channel_from_receipt_text(text: str) -> str:
    """Canale incasso da riga «Ricevuta a:» (es. TIK TOK, PAYPAL x CLIENTE PRIVATO)."""
    m = _RE_RICEVUTA_A.search(text)
    if not m:
        return ""
    return m.group(1).strip().split("\n", 1)[0].strip()


def payment_channel_to_prefix(channel: str) -> str:
    """Mappa canale ricevuta → prefisso reg PN (T/P/B/K/S/C)."""
    low = " ".join(str(channel or "").lower().split())
    if "tik tok" in low or low == "tiktok":
        return "T"
    if "paypal" in low:
        return "P"
    if "klarna" in low:
        return "K"
    if "shoppay" in low or "shop pay" in low:
        return "S"
    if "conto corrente" in low:
        return "B"
    if "contanti" in low:
        return "C"
    return ""


def format_regiva_pn(prefix: object, regiva_number: object) -> str:
    p = str(prefix or "").strip().upper()
    n = str(regiva_number).strip()
    if not n:
        return ""
    return f"{p}{n}" if p else n


def _index_info_dict(
    *,
    regiva_year: int,
    regiva_number: int,
    order_label: str,
    shopify_order_id: object = None,
    payment_prefix: object = None,
) -> dict[str, object]:
    prefix = str(payment_prefix or "").strip().upper()
    return {
        "regiva_year": int(regiva_year),
        "regiva_number": int(regiva_number),
        "order_label": str(order_label or ""),
        "shopify_order_id": int(shopify_order_id) if shopify_order_id is not None else None,
        "payment_prefix": prefix,
    }


def parse_receipt_archive_text(
    text: str,
    *,
    filename: str = "",
) -> ParsedReceiptArchive | None:
    if not text.strip():
        return None
    reg_m = _RE_RICEVUTA.search(text)
    ord_m = _RE_ORDINE.search(text)
    regiva_number: int | None = None
    if reg_m:
        regiva_number = int(reg_m.group(1))
    elif filename:
        stem = Path(filename).stem
        if stem.isdigit():
            regiva_number = int(stem)
    if regiva_number is None:
        return None
    if not ord_m:
        return None
    order_label = ord_m.group(1).strip()
    date_m = _RE_DATA.search(text)
    receipt_date: str | None = None
    if date_m:
        d, m, y = date_m.group(1).split("/")
        receipt_date = f"{y}-{m}-{d}"
    payment_channel = parse_payment_channel_from_receipt_text(text)
    payment_prefix = payment_channel_to_prefix(payment_channel)
    return ParsedReceiptArchive(
        regiva_number=regiva_number,
        order_label=order_label,
        receipt_date=receipt_date,
        source_filename=filename or "",
        payment_channel=payment_channel,
        payment_prefix=payment_prefix,
    )


def parse_receipt_archive_pdf(path: Path) -> ParsedReceiptArchive | None:
    """Estrae numero ricevuta REGIVA e etichetta ordine (#NNNN o VS-NNNN) dal PDF."""
    try:
        text = _extract_pdf_text(path)
    except Exception:
        return None
    return parse_receipt_archive_text(text, filename=path.name)


def resolve_shopify_order_id(conn: sqlite3.Connection, order_label: str) -> int | None:
    label = order_label.strip()
    if not label:
        return None
    candidates = [label]
    if label.startswith("#"):
        candidates.append(label[1:])
    else:
        candidates.append(f"#{label}")
    for cand in candidates:
        row = conn.execute(
            """
            SELECT shopify_order_id FROM shopify_orders
            WHERE TRIM(COALESCE(order_name, '')) = ?
               OR TRIM(COALESCE(order_label, '')) = ?
            LIMIT 1
            """,
            (cand, cand),
        ).fetchone()
        if row and row[0] is not None:
            try:
                return int(row[0])
            except (TypeError, ValueError):
                continue
    return None


def upsert_receipt_regiva_index(
    conn: sqlite3.Connection,
    *,
    regiva_year: int,
    parsed: ParsedReceiptArchive,
    shopify_order_id: int | None,
    imported_at: str,
) -> str:
    """Inserisce/aggiorna indice. Restituisce ``inserted`` | ``updated``."""
    existing = conn.execute(
        """
        SELECT id FROM receipt_regiva_index
        WHERE regiva_year = ? AND regiva_number = ?
        """,
        (regiva_year, parsed.regiva_number),
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE receipt_regiva_index
            SET order_label = ?, shopify_order_id = ?, receipt_date = ?,
                source_filename = ?, payment_channel = ?, payment_prefix = ?,
                imported_at = ?
            WHERE id = ?
            """,
            (
                parsed.order_label,
                shopify_order_id,
                parsed.receipt_date,
                parsed.source_filename,
                parsed.payment_channel or None,
                parsed.payment_prefix or None,
                imported_at,
                existing[0],
            ),
        )
        return "updated"
    conn.execute(
        """
        INSERT INTO receipt_regiva_index (
          regiva_year, regiva_number, order_label, shopify_order_id,
          receipt_date, source_filename, payment_channel, payment_prefix,
          imported_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            regiva_year,
            parsed.regiva_number,
            parsed.order_label,
            shopify_order_id,
            parsed.receipt_date,
            parsed.source_filename,
            parsed.payment_channel or None,
            parsed.payment_prefix or None,
            imported_at,
        ),
    )
    return "inserted"


def sync_receipts_from_index(
    conn: sqlite3.Connection,
    *,
    regiva_year: int,
    shopify_order_id: int,
    regiva_number: int,
    order_label: str,
    imported_at: str,
) -> bool:
    """Allinea tabella ``receipts`` se l'ordine esiste e manca o ha numero diverso."""
    row = conn.execute(
        "SELECT id, regiva_number FROM receipts WHERE shopify_order_id = ?",
        (shopify_order_id,),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO receipts (
              shopify_order_id, order_name, regiva_year, regiva_number,
              created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (shopify_order_id, order_label, regiva_year, regiva_number, imported_at),
        )
        return True
    if int(row[1]) != regiva_number:
        conn.execute(
            """
            UPDATE receipts
            SET regiva_number = ?, regiva_year = ?, order_name = COALESCE(order_name, ?)
            WHERE id = ?
            """,
            (regiva_number, regiva_year, order_label, row[0]),
        )
        return True
    return False


def regiva_index_by_shopify_ids(
    conn: sqlite3.Connection,
    shopify_order_ids: list[int],
) -> dict[int, dict[str, object]]:
    if not shopify_order_ids:
        return {}
    placeholders = ",".join("?" * len(shopify_order_ids))
    rows = conn.execute(
        f"""
        SELECT shopify_order_id, regiva_year, regiva_number, order_label,
               COALESCE(payment_prefix, '')
        FROM receipt_regiva_index
        WHERE shopify_order_id IN ({placeholders})
        """,
        shopify_order_ids,
    ).fetchall()
    out: dict[int, dict[str, object]] = {}
    for sid, year, num, label, prefix in rows:
        if sid is None:
            continue
        try:
            oid = int(sid)
        except (TypeError, ValueError):
            continue
        out[oid] = _index_info_dict(
            regiva_year=int(year),
            regiva_number=int(num),
            order_label=str(label or ""),
            shopify_order_id=oid,
            payment_prefix=prefix,
        )
    return out


def shopify_order_ids_from_reconcile_ref(ref: object) -> list[int]:
    s = str(ref or "").strip()
    if not s:
        return []
    out: list[int] = []
    seen: set[int] = set()
    for part in s.split("|"):
        p = part.strip()
        if p.startswith("SH:") and p[3:].isdigit():
            oid = int(p[3:])
            if oid not in seen:
                seen.add(oid)
                out.append(oid)
    return out


def parse_order_labels_text(labels: object) -> list[str]:
    s = str(labels or "").strip()
    if not s:
        return []
    return [p.strip() for p in s.split("|") if p.strip()]


def is_shopify_order_label(label: str) -> bool:
    t = label.strip()
    return t.startswith("#") or t.upper().startswith("VS-")


def effective_order_labels(
    shopify_order_labels: object,
    order_label: object = None,
) -> list[str]:
    """Etichette ordine (#… / VS-…) escludendo numeri reg IVA già salvati per errore."""
    for source in (order_label, shopify_order_labels):
        parts = parse_order_labels_text(source)
        if parts and all(is_shopify_order_label(p) for p in parts):
            return parts
    parts = parse_order_labels_text(shopify_order_labels)
    orderish = [p for p in parts if is_shopify_order_label(p)]
    return orderish if orderish else parts


def order_labels_column_value(
    shopify_order_labels: object,
    order_label: object,
    resolved_order_label: str,
) -> str:
    """Mantiene in DB le etichette ordine, non i numeri reg IVA."""
    for source in (order_label, shopify_order_labels, resolved_order_label):
        parts = effective_order_labels(source, None)
        if parts and all(is_shopify_order_label(p) for p in parts):
            return "|".join(parts)
    return str(resolved_order_label or order_label or shopify_order_labels or "").strip()


def regiva_index_by_order_labels(
    conn: sqlite3.Connection,
    order_labels: list[str],
) -> dict[str, dict[str, object]]:
    labels = [lbl.strip() for lbl in order_labels if str(lbl or "").strip()]
    if not labels:
        return {}
    placeholders = ",".join("?" * len(labels))
    rows = conn.execute(
        f"""
        SELECT order_label, regiva_year, regiva_number, shopify_order_id,
               COALESCE(payment_prefix, '')
        FROM receipt_regiva_index
        WHERE TRIM(order_label) IN ({placeholders})
        """,
        labels,
    ).fetchall()
    out: dict[str, dict[str, object]] = {}
    for lbl, year, num, sid, prefix in rows:
        key = str(lbl or "").strip()
        if not key:
            continue
        out[key] = _index_info_dict(
            regiva_year=int(year),
            regiva_number=int(num),
            order_label=key,
            shopify_order_id=sid,
            payment_prefix=prefix,
        )
    return out


def _regiva_from_receipts_by_shopify_ids(
    conn: sqlite3.Connection,
    shopify_order_ids: list[int],
) -> dict[int, dict[str, object]]:
    if not shopify_order_ids:
        return {}
    placeholders = ",".join("?" * len(shopify_order_ids))
    rows = conn.execute(
        f"""
        SELECT r.shopify_order_id, r.regiva_year, r.regiva_number,
               COALESCE(r.order_name, s.order_label, s.order_name) AS lbl
        FROM receipts r
        LEFT JOIN shopify_orders s ON s.shopify_order_id = r.shopify_order_id
        WHERE r.shopify_order_id IN ({placeholders})
        """,
        shopify_order_ids,
    ).fetchall()
    out: dict[int, dict[str, object]] = {}
    for sid, year, num, lbl in rows:
        if sid is None:
            continue
        oid = int(sid)
        out[oid] = {
            "regiva_year": int(year),
            "regiva_number": int(num),
            "order_label": str(lbl or ""),
            "shopify_order_id": oid,
        }
    return out


def resolve_regiva_for_bank_row(
    conn: sqlite3.Connection,
    *,
    reconcile_ref: object,
    shopify_order_labels: object,
    reg_iva: object = None,
    order_label: object = None,
) -> tuple[str, str, str] | None:
    """
    Da abbinamento banca → (reg_iva, reg_display, order_label).
    Supporta SP:/SH:, ordini multipli e lookup per etichetta ordine.
    """
    labels = effective_order_labels(shopify_order_labels, order_label)
    oids = shopify_order_ids_from_reconcile_ref(reconcile_ref)
    by_label = regiva_index_by_order_labels(conn, labels) if labels else {}
    by_id = regiva_index_by_shopify_ids(conn, oids) if oids else {}
    if oids and len(by_id) < len(oids):
        by_id = {**by_id, **_regiva_from_receipts_by_shopify_ids(conn, oids)}

    reg_nums: list[str] = []
    plain_regs: list[str] = []
    ord_lbls: list[str] = []

    if labels:
        for lbl in labels:
            info = by_label.get(lbl)
            if info is None and lbl.isdigit():
                info = by_label.get(f"#{lbl}")
            if info is None:
                sid = resolve_shopify_order_id(conn, lbl)
                if sid is not None:
                    info = (
                        by_id.get(sid)
                        or regiva_index_by_shopify_ids(conn, [sid]).get(sid)
                        or _regiva_from_receipts_by_shopify_ids(conn, [sid]).get(sid)
                    )
            if info:
                reg_nums.append(
                    format_regiva_pn(info.get("payment_prefix"), info["regiva_number"])
                )
                plain_regs.append(str(info["regiva_number"]))
                ord_lbls.append(str(info.get("order_label") or lbl))
    elif oids:
        for oid in oids:
            info = by_id.get(oid)
            if info:
                reg_nums.append(
                    format_regiva_pn(info.get("payment_prefix"), info["regiva_number"])
                )
                plain_regs.append(str(info["regiva_number"]))
                ord_lbls.append(str(info.get("order_label") or ""))

    if not reg_nums:
        return None

    reg_str = "|".join(reg_nums)
    plain_reg_str = "|".join(plain_regs)
    ord_str = "|".join(l for l in ord_lbls if l) or "|".join(labels)
    return plain_reg_str, reg_str, ord_str


def clear_auto_written_bank_regiva(
    conn: sqlite3.Connection,
    *,
    since_date: str = "2025-05-05",
) -> tuple[int, list[int]]:
    """
    Svuota reg PN scritti in automatico dall'indice ricevute FAT.

    Non tocca valori inseriti manualmente (diversi dal suggerimento indice).
    """
    rows = conn.execute(
        """
        SELECT id, reconcile_ref, reg_iva, shopify_order_labels, order_label
        FROM bank_transactions
        WHERE booking_date >= ? AND TRIM(COALESCE(reg_iva, '')) <> ''
        """,
        (since_date,),
    ).fetchall()
    cleared_ids: list[int] = []
    for tx_id, ref, reg_iva, labels, order_label in rows:
        suggested = suggest_regiva_for_bank_row(
            conn,
            reconcile_ref=ref,
            shopify_order_labels=labels,
            order_label=order_label,
        )
        if suggested and suggested == str(reg_iva or "").strip():
            conn.execute(
                "UPDATE bank_transactions SET reg_iva = NULL WHERE id = ?",
                (tx_id,),
            )
            cleared_ids.append(int(tx_id))
    return len(cleared_ids), cleared_ids


def backfill_bank_regiva_from_index(conn: sqlite3.Connection) -> int:
    """Ripristina etichette ordine in ``shopify_order_labels`` (non tocca reg PN)."""
    rows = conn.execute(
        """
        SELECT id, reconcile_ref, shopify_order_labels, order_label
        FROM bank_transactions
        WHERE (
          TRIM(COALESCE(shopify_order_labels, '')) <> ''
          OR TRIM(COALESCE(reconcile_ref, '')) LIKE '%SH:%'
          OR TRIM(COALESCE(order_label, '')) <> ''
        )
        """
    ).fetchall()
    updated = 0
    for tx_id, ref, labels, order_label in rows:
        resolved = resolve_regiva_for_bank_row(
            conn,
            reconcile_ref=ref,
            shopify_order_labels=labels,
            order_label=order_label,
        )
        ord_from_index = resolved[2] if resolved else ""
        order_col = order_labels_column_value(labels, order_label, ord_from_index)
        new_order_label = str(order_label or "").strip() or order_col
        if (
            order_col
            and order_col != str(labels or "").strip()
        ) or (
            new_order_label
            and new_order_label != str(order_label or "").strip()
        ):
            conn.execute(
                """
                UPDATE bank_transactions
                SET shopify_order_labels = ?, order_label = ?
                WHERE id = ?
                """,
                (order_col or None, new_order_label or None, tx_id),
            )
            updated += 1
    return updated


def suggest_regiva_for_bank_row(
    conn: sqlite3.Connection,
    *,
    reconcile_ref: object,
    shopify_order_labels: object,
    order_label: object = None,
) -> str | None:
    """Reg IVA suggerita da ordine (solo UI); non scrive nel DB."""
    resolved = resolve_regiva_for_bank_row(
        conn,
        reconcile_ref=reconcile_ref,
        shopify_order_labels=shopify_order_labels,
        reg_iva=None,
        order_label=order_label,
    )
    if not resolved:
        return None
    return resolved[1]


def import_receipt_archive_directory(
    conn: sqlite3.Connection,
    directory: Path,
    *,
    regiva_year: int,
) -> ReceiptArchiveImportSummary:
    ensure_extended_schema(conn)
    ensure_shopify_table(conn)
    summary = ReceiptArchiveImportSummary()
    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    directory = directory.resolve()
    if not directory.is_dir():
        summary.errors.append(f"Directory non trovata: {directory}")
        return summary

    pdfs = sorted(directory.glob("*.pdf"), key=lambda p: p.name.lower())
    summary.scanned = len(pdfs)
    for path in pdfs:
        parsed = parse_receipt_archive_pdf(path)
        if parsed is None:
            if path.stem.isdigit():
                summary.skipped_no_order += 1
            else:
                summary.skipped_unreadable += 1
            continue
        summary.parsed += 1
        sid = resolve_shopify_order_id(conn, parsed.order_label)
        if sid is not None:
            summary.shopify_linked += 1
        action = upsert_receipt_regiva_index(
            conn,
            regiva_year=regiva_year,
            parsed=parsed,
            shopify_order_id=sid,
            imported_at=imported_at,
        )
        if action == "inserted":
            summary.inserted += 1
        else:
            summary.updated += 1
        if sid is not None and sync_receipts_from_index(
            conn,
            regiva_year=regiva_year,
            shopify_order_id=sid,
            regiva_number=parsed.regiva_number,
            order_label=parsed.order_label,
            imported_at=imported_at,
        ):
            summary.receipts_synced += 1

    summary.bank_rows_updated = backfill_bank_regiva_from_index(conn)
    return summary
