"""Elimina ricevute REGIVA (PDF + righe DB) per anno, totale o da un progressivo."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from tiktok_shopify_reconcile.receipt_regiva import align_regiva_sequence_to_receipts
from tiktok_shopify_reconcile.schema_extra import rebuild_reconciliation_detail_view

_REGIVA_PDF_RE = re.compile(r"^REGIVA-(-?\d+)-", re.IGNORECASE)


@dataclass
class PurgeRegivaPlan:
    year: int
    from_number: int | None
    all_numbers: bool
    receipt_ids: list[int] = field(default_factory=list)
    receipts_count: int = 0
    index_count: int = 0
    matches_to_clear: int = 0
    goodbarber_to_clear: int = 0
    pdf_paths: list[Path] = field(default_factory=list)
    pdf_missing: list[Path] = field(default_factory=list)


@dataclass
class PurgeRegivaResult:
    plan: PurgeRegivaPlan
    dry_run: bool
    pdfs_deleted: int = 0
    receipts_deleted: int = 0
    index_deleted: int = 0
    matches_cleared: int = 0
    goodbarber_cleared: int = 0
    sequence_reset: bool = False



def _parse_regiva_pdf_number(name: str) -> int | None:
    m = _REGIVA_PDF_RE.match(name)
    if not m:
        return None
    return int(m.group(1))


def _pdf_matches_purge(name: str, *, all_numbers: bool, from_number: int | None) -> bool:
    n = _parse_regiva_pdf_number(name)
    if n is None:
        return all_numbers
    if all_numbers:
        return True
    return from_number is not None and n >= from_number


def plan_purge_regiva_year(
    conn: sqlite3.Connection,
    year: int,
    *,
    data_dir: Path,
    all_numbers: bool = False,
    from_number: int | None = 399,
) -> PurgeRegivaPlan:
    """Calcola cosa verrebbe eliminato (PDF + righe DB)."""
    if not all_numbers and from_number is None:
        raise ValueError("Specificare --from-number o --all")

    if all_numbers:
        receipt_where = "regiva_year = ?"
        receipt_params: tuple[object, ...] = (year,)
        index_where = "regiva_year = ?"
        index_params: tuple[object, ...] = (year,)
        gb_where = "regiva_year = ? AND regiva_number IS NOT NULL"
        gb_params: tuple[object, ...] = (year,)
    else:
        assert from_number is not None
        receipt_where = "regiva_year = ? AND regiva_number >= ?"
        receipt_params = (year, from_number)
        index_where = "regiva_year = ? AND regiva_number >= ?"
        index_params = (year, from_number)
        gb_where = "regiva_year = ? AND regiva_number >= ?"
        gb_params = (year, from_number)

    rows = conn.execute(
        f"SELECT id, pdf_relpath FROM receipts WHERE {receipt_where}",
        receipt_params,
    ).fetchall()
    receipt_ids = [int(r[0]) for r in rows]
    pdf_paths: list[Path] = []
    pdf_missing: list[Path] = []
    seen_pdf: set[Path] = set()
    data_dir = data_dir.resolve()

    for _, rel in rows:
        if not rel:
            continue
        p = (data_dir / str(rel).replace("\\", "/")).resolve()
        if p in seen_pdf:
            continue
        seen_pdf.add(p)
        if p.is_file():
            pdf_paths.append(p)
        else:
            pdf_missing.append(p)

    year_dir = data_dir / "ricevute" / str(year)
    if year_dir.is_dir():
        for f in sorted(year_dir.glob("*.pdf")):
            if not _pdf_matches_purge(f.name, all_numbers=all_numbers, from_number=from_number):
                continue
            rp = f.resolve()
            if rp not in seen_pdf:
                seen_pdf.add(rp)
                pdf_paths.append(rp)

    index_count = int(
        conn.execute(
            f"SELECT COUNT(*) FROM receipt_regiva_index WHERE {index_where}",
            index_params,
        ).fetchone()[0]
    )
    matches_to_clear = 0
    if receipt_ids:
        placeholders = ",".join("?" * len(receipt_ids))
        matches_to_clear = int(
            conn.execute(
                f"SELECT COUNT(*) FROM reconciliation_matches WHERE receipt_id IN ({placeholders})",
                receipt_ids,
            ).fetchone()[0]
        )
    gb_row = conn.execute(
        f"SELECT COUNT(*) FROM goodbarber_orders WHERE {gb_where}",
        gb_params,
    ).fetchone()
    goodbarber_to_clear = int(gb_row[0]) if gb_row else 0

    return PurgeRegivaPlan(
        year=year,
        from_number=None if all_numbers else from_number,
        all_numbers=all_numbers,
        receipt_ids=receipt_ids,
        receipts_count=len(receipt_ids),
        index_count=index_count,
        matches_to_clear=matches_to_clear,
        goodbarber_to_clear=goodbarber_to_clear,
        pdf_paths=sorted(pdf_paths),
        pdf_missing=sorted(pdf_missing),
    )


def purge_regiva_year(
    conn: sqlite3.Connection,
    year: int,
    *,
    data_dir: Path,
    all_numbers: bool = False,
    from_number: int | None = 399,
    dry_run: bool = False,
    confirm: bool = False,
) -> PurgeRegivaResult:
    """Elimina ricevute REGIVA per anno (parziale o totale)."""
    if dry_run and confirm:
        raise ValueError("Usare --dry-run oppure --confirm, non entrambi")
    if not dry_run and not confirm:
        raise ValueError("Eliminazione reale richiede --confirm (oppure --dry-run per anteprima)")

    plan = plan_purge_regiva_year(
        conn,
        year,
        data_dir=data_dir,
        all_numbers=all_numbers,
        from_number=from_number,
    )
    result = PurgeRegivaResult(plan=plan, dry_run=dry_run)

    if dry_run:
        return result

    if plan.receipt_ids:
        placeholders = ",".join("?" * len(plan.receipt_ids))
        conn.execute(
            f"UPDATE reconciliation_matches SET receipt_id = NULL WHERE receipt_id IN ({placeholders})",
            plan.receipt_ids,
        )
        result.matches_cleared = plan.matches_to_clear

    for pdf in plan.pdf_paths:
        try:
            pdf.unlink()
            result.pdfs_deleted += 1
        except OSError:
            pass

    if all_numbers:
        conn.execute("DELETE FROM receipts WHERE regiva_year = ?", (year,))
        conn.execute("DELETE FROM receipt_regiva_index WHERE regiva_year = ?", (year,))
        conn.execute("DELETE FROM regiva_sequence WHERE year = ?", (year,))
        conn.execute(
            """
            UPDATE goodbarber_orders
            SET regiva_year = NULL, regiva_number = NULL, regiva_display = NULL,
                regiva_match_method = NULL
            WHERE regiva_year = ?
            """,
            (year,),
        )
        result.receipts_deleted = plan.receipts_count
        result.index_deleted = plan.index_count
        result.goodbarber_cleared = plan.goodbarber_to_clear
        result.sequence_reset = True
    else:
        assert from_number is not None
        conn.execute(
            "DELETE FROM receipts WHERE regiva_year = ? AND regiva_number >= ?",
            (year, from_number),
        )
        conn.execute(
            "DELETE FROM receipt_regiva_index WHERE regiva_year = ? AND regiva_number >= ?",
            (year, from_number),
        )
        conn.execute(
            """
            UPDATE goodbarber_orders
            SET regiva_year = NULL, regiva_number = NULL, regiva_display = NULL,
                regiva_match_method = NULL
            WHERE regiva_year = ? AND regiva_number >= ?
            """,
            (year, from_number),
        )
        result.receipts_deleted = plan.receipts_count
        result.index_deleted = plan.index_count
        result.goodbarber_cleared = plan.goodbarber_to_clear
        if align_regiva_sequence_to_receipts(conn, year):
            result.sequence_reset = True

    curv = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
    )
    if curv.fetchone():
        rebuild_reconciliation_detail_view(conn)

    conn.commit()
    return result


def format_purge_plan(plan: PurgeRegivaPlan) -> str:
    if plan.all_numbers:
        scope = f"tutte le ricevute REGIVA {plan.year}"
    else:
        scope = f"REGIVA {plan.year} con numero >= {plan.from_number}"
    lines = [
        f"Ambito: {scope}",
        f"  receipts da eliminare:     {plan.receipts_count}",
        f"  indice (receipt_regiva_index): {plan.index_count}",
        f"  reconciliation_matches da azzerare (receipt_id): {plan.matches_to_clear}",
        f"  goodbarber_orders da scollegare: {plan.goodbarber_to_clear}",
        f"  PDF da eliminare:          {len(plan.pdf_paths)}",
    ]
    if plan.pdf_missing:
        lines.append(f"  PDF mancanti su disco:     {len(plan.pdf_missing)}")
    return "\n".join(lines)


PURGE_GUIDANCE_IT = """
Quando usare purge parziale vs totale
-------------------------------------
• Purge PARZIALE (--from-number 399, default): elimina solo progressivi >= 399.
  Usare se in contabilità/archivio FAT i numeri 1–398 sono corretti e restano validi,
  e volete rimuovere solo il batch errato (es. rigenerazione automatica con numeri
  duplicati o fuori sequenza rispetto al rank cronologico).

• Purge TOTALE (--all): elimina tutti i PDF in ricevute/ANNO, tutte le righe receipts
  e receipt_regiva_index per quell'anno, e azzera regiva_sequence.
  Usare solo se re-importate l'intero archivio FAT dell'anno da zero.

Dopo purge parziale da 399 la sequenza viene riallineata automaticamente
(``last_number`` = max ricevute rimaste, es. 398 → prossimo PDF 399).
In alternativa manuale:
  set-regiva-sequence --year ANNO --next 399
""".strip()
