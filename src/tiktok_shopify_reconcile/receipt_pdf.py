from __future__ import annotations

from pathlib import Path

from tiktok_shopify_reconcile.receipt_build import (
    FORFETTARIO_FOOTER_IT,
    VAT_FACTOR,
    ReceiptDocument,
    format_invoice_regiva_reference,
    is_switzerland,
    receipt_text,
)

# Larghezza colonna «Descrizione» (~52 mm, font 8 pt): circa 44 caratteri visibili.
_DESC_MAX_CHARS = 44
_PARTY_COL_MM = 90.0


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


def _truncate_item_description(text: str, max_len: int = _DESC_MAX_CHARS) -> str:
    """Nome prodotto senza codice SKU; troncato con «...» se troppo lungo."""
    t = " ".join(str(text or "").split())
    if len(t) <= max_len:
        return t
    return t[: max_len - 3].rstrip() + "..."


def _pdf_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# Prefissi (IT/EN) delle righe sconto/spedizione: non vanno troncate come i prodotti.
_NO_TRUNCATE_PREFIXES = ("sconto", "spediz", "discount", "shipping")


def _pdf_line_description(raw: str) -> str:
    low = raw.strip().lower()
    if low.startswith(_NO_TRUNCATE_PREFIXES):
        return _pdf_escape(raw.strip())
    return _pdf_escape(_truncate_item_description(raw))


def _customer_lines_for_pdf(lines: list[str]) -> list[str]:
    """Esclude righe «Pagamento:» (ora in intestazione Pagato con)."""
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s.lower().startswith("pagamento:"):
            continue
        if s:
            out.append(s)
    return out if out else ["—"]


def _qty_str(qty: float) -> str:
    return str(int(qty)) if qty == int(qty) else f"{qty:g}"


def _append_lines_with_vat(story: list, doc: ReceiptDocument, text, desc_cell) -> None:
    """Tabella righe + totali con IVA evidenziata (Italia/UE)."""
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, Spacer, Table, TableStyle

    table_data: list[list] = [
        [
            text.col_description,
            text.col_vat_pct,
            text.col_unit_price,
            text.col_qty,
            text.col_line_total,
            text.col_net,
        ],
    ]
    for ln in doc.lines:
        pu_g = _fmt_eur(ln.unit_gross if ln.unit_gross else ln.unit_net * VAT_FACTOR)
        tot_g = _fmt_eur(ln.line_gross if ln.line_gross else ln.line_net * VAT_FACTOR)
        tot_n = _fmt_eur(ln.line_net)
        if ln.line_net < 0:
            pu_g = f"{pu_g}-"
            tot_g = f"{tot_g}-"
            tot_n = f"{tot_n}-"
        table_data.append(
            [
                Paragraph(_pdf_line_description(ln.description), desc_cell),
                str(ln.vat_pct),
                pu_g,
                _qty_str(ln.quantity),
                tot_g,
                tot_n,
            ]
        )

    col_widths = [52 * mm, 11 * mm, 22 * mm, 10 * mm, 24 * mm, 24 * mm]
    lines_table = Table(table_data, colWidths=col_widths, repeatRows=1)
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
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    story.append(lines_table)
    story.append(Spacer(1, 2 * mm))

    totals = Table(
        [
            ["", "", "", "", text.total_net, _fmt_eur(doc.total_net)],
            ["", "", "", "", text.total_vat, _fmt_eur(doc.total_vat)],
            ["", "", "", "", text.total_gross, _fmt_eur(doc.total_gross)],
        ],
        colWidths=col_widths,
    )
    totals.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("FONTNAME", (4, 0), (4, -1), "Helvetica-Bold"),
                ("ALIGN", (4, 0), (4, -1), "RIGHT"),
                ("ALIGN", (5, 0), (5, -1), "RIGHT"),
            ]
        )
    )
    story.append(totals)
    story.append(Spacer(1, 5 * mm))


