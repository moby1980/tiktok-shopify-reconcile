"""Confronto ricevute REGIVA vs ordini Shopify importati."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.receipt_archive_import import normalize_receipt_order_label
from tiktok_shopify_reconcile.receipt_build import format_payment_channel, order_year_and_iso
from tiktok_shopify_reconcile.receipt_regiva import build_regiva_rank_map, order_date_sql_expr
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_AMOUNT_TOL = 0.02


@dataclass
class AuditAnomaly:
    kind: str
    regiva_number: int | None = None
    order_label: str = ""
    detail: str = ""


@dataclass
class ReceiptAuditReport:
    year: int
    max_regiva: int
    shopify_orders_total: int = 0
    shopify_orders_year: int = 0
    receipts_in_scope: int = 0
    ok_count: int = 0
    missing_order: list[AuditAnomaly] = field(default_factory=list)
    missing_receipt: list[AuditAnomaly] = field(default_factory=list)
    amount_mismatch: list[AuditAnomaly] = field(default_factory=list)
    date_mismatch: list[AuditAnomaly] = field(default_factory=list)
    payment_mismatch: list[AuditAnomaly] = field(default_factory=list)
    label_mismatch: list[AuditAnomaly] = field(default_factory=list)
    dual_regiva: list[AuditAnomaly] = field(default_factory=list)
    index_only: list[AuditAnomaly] = field(default_factory=list)
    shopify_data_available: bool = False
    reupload_needed: bool = False
    shopify_import_hint: str = ""

    @property
    def anomaly_count(self) -> int:
        return (
            len(self.missing_order)
            + len(self.missing_receipt)
            + len(self.amount_mismatch)
            + len(self.date_mismatch)
            + len(self.payment_mismatch)
            + len(self.label_mismatch)
            + len(self.dual_regiva)
        )


def _shopify_orders_available(conn: sqlite3.Connection) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'"
    )
    if cur.fetchone() is None:
        return False
    return conn.execute("SELECT COUNT(*) FROM shopify_orders").fetchone()[0] > 0


def _index_payment_by_regiva(
    conn: sqlite3.Connection, year: int, max_regiva: int
) -> dict[int, tuple[str | None, str | None, str | None]]:
    cur = conn.execute(
        """
        SELECT regiva_number, receipt_date, payment_channel, order_label
        FROM receipt_regiva_index
        WHERE regiva_year = ? AND regiva_number BETWEEN 1 AND ?
        """,
        (year, max_regiva),
    )
    return {
        int(r[0]): (r[1], r[2], r[3])
        for r in cur.fetchall()
        if r[0] is not None
    }


def _dual_regiva_labels(
    conn: sqlite3.Connection, year: int, max_regiva: int
) -> dict[str, list[int]]:
    rows = conn.execute(
        """
        SELECT order_label, regiva_number
        FROM receipt_regiva_index
        WHERE regiva_year = ? AND regiva_number BETWEEN 1 AND ?
        ORDER BY regiva_number
        """,
        (year, max_regiva),
    ).fetchall()
    by_label: dict[str, list[int]] = {}
    for lbl, num in rows:
        key = normalize_receipt_order_label(lbl)
        if not key:
            continue
        by_label.setdefault(key, []).append(int(num))
    return {k: v for k, v in by_label.items() if len(v) > 1}


def run_receipt_audit(
    conn: sqlite3.Connection,
    *,
    year: int = 2025,
    max_regiva: int = 398,
) -> ReceiptAuditReport:
    ensure_extended_schema(conn)
    ensure_shopify_table(conn)

    report = ReceiptAuditReport(year=year, max_regiva=max_regiva)
    report.shopify_data_available = _shopify_orders_available(conn)

    if not report.shopify_data_available:
        report.reupload_needed = True
        report.shopify_import_hint = (
            "Caricare su /upload il CSV «Ordini» Shopify (export dettagliato VC e/o VS). "
            "File attesi in data/ordini_sh/: VC_orders_export_*.csv, VS_orders_export_*.csv"
        )
        return report

    date_expr = order_date_sql_expr()
    report.shopify_orders_total = conn.execute(
        "SELECT COUNT(*) FROM shopify_orders"
    ).fetchone()[0]
    report.shopify_orders_year = conn.execute(
        f"""
        SELECT COUNT(*) FROM shopify_orders
        WHERE substr({date_expr}, 1, 4) = ?
        """,
        (f"{year:04d}",),
    ).fetchone()[0]

    index_by_regiva = _index_payment_by_regiva(conn, year, max_regiva)
    dual_labels = _dual_regiva_labels(conn, year, max_regiva)

    for lbl, nums in sorted(dual_labels.items()):
        report.dual_regiva.append(
            AuditAnomaly(
                kind="dual_regiva",
                order_label=lbl,
                detail=f"Indice FAT: REGIVA {', '.join(str(n) for n in nums)}",
            )
        )

    receipt_rows = conn.execute(
        """
        SELECT
          r.regiva_number,
          r.shopify_order_id,
          COALESCE(r.order_name, s.order_label, s.order_name) AS receipt_label,
          r.total_gross,
          s.order_label,
          s.order_name,
          s.total_sales,
          s.order_date,
          s.paid_at,
          s.order_created_at,
          s.payment_method,
          s.tiktok_order_id
        FROM receipts r
        LEFT JOIN shopify_orders s ON s.shopify_order_id = r.shopify_order_id
        WHERE r.regiva_year = ? AND r.regiva_number BETWEEN 1 AND ?
        ORDER BY r.regiva_number
        """,
        (year, max_regiva),
    ).fetchall()

    report.receipts_in_scope = len(receipt_rows)
    flagged_receipts: set[int] = set()

    for row in receipt_rows:
        regiva_n = int(row[0])
        shopify_id = row[1]
        receipt_label = normalize_receipt_order_label(row[2])
        total_gross = row[3]
        shop_label = normalize_receipt_order_label(row[4] or row[5])
        total_sales = row[6]
        od, pa, oc = row[7], row[8], row[9]
        payment_method = row[10]
        tiktok_id = row[11]

        if shopify_id is None or shop_label == "":
            report.missing_order.append(
                AuditAnomaly(
                    kind="missing_order",
                    regiva_number=regiva_n,
                    order_label=receipt_label,
                    detail="Ricevuta senza ordine Shopify collegato",
                )
            )
            flagged_receipts.add(regiva_n)
            continue

        if receipt_label and shop_label and receipt_label != shop_label:
            report.label_mismatch.append(
                AuditAnomaly(
                    kind="label_mismatch",
                    regiva_number=regiva_n,
                    order_label=receipt_label,
                        detail=f"Ricevuta {receipt_label} != Shopify {shop_label}",
                )
            )
            flagged_receipts.add(regiva_n)

        if total_gross is not None and total_sales is not None:
            diff = round(abs(float(total_gross) - float(total_sales)), 2)
            if diff > _AMOUNT_TOL:
                report.amount_mismatch.append(
                    AuditAnomaly(
                        kind="amount_mismatch",
                        regiva_number=regiva_n,
                        order_label=shop_label or receipt_label,
                        detail=(
                            f"Ricevuta EUR {float(total_gross):.2f} "
                            f"!= ordine EUR {float(total_sales):.2f} (delta EUR {diff:.2f})"
                        ),
                    )
                )
                flagged_receipts.add(regiva_n)

        _, shop_iso = order_year_and_iso(od, pa, oc)
        shop_date = shop_iso[:10] if shop_iso else None
        idx = index_by_regiva.get(regiva_n)
        if idx and shop_date:
            idx_date = str(idx[0] or "")[:10] if idx[0] else None
            if idx_date and idx_date != shop_date:
                report.date_mismatch.append(
                    AuditAnomaly(
                        kind="date_mismatch",
                        regiva_number=regiva_n,
                        order_label=shop_label or receipt_label,
                        detail=f"Indice/FAT {idx_date} != ordine Shopify {shop_date}",
                    )
                )
                flagged_receipts.add(regiva_n)

        expected_pay = format_payment_channel(
            payment_method, tiktok_order_id=tiktok_id
        )
        if idx and idx[1]:
            idx_pay = str(idx[1]).strip()
            if idx_pay and expected_pay and idx_pay != expected_pay:
                # Tolleranza: canali compatibili se uno contiene l'altro
                if idx_pay not in expected_pay and expected_pay not in idx_pay:
                    report.payment_mismatch.append(
                        AuditAnomaly(
                            kind="payment_mismatch",
                            regiva_number=regiva_n,
                            order_label=shop_label or receipt_label,
                            detail=f"Indice/FAT '{idx_pay}' != Shopify '{expected_pay}'",
                        )
                    )
                    flagged_receipts.add(regiva_n)

    report.ok_count = report.receipts_in_scope - len(flagged_receipts)

    rank_map = build_regiva_rank_map(conn, year)
    receipt_order_ids = {
        int(r[0])
        for r in conn.execute(
            """
            SELECT shopify_order_id FROM receipts
            WHERE regiva_year = ? AND regiva_number BETWEEN 1 AND ?
            """,
            (year, max_regiva),
        ).fetchall()
        if r[0] is not None
    }
    for oid, expected_rank in rank_map.items():
        if expected_rank > max_regiva:
            continue
        if oid in receipt_order_ids:
            continue
        row = conn.execute(
            f"""
            SELECT COALESCE(order_label, order_name), total_sales, order_date, payment_method
            FROM shopify_orders WHERE shopify_order_id = ?
            """,
            (oid,),
        ).fetchone()
        if not row:
            continue
        lbl = normalize_receipt_order_label(row[0])
        report.missing_receipt.append(
            AuditAnomaly(
                kind="missing_receipt",
                regiva_number=expected_rank,
                order_label=lbl,
                detail=(
                    f"Ordine rank {expected_rank} senza ricevuta 1-{max_regiva}; "
                    f"EUR {float(row[1] or 0):.2f} del {str(row[2] or '')[:10]} "
                    f"({row[3] or '-'})"
                ),
            )
        )

    for regiva_n, (idx_date, idx_pay, idx_lbl) in sorted(index_by_regiva.items()):
        has_receipt = conn.execute(
            """
            SELECT 1 FROM receipts
            WHERE regiva_year = ? AND regiva_number = ?
            """,
            (year, regiva_n),
        ).fetchone()
        if has_receipt:
            continue
        report.index_only.append(
            AuditAnomaly(
                kind="index_only",
                regiva_number=regiva_n,
                order_label=normalize_receipt_order_label(idx_lbl),
                detail=f"Solo indice FAT ({idx_date or '-'}, {idx_pay or '-'}), nessuna riga receipts",
            )
        )

    return report


def format_audit_report_it(report: ReceiptAuditReport, *, limit: int = 15) -> str:
    lines = [
        f"=== Audit ricevute vs ordini Shopify ({report.year}, REGIVA 1-{report.max_regiva}) ===",
        "",
        f"Ordini Shopify in DB: {report.shopify_orders_total} totali, "
        f"{report.shopify_orders_year} con data {report.year}",
        f"Ricevute in ambito: {report.receipts_in_scope}",
        "",
        "Riepilogo:",
        f"  OK:                    {report.ok_count}",
        f"  Ordine mancante:       {len(report.missing_order)}",
        f"  Ricevuta mancante:     {len(report.missing_receipt)}",
        f"  Importo diverso:       {len(report.amount_mismatch)}",
        f"  Data diversa:          {len(report.date_mismatch)}",
        f"  Pagamento diverso:     {len(report.payment_mismatch)}",
        f"  Etichetta diversa:     {len(report.label_mismatch)}",
        f"  Doppio REGIVA (FAT):   {len(report.dual_regiva)}",
        f"  Solo indice FAT:       {len(report.index_only)}",
        "",
    ]

    if report.reupload_needed:
        lines.extend(
            [
                "ATTENZIONE: re-upload necessario — ordini Shopify assenti nel database.",
                f"  {report.shopify_import_hint}",
                "",
            ]
        )
    else:
        lines.append("Ordini Shopify presenti in DB — re-upload non necessario.")
        lines.append(
            "  (Per aggiornare: /upload -> CSV ordini VC + VS da Shopify Admin)"
        )
        lines.append("")

    def _section(title: str, items: list[AuditAnomaly]) -> None:
        if not items:
            return
        lines.append(f"--- {title} ({len(items)}) — prime {min(limit, len(items))} ---")
        for a in items[:limit]:
            reg = f"REGIVA {a.regiva_number}" if a.regiva_number is not None else "—"
            lbl = a.order_label or "—"
            lines.append(f"  {reg} | {lbl} | {a.detail}")
        lines.append("")

    _section("Ricevuta senza ordine Shopify", report.missing_order)
    _section("Ordine senza ricevuta (rank cronologico <= max)", report.missing_receipt)
    _section("Importo diverso", report.amount_mismatch)
    _section("Data diversa (FAT vs Shopify)", report.date_mismatch)
    _section("Pagamento diverso", report.payment_mismatch)
    _section("Etichetta ordine diversa", report.label_mismatch)
    _section("Doppio progressivo REGIVA (stesso ordine)", report.dual_regiva)
    _section("Solo indice archivio FAT (no receipts)", report.index_only)

    return "\n".join(lines)


def audit_receipts_vs_orders(
    db_path: Path,
    *,
    year: int = 2025,
    max_regiva: int = 398,
) -> ReceiptAuditReport:
    conn = sqlite3.connect(db_path)
    try:
        return run_receipt_audit(conn, year=year, max_regiva=max_regiva)
    finally:
        conn.close()
