"""Confronto righe articolo ordine Shopify vs ricevuta FAT (PDF archivio)."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table

_SKIP_FAT_LINE = re.compile(
    r"^(RIMBORSO|Totale|Termine|Pagamento|Banca:|Codice|NIXXIS|P\.IVA|Descrizione|"
    r"Data\s*:|Ricevuta|Ordine|Via |Email:|Completato|Vallelunga)",
    re.IGNORECASE,
)
_RE_FAT_PRODUCT_ROW = re.compile(
    r"^(.+?)\s+\d{1,2}\s+[\d,\.]+\s+\d+\s+[\d,\.]+\s*$"
)


def normalize_product_name(name: object) -> str:
    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^A-Za-z0-9 ]+", " ", s)
    return " ".join(s.upper().split())


def product_name_tokens(name: object) -> set[str]:
    stop = {"CON", "PER", "THE", "AND", "DEL", "DELLA", "DI", "DA"}
    return {
        t
        for t in normalize_product_name(name).split()
        if len(t) >= 3 and t not in stop
    }


def product_names_compatible(order_name: object, receipt_name: object) -> bool:
    """True se il prodotto in ordine e in FAT sono lo stesso articolo (match morbido)."""
    o_tok = product_name_tokens(order_name)
    f_tok = product_name_tokens(receipt_name)
    if not o_tok or not f_tok:
        return False
    overlap = o_tok & f_tok
    if len(overlap) >= 2:
        return True
    if len(o_tok) == 1 and overlap:
        return True
    o_join = normalize_product_name(order_name)
    f_join = normalize_product_name(receipt_name)
    return o_join in f_join or f_join in o_join


def extract_fat_product_lines(text: str) -> list[str]:
    """Estrae descrizioni prodotto dal testo PDF ricevuta (es. «Collana Astro»)."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or _SKIP_FAT_LINE.search(line):
            continue
        m = _RE_FAT_PRODUCT_ROW.match(line)
        if not m:
            continue
        name = m.group(1).strip()
        if name.upper().startswith("RIMBORSO"):
            continue
        out.append(name)
    return out


def shopify_order_product_names(conn: sqlite3.Connection, shopify_order_id: int) -> list[str]:
    ensure_shopify_table(conn)
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_order_line_items'"
    )
    if cur.fetchone() is None:
        return []
    rows = conn.execute(
        """
        SELECT lineitem_name
        FROM shopify_order_line_items
        WHERE shopify_order_id = ?
          AND TRIM(COALESCE(lineitem_name, '')) <> ''
        ORDER BY line_index, lineitem_name
        """,
        (shopify_order_id,),
    ).fetchall()
    return [str(r[0]).strip() for r in rows if str(r[0] or "").strip()]


def order_lines_match_receipt_lines(
    order_names: list[str],
    receipt_names: list[str],
) -> tuple[bool, list[str]]:
    """
    Ogni riga ordine (non spedizione) deve avere un corrispondente in FAT.
    Restituisce (ok, righe ordine senza match).
    """
    if not order_names:
        return True, []
    if not receipt_names:
        return False, list(order_names)
    unmatched: list[str] = []
    for on in order_names:
        if normalize_product_name(on).startswith("RIMBORSO"):
            continue
        if any(product_names_compatible(on, rn) for rn in receipt_names):
            continue
        unmatched.append(on)
    return not unmatched, unmatched


@dataclass
class OrderReceiptCheck:
    ok: bool
    reason: str = ""
    unmatched_products: list[str] | None = None


def load_fat_product_lines(
    archive_dir: Path,
    *,
    source_filename: str | None,
    regiva_number: int | None,
) -> list[str]:
    from tiktok_shopify_reconcile.receipt_archive_import import _extract_pdf_text

    candidates: list[Path] = []
    if source_filename:
        candidates.append(archive_dir / source_filename)
    if regiva_number is not None:
        candidates.append(archive_dir / f"{regiva_number}.pdf")
    for path in candidates:
        if path.is_file():
            try:
                return extract_fat_product_lines(_extract_pdf_text(path))
            except Exception:
                continue
    return []


def check_order_against_regiva_receipt(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    *,
    regiva_number: int,
    source_filename: str | None = None,
    archive_dir: Path | None = None,
) -> OrderReceiptCheck:
    """Verifica che gli articoli dell'ordine compaiano nella ricevuta FAT indicata."""
    order_names = shopify_order_product_names(conn, shopify_order_id)
    if not order_names:
        return OrderReceiptCheck(
            ok=False,
            reason="Ordine senza righe articolo in Shopify",
        )
    if archive_dir is None or not archive_dir.is_dir():
        return OrderReceiptCheck(
            ok=False,
            reason="Archivio FAT non disponibile",
        )
    receipt_names = load_fat_product_lines(
        archive_dir,
        source_filename=source_filename,
        regiva_number=regiva_number,
    )
    ok, unmatched = order_lines_match_receipt_lines(order_names, receipt_names)
    if ok:
        return OrderReceiptCheck(ok=True)
    return OrderReceiptCheck(
        ok=False,
        reason="Articoli ordine assenti in ricevuta FAT",
        unmatched_products=unmatched,
    )


def bank_credit_matches_order_totals(
    bank_credit: float,
    order_totals: list[float],
    *,
    amount_tolerance: float = 0.02,
    max_commission_gap: float | None = None,
) -> tuple[bool, str]:
    """
    Incasso banca coerente con somma ordini collegati.
    Un solo ordine: richiede match stretto (±amount_tolerance), non solo gap commissioni.
    """
    if not order_totals:
        return False, "Nessun ordine collegato"
    total = round(sum(order_totals), 2)
    diff = round(bank_credit - total, 2)
    if abs(diff) <= amount_tolerance:
        return True, ""
    if len(order_totals) == 1:
        return (
            False,
            f"Importo banca €{bank_credit:.2f} ≠ ordine €{total:.2f} "
            f"(Δ €{abs(diff):.2f})",
        )
    max_gap = (
        max_commission_gap
        if max_commission_gap is not None
        else max(5.0, 0.20 * total)
    )
    if 0 < diff <= max_gap:
        return True, ""
    if abs(diff) <= max_gap:
        return True, ""
    return (
        False,
        f"Importo banca €{bank_credit:.2f} ≠ somma ordini €{total:.2f} "
        f"(Δ €{abs(diff):.2f})",
    )
