from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.receipt_build import (
    RECEIPT_FORMAT_FROM_YEAR,
    _iso_to_display,
    load_receipt_document,
    order_year_and_iso,
    should_use_detailed_receipt,
    uses_detailed_receipt_format,
)
from tiktok_shopify_reconcile.receipt_pdf import write_receipt_pdf_2026
from tiktok_shopify_reconcile.receipt_archive_import import sync_regiva_index_from_receipt
from tiktok_shopify_reconcile.receipt_regiva import (
    allocate_regiva_number,
    align_regiva_sequence_to_receipts,
    build_regiva_rank_map,
    count_orders_in_year,
    list_orders_ranked_for_year,
    order_date_sql_expr,
    peek_next_regiva_number,
    update_regiva_sequence_year,
)
from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view
from tiktok_shopify_reconcile.receipt_invoice import (  # noqa: F401
    AccountantZipEntry,
    InvoiceCustomerForm,
    InvoiceModalContext,
    InvoicePdfResult,
    accountant_zip_filename,
    allocate_invoice_number,
    build_accountant_zip,
    create_invoice_pdf_for_receipt,
    default_export_months,
    fetch_accountant_zip_entries,
    fetch_invoice_modal_context,
    format_invoice_progressivo,
    invoice_pdf_has_regiva_reference,
    load_invoice_document,
    parse_export_months,
    peek_next_invoice_number,
    receipt_doc_info_by_order_ids,
    refresh_invoice_pdf_if_stale,
    resolve_invoice_pdf_path,
)