def _append_lines_no_vat(story: list, doc: ReceiptDocument, text, desc_cell) -> None:
    """Variante extra-UE: senza colonna/righe IVA (cessione all'esportazione)."""
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, Spacer, Table, TableStyle

    table_data: list[list] = [
        [
            text.col_description,
            text.col_unit_price,
            text.col_qty,
            text.col_total,
        ],
    ]
    for ln in doc.lines:
        # Importo effettivamente pagato (nessuno scorporo IVA per l'export).
        pu = _fmt_eur(ln.unit_gross if ln.unit_gross else ln.unit_net)
        tot = _fmt_eur(ln.line_gross if ln.line_gross else ln.line_net)
        if ln.line_net < 0:
            pu = f"{pu}-"
            tot = f"{tot}-"
        table_data.append(
            [
                Paragraph(_pdf_line_description(ln.description), desc_cell),
                pu,
                _qty_str(ln.quantity),
                tot,
            ]
        )

    col_widths = [83 * mm, 28 * mm, 12 * mm, 20 * mm]
    lines_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    lines_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("ALIGN", (2, 1), (2, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    story.append(lines_table)
    story.append(Spacer(1, 2 * mm))

    # Per l'export il totale è l'importo pagato, senza scorporo IVA.
    grand_total = doc.total_gross if doc.total_gross else doc.total_net
    totals = Table(
        [["", "", text.total_gross, _fmt_eur(grand_total)]],
        colWidths=col_widths,
    )
    totals.setStyle(
        TableStyle(
            [
                ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (2, 0), (3, -1), "RIGHT"),
            ]
        )
    )
    story.append(totals)
    story.append(Spacer(1, 6 * mm))
    _append_export_declaration(story)


def _append_export_declaration(story: list) -> None:
    """Dichiarazione dell'esportatore in calce alle ricevute extra-UE."""
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, Spacer

    base = getSampleStyleSheet()["Normal"]
    decl = ParagraphStyle("export_decl", parent=base, fontSize=9, leading=12)
    foot = ParagraphStyle(
        "export_decl_foot", parent=base, fontSize=8, leading=10,
        fontName="Helvetica-Oblique",
    )
    story.append(
        Paragraph(
            "The Exporter of the products covered by this document declares that, "
            "except where otherwise clearly indicated, these products are of "
            "*......<b>Italian</b>......origin\"",
            decl,
        )
    )
    story.append(Spacer(1, 1.5 * mm))
    story.append(
        Paragraph(
            "- I declare that all the information contained in this invoice "
            "to be true and correct",
            decl,
        )
    )
    story.append(Spacer(1, 1.5 * mm))
    story.append(
        Paragraph("* Specificare se sono di origine italiana / comunitaria", foot)
    )


def _build_footer_html(doc: ReceiptDocument, text, issuer, marketplace: bool) -> str:
    """Blocco pagamento + footer legale, come unico paragrafo (righe con <br/>)."""
    parts: list[str] = [
        f"<b>{text.payment_term_label}</b> {text.payment_term_value}",
        f"<b>{text.due_date_label}</b> {doc.order_date_display}",
        "",
    ]
    if marketplace:
        parts.append(text.marketplace_note)
    else:
        parts.extend(
            [
                text.bank_intro,
                f"{text.bank_name_label}: {issuer.bank_name}",
                f"{text.bank_account_label}: {issuer.bank_account}",
                f"{text.bank_branch_label}: {issuer.bank_branch}",
                f"{text.bank_iban_label}: {issuer.bank_iban}",
                f"{text.bank_bic_label}: {issuer.bank_bic}",
            ]
        )
    parts.append("")
    parts.append(FORFETTARIO_FOOTER_IT)
    parts.append("")
    parts.append("")
    parts.append(issuer.footer_legal)
    return "<br/>".join(parts)


_FREE_EXPORT_BULLETS = (
    "non rientra nell'elenco dei beni come da Regolamento (CEE) n. 1183/2007 del "
    "Consiglio del 18 Settembre 2007, che modifica e aggiorna il Regolamento (CE) "
    "n. 1334/2000 che istituisce un regime comunitario di controllo delle "
    "esportazioni di prodotti e tecnologie a duplice uso (DUAL USE)",
    "non rientra nell'elenco dei beni come da Regolamento (CEE) n. 338/97 del "
    "Consiglio del 9 Dicembre 1996, relativo alla protezione di specie della flora "
    "e della fauna selvatiche mediante il controllo del loro commercio "
    "(CONVENZIONE DI WASHINGTON - CITES)",
    "non rientra nell'elenco dei beni come da Regolamento (CEE) n. 3911/92 del "
    "Consiglio del 9 Dicembre 1992, relativo all'esportazione di beni culturali",
    "non rientra nell'elenco dei beni come da Regolamento (CEE) n. 1236/2005 del "
    "Consiglio del 27 Giugno 2005, relativo al commercio di determinate merci che "
    "potrebbero essere utilizzate per la pena di morte, per la tortura o per altri "
    "trattamenti o pene crudeli, inumani o degradanti",
)


def _append_free_export_declaration_page(story: list) -> None:
    """Pagina con la «Dichiarazione di libera esportazione» (allegato extra-UE)."""
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import PageBreak, Paragraph, Spacer

    base = getSampleStyleSheet()["Normal"]
    title = ParagraphStyle(
        "decl_title", parent=base, fontSize=13, leading=16,
        fontName="Helvetica-Bold", spaceAfter=8,
    )
    body = ParagraphStyle("decl_body", parent=base, fontSize=10, leading=14)
    bullet = ParagraphStyle(
        "decl_bullet", parent=base, fontSize=10, leading=14,
        leftIndent=10, spaceBefore=4,
    )

    story.append(PageBreak())
    story.append(Paragraph("DICHIARAZIONE DI LIBERA ESPORTAZIONE", title))
    story.append(Paragraph("Non è vincolata a licenze di esportazione e quindi:", body))
    story.append(Spacer(1, 2 * mm))
    for b in _FREE_EXPORT_BULLETS:
        story.append(Paragraph("- " + b, bullet))
    story.append(Spacer(1, 12 * mm))
    story.append(Paragraph("In fede", body))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("TIMBRO E FIRMA LEGGIBILE", body))
    story.append(Paragraph("_________________________", body))


