"""Import elenco GLS località disagiate (PDF tabellare)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_PAGE_MARK = re.compile(r"^\s*--\s*\d+\s+of\s+\d+\s*--\s*$")
_DATA_LINE = re.compile(
    r"^\s*(\d+)\s+(.+?)\s+(\d{4,5})\s+(\S+)\s+(\S+)\s+(\d+)\s+[\d,.]+\s+\d+\s*$"
)

STANDARD_SHIPPING_EUR = 6.90
SHIPPING_COST_TOL = 0.05


@dataclass
class GlsDisagiatiImportSummary:
    rows_seen: int = 0
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] | None = None


def normalize_cap(value: object) -> str:
    s = re.sub(r"\D", "", str(value or "").strip())
    if not s:
        return ""
    if len(s) <= 5:
        return s.zfill(5)
    return s[:5]


def normalize_comune(value: str) -> str:
    return " ".join(str(value or "").strip().upper().split())


def _extract_pdf_text(path: Path) -> str:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


def parse_disagiati_text(text: str) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or _PAGE_MARK.match(line):
            continue
        if line.startswith("Nr Comune"):
            continue
        m = _DATA_LINE.match(line)
        if not m:
            continue
        out.append(
            {
                "comune": normalize_comune(m.group(2)),
                "cap": normalize_cap(m.group(3)),
                "province": m.group(4).strip().upper(),
                "gls_sede": m.group(5).strip().upper(),
                "delivery_days": int(m.group(6)),
            }
        )
    return out


def parse_disagiati_pdf(path: Path) -> list[dict[str, object]]:
    return parse_disagiati_text(_extract_pdf_text(path))


def import_gls_disagiati_pdf(
    db_path: Path,
    pdf_path: Path,
    *,
    replace: bool = True,
) -> GlsDisagiatiImportSummary:
    summary = GlsDisagiatiImportSummary(errors=[])
    try:
        rows = parse_disagiati_pdf(pdf_path)
    except Exception as exc:
        summary.errors = [str(exc)]
        return summary
    summary.rows_seen = len(rows)
    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        if replace:
            conn.execute("DELETE FROM gls_disagiati")
        for row in rows:
            cap = str(row["cap"])
            comune = str(row["comune"])
            if not cap or not comune:
                summary.skipped += 1
                continue
            existing = conn.execute(
                "SELECT id FROM gls_disagiati WHERE cap = ? AND comune = ?",
                (cap, comune),
            ).fetchone()
            params = (
                comune,
                cap,
                row.get("province"),
                row.get("gls_sede"),
                int(row["delivery_days"]),
                pdf_path.name,
                imported_at,
            )
            if existing:
                conn.execute(
                    """
                    UPDATE gls_disagiati SET
                      province = ?, gls_sede = ?, delivery_days = ?,
                      source_file = ?, imported_at = ?
                    WHERE id = ?
                    """,
                    (*params[2:], existing[0]),
                )
                summary.updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO gls_disagiati (
                      comune, cap, province, gls_sede, delivery_days, source_file, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    params,
                )
                summary.inserted += 1
        conn.commit()
    finally:
        conn.close()
    return summary


def lookup_disagiata(
    conn: sqlite3.Connection,
    *,
    cap: str | None,
    city: str | None,
    province: str | None,
) -> tuple[bool, int]:
    """Restituisce (is_disagiata, giorni_consegna_attesi)."""
    ensure_extended_schema(conn)
    norm_cap = normalize_cap(cap)
    if norm_cap:
        row = conn.execute(
            "SELECT delivery_days FROM gls_disagiati WHERE cap = ? ORDER BY id LIMIT 1",
            (norm_cap,),
        ).fetchone()
        if row:
            return True, int(row[0])
    norm_city = normalize_comune(city or "")
    prov = (province or "").strip().upper()[:2]
    if norm_city:
        if prov:
            row = conn.execute(
                """
                SELECT delivery_days FROM gls_disagiati
                WHERE comune = ? AND province = ?
                ORDER BY id LIMIT 1
                """,
                (norm_city, prov),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT delivery_days FROM gls_disagiati
                WHERE comune = ?
                ORDER BY id LIMIT 1
                """,
                (norm_city,),
            ).fetchone()
        if row:
            return True, int(row[0])
    return False, 3


def count_disagiati(conn: sqlite3.Connection) -> int:
    ensure_extended_schema(conn)
    return int(conn.execute("SELECT COUNT(*) FROM gls_disagiati").fetchone()[0])