def _safe_filename_part(s: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", s.strip(), flags=re.UNICODE)
    return s.strip("_")[:40] or "order"


@dataclass
class ReceiptResult:
    receipt_id: int
    regiva_year: int
    regiva_number: int
    pdf_path: Path
    created: bool = True


@dataclass
class ReceiptOrderRow:
    shopify_order_id: int
    order_label: str
    customer_name: str | None
    total_sales: float | None
    order_date_display: str
    receipt_id: int | None
    regiva_year: int | None
    regiva_number: int | None
    pdf_relpath: str | None
    uses_detailed_format: bool
    expected_regiva_number: int | None = None
    next_regiva_number: int | None = None
    invoice_pdf_relpath: str | None = None
    invoice_display: str | None = None
    billing_country: str | None = None


@dataclass
class ReceiptListStats:
    shown: int
    missing_on_page: int
    with_receipt_on_page: int
    regiva_year: int | None = None
    regiva_last_number: int | None = None
    regiva_next_number: int | None = None
    orders_in_year: int | None = None
    receipts_in_year: int | None = None


def _receipt_pdf_relpath(year: int, regiva_n: int, order_name: str) -> Path:
    slug = _safe_filename_part(str(order_name).replace("#", ""))
    return Path("ricevute") / str(year) / f"REGIVA-{regiva_n}-{slug}.pdf"


def sync_regiva_numbers_for_year(
    conn: sqlite3.Connection,
    year: int,
    data_dir: Path,
    *,
    regenerate_ids: set[int] | None = None,
) -> list[int]:
    """
    Allinea ``regiva_sequence`` al massimo progressivo già emesso.
    Non rinumera le ricevute esistenti (numerazione = sequenza contabile).
    """
    _ = data_dir, regenerate_ids
    update_regiva_sequence_year(conn, year)
    return []


def renumber_regiva_receipts_by_order_rank(
    conn: sqlite3.Connection,
    year: int,
    data_dir: Path,
    *,
    regenerate_ids: set[int] | None = None,
) -> list[int]:
    """
    Riassegna i progressivi REGIVA in base alla posizione cronologica dell'ordine.
    Rigenera PDF se il numero o il percorso cambiano (o se l'ordine è in regenerate_ids).
    """
    rank = build_regiva_rank_map(conn, year)
    if not rank:
        update_regiva_sequence_year(conn, year)
        return []

    receipts = conn.execute(
        """
        SELECT r.id, r.shopify_order_id, r.regiva_number, r.pdf_relpath,
               s.order_name, s.customer_name, s.total_sales,
               s.order_date, s.paid_at, s.order_created_at
        FROM receipts r
        JOIN shopify_orders s ON s.shopify_order_id = r.shopify_order_id
        WHERE r.regiva_year = ?
        ORDER BY r.id
        """,
        (year,),
    ).fetchall()
    if not receipts:
        update_regiva_sequence_year(conn, year)
        return []

    for rid, *_ in receipts:
        conn.execute(
            "UPDATE receipts SET regiva_number = ? WHERE id = ?",
            (-int(rid), int(rid)),
        )

    changed: list[int] = []
    data_dir = data_dir.resolve()
    for row in receipts:
        rid, oid, old_n, old_rel, order_name, customer_name, total_sales, od, pa, oc = row
        oid = int(oid)
        new_n = rank.get(oid)
        if new_n is None:
            continue
        on = str(order_name) if order_name else f"#{oid}"
        order_y, _ = order_year_and_iso(od, pa, oc)
        full_rel = _receipt_pdf_relpath(year, new_n, on)
        out_abs = (data_dir / full_rel).resolve()
        old_n_int = int(old_n)
        old_rel_s = str(old_rel or "").replace("\\", "/")
        new_rel_s = str(full_rel).replace("\\", "/")
        must_regen = (
            regenerate_ids is not None and oid in regenerate_ids
        ) or new_n != old_n_int or old_rel_s != new_rel_s
        if must_regen:
            out_abs.parent.mkdir(parents=True, exist_ok=True)
            net, vat, gross = _write_receipt_pdf(
                conn,
                shopify_order_id=oid,
                order_y=order_y,
                regiva_n=new_n,
                y=year,
                out_abs=out_abs,
                order_name=on,
                customer_name=str(customer_name or ""),
                total_sales=total_sales,
            )
            conn.execute(
                """
                UPDATE receipts SET
                  regiva_number = ?, pdf_relpath = ?,
                  order_name = ?, customer_name = ?,
                  total_net = ?, total_vat = ?, total_gross = ?
                WHERE id = ?
                """,
                (
                    new_n,
                    new_rel_s,
                    on,
                    customer_name,
                    net,
                    vat,
                    gross,
                    int(rid),
                ),
            )
            if old_rel_s and old_rel_s != new_rel_s:
                old_path = (data_dir / old_rel_s).resolve()
                if old_path.is_file() and old_path != out_abs:
                    try:
                        old_path.unlink()
                    except OSError:
                        pass
            changed.append(int(rid))
        else:
            conn.execute(
                "UPDATE receipts SET regiva_number = ? WHERE id = ?",
                (new_n, int(rid)),
            )

    update_regiva_sequence_year(conn, year)
    return changed


def _write_receipt_pdf(
    conn: sqlite3.Connection,
    *,
    shopify_order_id: int,
    order_y: int,
    regiva_n: int,
    y: int,
    out_abs: Path,
    order_name: str,
    customer_name: str,
    total_sales: object,
) -> tuple[float, float, float]:
    if should_use_detailed_receipt(conn, shopify_order_id, order_y):
        doc = load_receipt_document(
            conn, shopify_order_id, regiva_number=regiva_n, regiva_year=y
        )
        write_receipt_pdf_2026(out_abs, doc)
        return doc.total_net, doc.total_vat, doc.total_gross
    gross = float(total_sales) if total_sales is not None else 0.0
    net = round(gross / 1.22, 2)
    vat = round(gross - net, 2)
    on = str(order_name) if order_name else f"#{shopify_order_id}"
    _write_receipt_pdf_legacy(
        out_abs,
        regiva_number=regiva_n,
        order_label=on,
        customer_name=str(customer_name or ""),
        net=net,
        vat=vat,
        gross=gross,
    )
    return net, vat, gross


def create_receipt_for_shopify_order(
    *,
    db_path: Path,
    shopify_order_id: int,
    data_dir: Path | None = None,
    year: int | None = None,
    force_regenerate: bool = False,
    skip_year_sync: bool = False,
) -> ReceiptResult:
    """Crea ricevuta (1:1 ordine Shopify). Progressivo = sequenza contabile annuale."""
    data_dir = (data_dir or Path("data")).resolve()
    conn = sqlite3.connect(db_path)
    created = True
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
        y = order_y if year is None else year
        if year is not None and year != order_y:
            raise ValueError(
                f"Ordine {shopify_order_id} è del {order_y}, non dell'anno {year} richiesto"
            )

        existing = conn.execute(
            "SELECT id, regiva_year, regiva_number, pdf_relpath FROM receipts WHERE shopify_order_id = ?",
            (shopify_order_id,),
        ).fetchone()
        on = str(order_name) if order_name else f"#{shopify_order_id}"
        now = datetime.now(timezone.utc).isoformat()

        if existing and not force_regenerate:
            rid, ryear, rnum, rel = existing
            created = False
            out_abs = (
                (data_dir / str(rel)) if rel else data_dir / _receipt_pdf_relpath(int(ryear), int(rnum), on)
            )
            if not skip_year_sync:
                update_regiva_sequence_year(conn, int(ryear))
            sync_regiva_index_from_receipt(conn, shopify_order_id, imported_at=now)
            conn.commit()
            return ReceiptResult(
                receipt_id=int(rid),
                regiva_year=int(ryear),
                regiva_number=int(rnum),
                pdf_path=out_abs.resolve(),
                created=False,
            )

        sync_regiva_numbers_for_year(conn, y, data_dir)
        if existing and force_regenerate:
            regiva_n = int(existing[2])
        else:
            align_regiva_sequence_to_receipts(conn, y)
            regiva_n = allocate_regiva_number(conn, y)
        full_rel = _receipt_pdf_relpath(y, regiva_n, on)
        out_abs = (data_dir / full_rel).resolve()
        out_abs.parent.mkdir(parents=True, exist_ok=True)
        net, vat, gross = _write_receipt_pdf(
            conn,
            shopify_order_id=shopify_order_id,
            order_y=order_y,
            regiva_n=regiva_n,
            y=y,
            out_abs=out_abs,
            order_name=on,
            customer_name=str(customer_name or ""),
            total_sales=total_sales,
        )
        rel_s = str(full_rel).replace("\\", "/")

        if existing and force_regenerate:
            rid = int(existing[0])
            old_rel = str(existing[3] or "").replace("\\", "/")
            conn.execute(
                """
                UPDATE receipts SET
                  regiva_year = ?, regiva_number = ?,
                  order_name = ?, customer_name = ?,
                  total_net = ?, total_vat = ?, total_gross = ?,
                  pdf_relpath = ?
                WHERE id = ?
                """,
                (
                    y,
                    regiva_n,
                    on,
                    customer_name,
                    net,
                    vat,
                    gross,
                    rel_s,
                    rid,
                ),
            )
            if old_rel and old_rel != rel_s:
                old_path = (data_dir / old_rel).resolve()
                if old_path.is_file() and old_path != out_abs:
                    try:
                        old_path.unlink()
                    except OSError:
                        pass
        else:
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
                    rel_s,
                    now,
                ),
            )
            rid = int(cur.lastrowid)

        if not skip_year_sync:
            update_regiva_sequence_year(conn, y)
            row2 = conn.execute(
                "SELECT regiva_number, pdf_relpath FROM receipts WHERE id = ?",
                (rid,),
            ).fetchone()
            if row2:
                regiva_n = int(row2[0])
                if row2[1]:
                    out_abs = (data_dir / str(row2[1])).resolve()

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
        sync_regiva_index_from_receipt(conn, shopify_order_id, imported_at=now)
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
        created=created,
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
    c.setFont("Helvetica-Bold", 18)
    c.drawString(50, y, "NIXXIS")
    y -= 22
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