def write_receipt_pdf_2026(path: Path, doc: ReceiptDocument) -> None:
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
    text = receipt_text(
        doc.lang,
        country=doc.billing_country,
        document_kind=doc.document_kind,
    )
    styles = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=styles["Normal"], fontSize=9, leading=11)
    bold = ParagraphStyle("bold", parent=small, fontName="Helvetica-Bold")
    desc_cell = ParagraphStyle(
        "desc_cell",
        parent=styles["Normal"],
        fontSize=8,
        leading=9,
        wordWrap="CJK",
    )
    party_w = _PARTY_COL_MM * mm

    pay_label = (doc.payment_display or "").strip() or "—"

    story: list = []

    brand_style = ParagraphStyle(
        "nixxis_brand",
        parent=styles["Normal"],
        fontSize=20,
        fontName="Helvetica-Bold",
        leading=22,
    )
    doc_number = (doc.document_number_display or "").strip() or str(doc.regiva_number)
    meta_rows: list[list] = [
        [text.meta_receipt, doc_number, text.meta_date, doc.order_date_display],
        [text.meta_paid_with, pay_label, text.meta_order, doc.order_label],
    ]
    if doc.document_kind == "invoice":
        meta_rows.append(
            [
                text.meta_regiva_ref,
                format_invoice_regiva_reference(doc.regiva_number, doc.regiva_year),
                "",
                "",
            ]
        )
    meta = Table(
        meta_rows,
        colWidths=[28 * mm, 52 * mm, 22 * mm, 58 * mm],
    )
    meta.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    meta_block = Table([[meta, ""]], colWidths=[party_w, party_w])
    meta_block.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(Paragraph("NIXXIS", brand_style))
    story.append(Spacer(1, 7 * mm))
    story.append(meta_block)
    story.append(Spacer(1, 4 * mm))

    issuer_html = (
        f"{issuer.legal_name}<br/>{issuer.address_line}<br/>{issuer.city_line}"
        f"<br/>{text.issuer_email_label}: {issuer.email}"
        f"<br/>{text.vat_label}: {issuer.vat_number}"
    )
    cust_lines = _customer_lines_for_pdf(doc.customer_lines)
    customer_html = "<br/>".join(cust_lines)
    vat_val = (doc.customer_vat or "").strip()
    if vat_val:
        customer_html += f"<br/>{text.vat_label}: {vat_val}"
    elif not is_switzerland(doc.billing_country):
        customer_html += f"<br/>{text.vat_label}:<br/>"
    pec_val = (doc.customer_pec or "").strip()
    if pec_val:
        customer_html += f"<br/>PEC: {pec_val}"
    sdi_val = (doc.customer_codice_univoco or "").strip()
    if sdi_val:
        customer_html += f"<br/>Codice univoco: {sdi_val}"

    parties = Table(
        [
            [
                Paragraph(f"<b>{text.party_from}</b>", bold),
                Paragraph(f"<b>{text.party_billed_to}</b>", bold),
            ],
            [
                Paragraph(issuer_html, small),
                Paragraph(customer_html, small),
            ],
        ],
        colWidths=[party_w, party_w],
    )
    parties.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(parties)
    story.append(Spacer(1, 5 * mm))

    if doc.show_vat:
        _append_lines_with_vat(story, doc, text, desc_cell)
    else:
        _append_lines_no_vat(story, doc, text, desc_cell)

    # Blocco pagamento + footer NIXXIS: disegnato in fondo alla pagina (vedi sotto).
    pay = pay_label
    marketplace = pay and pay not in ("—", "Bonifico", "Contrassegno")
    footer_para = Paragraph(_build_footer_html(doc, text, issuer, marketplace), small)

    margin = 15 * mm
    content_width = A4[0] - 2 * margin
    _, footer_h = footer_para.wrap(content_width, A4[1])
    # Riserva spazio in basso così il contenuto non si sovrappone al footer.
    bottom_margin = margin + footer_h + 4 * mm

    # Pagina aggiuntiva con la dichiarazione di libera esportazione (solo extra-UE).
    if not doc.show_vat:
        _append_free_export_declaration_page(story)

    def _draw_footer(canvas, _doc) -> None:
        footer_para.wrapOn(canvas, content_width, A4[1])
        footer_para.drawOn(canvas, margin, margin)

    def _no_footer(canvas, _doc) -> None:
        return None

    pdf = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=bottom_margin,
    )
    pdf.build(story, onFirstPage=_draw_footer, onLaterPages=_no_footer)
