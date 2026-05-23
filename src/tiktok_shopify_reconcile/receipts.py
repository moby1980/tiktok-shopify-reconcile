from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.receipt_build import (
    load_receipt_document,
    order_year_and_iso,
    uses_detailed_receipt_format,
)
from tiktok_shopify_reconcile.receipt_pdf import write_receipt_pdf_2026
from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


def _safe_filename_part(s: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", s.strip(), flags=re.UNICODE)
    return s.strip("_")[:40] or "order"


@dataclass
class ReceiptResult:
    receipt_id: int
    regiva_year: int
    regiva_number: int
    pdf_path: Path


def _next_regiva(conn: sqlite3.Connection, year: int) -> int:
    conn.execute(
        "INSERT INTO regiva_sequence (year, last_number) VALUES (?, 0) ON CONFLICT(year) DO NOTHING",
        (year,),
    )
    row = conn.execute(
        "SELECT last_number FROM regiva_sequence WHERE year = ?", (year,)
    ).fetchone()
    n = int(row[0]) + 1
    conn.execute(
        "UPDATE regiva_sequence SET last_number = ? WHERE year = ?", (n, year)
    )
    return n


def create_receipt_for_shopify_order(
    *,
    db_path: Path,
    shopify_order_id: int,
    data_dir: Path | None = None,
    year: int | None = None,
) -> ReceiptResult:
    """Crea ricevuta (1:1 ordine Shopify). Dal 2026: PDF dettagliato con righe e IVA 22%."""
    data_dir = data_dir or Path("data")
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        row = conn.execute(
            """
            SELECT shopify_order_id, order_name, customer_name, total_sales,
                   order_date, paid_at, order_created_at
            FROM shopify_orders WHERE shopify_order_id = ?
            """,
            (shopify_order_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Ordine Shopify {shopify_order_id} non trovato")
        _, order_name, customer_name, total_sales, order_date, paid_at, order_created_at = row
        order_y, _ = order_year_and_iso(order_date, paid_at, order_created_at)
        y = year if year is not None else order_y

        existing = conn.execute(
            "SELECT id, regiva_year, regiva_number, pdf_relpath FROM receipts WHERE shopify_order_id = ?",
            (shopify_order_id,),
        ).fetchone()
        if existing:
            rid, ryear, rnum, rel = existing
            base = data_dir.resolve()
            return ReceiptResult(
                receipt_id=rid,
                regiva_year=int(ryear),
                regiva_number=int(rnum),
                pdf_path=(base / rel) if rel else base / "ricevute" / f"REGIVA-{rnum}-{_safe_filename_part(str(order_name))}.pdf",
            )

        regiva_n = _next_regiva(conn, y)
        on = str(order_name) if order_name else f"#{shopify_order_id}"
        slug = _safe_filename_part(on.replace("#", ""))
        rel_dir = Path("ricevute") / str(y)
        fname = f"REGIVA-{regiva_n}-{slug}.pdf"
        full_rel = rel_dir / fname
        out_abs = (data_dir / full_rel).resolve()
        out_abs.parent.mkdir(parents=True, exist_ok=True)

        if uses_detailed_receipt_format(order_y):
            doc = load_receipt_document(
                conn, shopify_order_id, regiva_number=regiva_n, regiva_year=y
            )
            write_receipt_pdf_2026(out_abs, doc)
            net, vat, gross = doc.total_net, doc.total_vat, doc.total_gross
        else:
            gross = float(total_sales) if total_sales is not None else 0.0
            net = round(gross / 1.22, 2)
            vat = round(gross - net, 2)
            _write_receipt_pdf_legacy(
                out_abs,
                regiva_number=regiva_n,
                order_label=on,
                customer_name=str(customer_name or ""),
                net=net,
                vat=vat,
                gross=gross,
            )

        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            """
            INSERT INTO receipts (
              shopify_order_id, order_name, regiva_year, regiva_number,
              customer_name, vat_rate, total_net, total_vat, total_gross,
              pdf_relpath, created_at
            ) VALUES (?, ?, ?, ?, ?, 22, ?, ?, ?, ?, ?)
            """,
            (
                shopify_order_id,
                on,
                y,
                regiva_n,
                customer_name,
                net,
                vat,
                gross,
                str(full_rel).replace("\\", "/"),
                now,
            ),
        )
        rid = int(cur.lastrowid)

        conn.execute(
            """
            INSERT INTO reconciliation_matches (
              shopify_order_id, receipt_id, updated_at
            ) VALUES (?, ?, ?)
            ON CONFLICT(shopify_order_id) DO UPDATE SET
              receipt_id = excluded.receipt_id,
              updated_at = excluded.updated_at
            """,
            (shopify_order_id, rid, now),
        )
        curv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if curv.fetchone():
            rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    return ReceiptResult(
        receipt_id=rid,
        regiva_year=y,
        regiva_number=regiva_n,
        pdf_path=out_abs,
    )


def _write_receipt_pdf_legacy(
    path: Path,
    *,
    regiva_number: int,
    order_label: str,
    customer_name: str,
    net: float,
    vat: float,
    gross: float,
) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=A4)
    w, h = A4
    y = h - 50
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, y, "Ricevuta / Documento di vendita (struttura semplificata)")
    y -= 28
    c.setFont("Helvetica", 10)
    c.drawString(50, y, f"Progressivo REGIVA (anno): {regiva_number}")
    y -= 18
    c.drawString(50, y, f"Ordine: {order_label}")
    y -= 18
    c.drawString(50, y, f"Cliente: {customer_name or '—'}")
    y -= 28
    c.drawString(50, y, "IVA %: 22")
    y -= 18
    c.drawString(50, y, f"Totale imponibile €: {net:.2f}")
    y -= 18
    c.drawString(50, y, f"Totale IVA €: {vat:.2f}")
    y -= 18
    c.drawString(50, y, f"Totale (IVA inclusa) €: {gross:.2f}")
    y -= 36
    c.setFont("Helvetica-Oblique", 8)
    c.drawString(
        50,
        y,
        "Documento generato automaticamente. Verificare i dati anagrafici e fiscali prima dell'uso.",
    )
    c.showPage()
    c.save()