def get_regiva_progress(conn: sqlite3.Connection, year: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(MAX(regiva_number), 0)
        FROM receipts WHERE regiva_year = ?
        """,
        (year,),
    ).fetchone()
    return int(row[0]) if row else 0


def count_receipts_in_year(conn: sqlite3.Connection, year: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM receipts WHERE regiva_year = ?",
        (year,),
    ).fetchone()
    return int(row[0]) if row else 0


def fetch_receipt_order_rows(
    db_path: Path,
    *,
    from_date: str | None,
    to_date: str | None,
    order_search: str | None,
    only_missing: bool,
    limit: int,
    offset: int,
) -> tuple[list[ReceiptOrderRow], bool, ReceiptListStats]:
    """Ordini Shopify con stato ricevuta REGIVA (per UI generazione)."""
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
        )
        if cur.fetchone() is None:
            return [], False, ReceiptListStats(0, 0, 0, None, None)

        date_expr = order_date_sql_expr()
        where: list[str] = ["1 = 1"]
        params: list[object] = []
        if from_date and from_date.strip():
            where.append(f"substr({date_expr}, 1, 10) >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip():
            where.append(f"substr({date_expr}, 1, 10) <= ?")
            params.append(to_date.strip()[:10])
        if only_missing:
            where.append("r.id IS NULL")
        if order_search and order_search.strip():
            q = f"%{order_search.strip()}%"
            where.append(
                "(CAST(s.shopify_order_id AS TEXT) LIKE ? OR "
                "COALESCE(s.order_name, '') LIKE ? OR "
                "COALESCE(s.order_label, '') LIKE ? OR "
                "COALESCE(s.customer_name, '') LIKE ?)"
            )
            params.extend([q, q, q, q])
        wsql = " AND ".join(where)
        sql = f"""
            SELECT
              s.shopify_order_id,
              COALESCE(s.order_label, s.order_name, '#' || s.shopify_order_id) AS order_label,
              s.customer_name,
              s.total_sales,
              s.order_date,
              s.paid_at,
              s.order_created_at,
              r.id AS receipt_id,
              r.regiva_year,
              r.regiva_number,
              r.pdf_relpath,
              r.invoice_pdf_relpath,
              r.invoice_year,
              r.invoice_number,
              s.billing_country
            FROM shopify_orders s
            LEFT JOIN receipts r ON r.shopify_order_id = s.shopify_order_id
            WHERE {wsql}
            ORDER BY ({date_expr} IS NULL), {date_expr} DESC, s.shopify_order_id DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit + 1, offset])
        raw = conn.execute(sql, params).fetchall()
        has_next = len(raw) > limit
        raw = raw[:limit]

        regiva_year: int | None = None
        regiva_last: int | None = None
        orders_in_year: int | None = None
        receipts_in_year: int | None = None
        next_regiva: int | None = None
        if from_date and len(from_date.strip()) >= 4:
            try:
                regiva_year = int(from_date.strip()[:4])
                regiva_last = get_regiva_progress(conn, regiva_year)
                orders_in_year = count_orders_in_year(conn, regiva_year)
                receipts_in_year = count_receipts_in_year(conn, regiva_year)
                next_regiva = peek_next_regiva_number(conn, regiva_year)
            except ValueError:
                pass
        rows: list[ReceiptOrderRow] = []
        missing_n = with_n = 0
        for r in raw:
            order_y, iso = order_year_and_iso(r[4], r[5], r[6])
            disp = iso
            if iso and len(iso) >= 10:
                disp = _iso_to_display(iso[:10])
            has_rec = r[7] is not None
            if has_rec:
                with_n += 1
            else:
                missing_n += 1
            oid = int(r[0])
            inv_disp = None
            if r[12] is not None and r[13] is not None:
                inv_disp = format_invoice_progressivo(int(r[12]), int(r[13]))
            rows.append(
                ReceiptOrderRow(
                    shopify_order_id=oid,
                    order_label=str(r[1] or ""),
                    customer_name=r[2],
                    total_sales=float(r[3]) if r[3] is not None else None,
                    order_date_display=disp or "—",
                    receipt_id=int(r[7]) if r[7] is not None else None,
                    regiva_year=int(r[8]) if r[8] is not None else None,
                    regiva_number=int(r[9]) if r[9] is not None else None,
                    next_regiva_number=next_regiva,
                    pdf_relpath=str(r[10]) if r[10] else None,
                    uses_detailed_format=should_use_detailed_receipt(
                        conn, oid, order_y
                    ),
                    invoice_pdf_relpath=str(r[11]) if r[11] else None,
                    invoice_display=inv_disp,
                    billing_country=str(r[14]).strip() if r[14] else None,
                )
            )
        stats = ReceiptListStats(
            shown=len(rows),
            missing_on_page=missing_n,
            with_receipt_on_page=with_n,
            regiva_year=regiva_year,
            regiva_last_number=regiva_last,
            regiva_next_number=next_regiva,
            orders_in_year=orders_in_year,
            receipts_in_year=receipts_in_year,
        )
        return rows, has_next, stats
    finally:
        conn.close()


