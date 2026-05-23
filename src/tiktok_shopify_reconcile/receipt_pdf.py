from __future__ import annotations

from pathlib import Path

from tiktok_shopify_reconcile.receipt_build import ReceiptDocument


def _fmt_eur(amount: float) -> str:
    """Formato italiano: migliaia con punto, decimali con virgola."""
    sign = "-" if amount < 0 else ""
    n = abs(amount)
    whole, frac = f"{n:.2f}".split(".")
    if len(whole) > 3:
        parts: list[str] = []
        while whole:
            parts.insert(0, whole[-3:])
            whole = whole[:-3]
        whole = ".".join(parts)
    return f"{sign}{whole},{frac}"


def write_receipt_pdf_2026(path: Path, doc: ReceiptDocument) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    issuer = doc.issuer
    styles = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=styles["Normal"], fontSize=9, leading=11)
    bold = ParagraphStyle("bold", parent=small, fontName="Helvetica-Bold")

    story: list = []

    meta = Table(
        [
            ["Ricevuta :", str(doc.regiva_number), "Data :", doc.order_date_display],
            ["Codice cliente :", "", "Ordine", doc.order_label],
        ],
        colWidths=[28 * mm, 22 * mm, 22 * mm, 80 * mm],
    )
    meta.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
            ]
        )
    )
    story.append(meta)
    story.append(Spacer(1, 4 * mm))

    parties = Table(
        [
            [
                Paragraph("<b>Da:</b>", bold),
                Paragraph("<b>Ricevuta a:</b>", bold),
            ],
            [
                Paragraph(
                    f"{issuer.legal_name}<br/>{issuer.address_line}<br/>{issuer.city_line}"
                    f"<br/>Email: {issuer.email}",
                    small,
                ),
                Paragraph(
                    "<br/>".join(doc.customer_lines)
                    + "<br/>P.IVA:<br/><br/>",
                    small,
                ),
            ],
            [
                Paragraph(f"P.IVA: {issuer.vat_number}", small),
                "",
            ],
        ],
        colWidths=[75 * mm, 95 * mm],
    )
    story.append(parties)
    story.append(Spacer(1, 5 * mm))

    table_data: list[list[str]] = [
        ["Descrizione", "IVA %", "P.U. (netto)", "QTA", "Totale imponibile"],
    ]
    for ln in doc.lines:
        pu = _fmt_eur(ln.unit_net)
        if ln.line_net < 0:
            pu = f"{_fmt_eur(ln.unit_net)}-"
        tot = _fmt_eur(ln.line_net)
        if ln.line_net < 0:
            tot = f"{tot}-"
        qty_s = str(int(ln.quantity)) if ln.quantity == int(ln.quantity) else f"{ln.quantity:g}"
        table_data.append(
            [ln.description, str(ln.vat_pct), pu, qty_s, tot]
        )

    lines_table = Table(
        table_data,
        colWidths=[68 * mm, 14 * mm, 26 * mm, 12 * mm, 30 * mm],
        repeatRows=1,
    )
    lines_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("ALIGN", (1, 1), (1, -1), "CENTER"),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
            ]
        )
    )
    story.append(lines_table)
    story.append(Spacer(1, 4 * mm))

    totals = Table(
        [
            ["Totale imponibile €", _fmt_eur(doc.total_net)],
            ["Totale IVA", _fmt_eur(doc.total_vat)],
            ["Totale (IVA inclusa)", _fmt_eur(doc.total_gross)],
        ],
        colWidths=[50 * mm, 35 * mm],
    )
    totals.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ]
        )
    )
    story.append(totals)
    story.append(Spacer(1, 5 * mm))

    story.append(Paragraph(f"<b>Termine di pagamento:</b> {issuer.payment_term}", small))
    story.append(Paragraph(f"<b>Data di scadenza:</b> {doc.order_date_display}", small))
    story.append(Spacer(1, 2 * mm))
    story.append(
        Paragraph(
            "Pagamento tramite bonifico sul seguente C. C. bancario:<br/>"
            f"Banca: {issuer.bank_name}<br/>"
            f"Numero di conto: {issuer.bank_account}<br/>"
            f"Domiciliazione: {issuer.bank_branch}<br/>"
            f"Codice IBAN: {issuer.bank_iban}<br/>"
            f"Codice BIC/SWIFT: {issuer.bank_bic}",
            small,
        )
    )
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(issuer.footer_legal, small))

    pdf = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    )
    pdf.build(story)