def create_receipts_batch(
    *,
    db_path: Path,
    shopify_order_ids: list[int],
    data_dir: Path | None = None,
    regiva_year: int | None = None,
    force_regenerate: bool = False,
) -> tuple[list[ReceiptResult], list[tuple[int, str]]]:
    """Genera ricevute per più ordini; errori per singolo ID."""
    data_dir = (data_dir or Path("data")).resolve()
    ok: list[ReceiptResult] = []
    err: list[tuple[int, str]] = []
    seen: set[int] = set()
    years_touched: set[int] = set()
    for oid in shopify_order_ids:
        if oid in seen:
            continue
        seen.add(oid)
        try:
            res = create_receipt_for_shopify_order(
                db_path=db_path,
                shopify_order_id=oid,
                data_dir=data_dir,
                year=regiva_year,
                force_regenerate=force_regenerate,
                skip_year_sync=True,
            )
            ok.append(res)
            years_touched.add(res.regiva_year)
        except Exception as e:
            err.append((oid, str(e)))
    if years_touched:
        conn = sqlite3.connect(db_path)
        try:
            ensure_extended_schema(conn)
            for y in sorted(years_touched):
                sync_regiva_numbers_for_year(
                    conn,
                    y,
                    data_dir,
                    regenerate_ids=set(shopify_order_ids) if force_regenerate else None,
                )
            conn.commit()
        finally:
            conn.close()
    return ok, err


def shopify_order_ids_with_stale_receipts(
    conn: sqlite3.Connection,
    shopify_order_ids: set[int] | list[int],
    *,
    tolerance: float = 0.05,
) -> list[int]:
    """Ordini con ricevuta il cui totale non coincide più con total_sales Shopify."""
    ids = sorted({int(x) for x in shopify_order_ids})
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""
        SELECT r.shopify_order_id
        FROM receipts r
        JOIN shopify_orders s ON s.shopify_order_id = r.shopify_order_id
        WHERE r.shopify_order_id IN ({placeholders})
          AND s.total_sales IS NOT NULL
          AND (
            r.total_gross IS NULL
            OR ABS(r.total_gross - s.total_sales) > ?
          )
        ORDER BY r.shopify_order_id
        """,
        (*ids, tolerance),
    ).fetchall()
    return [int(r[0]) for r in rows]


def regenerate_receipts_after_order_sync(
    *,
    db_path: Path,
    shopify_order_ids: set[int] | list[int],
    data_dir: Path | None = None,
    tolerance: float = 0.05,
) -> tuple[int, list[tuple[int, str]]]:
    """Rigenera PDF ricevute il cui totale non coincide più con l'ordine aggiornato."""
    if not shopify_order_ids:
        return 0, []
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        stale = shopify_order_ids_with_stale_receipts(
            conn, shopify_order_ids, tolerance=tolerance
        )
    finally:
        conn.close()
    if not stale:
        return 0, []
    ok, err = create_receipts_batch(
        db_path=db_path,
        shopify_order_ids=stale,
        data_dir=data_dir,
        force_regenerate=True,
    )
    return len(ok), err


def generate_missing_receipts_for_year(
    *,
    db_path: Path,
    year: int,
    data_dir: Path | None = None,
    force_regenerate: bool = False,
) -> tuple[list[ReceiptResult], list[tuple[int, str]]]:
    """Genera tutte le ricevute mancanti dell'anno, dal primo ordine cronologico.

    Esclude ordini annullati (voided/cancelled) e ordini a totale zero, come
    ``list_orders_ranked_for_year`` (stesse regole di incasso / registro corrispettivi).
    """
    data_dir = (data_dir or Path("data")).resolve()
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        ranked = list_orders_ranked_for_year(conn, year)
        ids: list[int] = []
        for oid, _, _ in ranked:
            row = conn.execute(
                "SELECT id FROM receipts WHERE shopify_order_id = ?",
                (oid,),
            ).fetchone()
            if force_regenerate or row is None:
                ids.append(oid)
    finally:
        conn.close()
    if not ids:
        return [], []
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        align_regiva_sequence_to_receipts(conn, int(year))
        conn.commit()
    finally:
        conn.close()
    return create_receipts_batch(
        db_path=db_path,
        shopify_order_ids=ids,
        data_dir=data_dir,
        regiva_year=year,
        force_regenerate=force_regenerate,
    )


def resolve_receipt_pdf_path(
    db_path: Path,
    receipt_id: int,
    *,
    data_dir: Path | None = None,
) -> Path:
    data_dir = (data_dir or Path("data")).resolve()
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        row = conn.execute(
            "SELECT pdf_relpath FROM receipts WHERE id = ?", (receipt_id,)
        ).fetchone()
        if not row or not row[0]:
            raise FileNotFoundError(f"Ricevuta {receipt_id} senza PDF")
        rel = str(row[0]).replace("\\", "/")
        path = (data_dir / rel).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"File non trovato: {path}")
        try:
            path.relative_to(data_dir)
        except ValueError as e:
            raise ValueError("Percorso PDF non consentito") from e
        return path
    finally:
        conn.close()
