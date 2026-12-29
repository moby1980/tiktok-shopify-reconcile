"""Copia di cortesia in PDF. L'originale è l'XML trasmesso allo SDI."""
from __future__ import annotations

from io import BytesIO
from xml.sax.saxutils import escape

from . import documento as T


def _eur(x) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _it(d: str) -> str:
    return "/".join(reversed((d or "").split("-")))


def crea(s: dict, f: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    st = getSampleStyleSheet()
    p = lambda t, stile="Normal": Paragraph(escape(T.latino(t, 2000)), st[stile])
    c = T.calcola(f["righe"], bool(f["ivati"]))
    cliente = f"{f['nome']} {f['cognome']}" if f["privato"] else f["denominazione"]
    noi = [p(s["azienda_denominazione"], "Heading3"),
           p(f"{s['azienda_indirizzo']} {s['azienda_numero_civico']}, {s['azienda_cap']} {s['azienda_comune']} "
             f"{s['azienda_provincia']}"), p(f"P.IVA {s['azienda_piva']}")]
    loro = [p(cliente, "Heading3"), p(f"{f['indirizzo']}, {f['cap']} {f['comune']} {f['provincia'] or ''}")]
    if f["piva"]:
        loro.append(p(f"P.IVA {f['piva']}"))
    if f["cf"]:
        loro.append(p(f"C.F. {f['cf']}"))
    el = [Table([[noi, loro]], colWidths=[255, 255], style=[("VALIGN", (0, 0), (-1, -1), "TOP")]), Spacer(1, 14),
          p(f"{T.TIPI[f['tipo']]} n. {f['numero']} del {_it(f['data'])}", "Heading2")]
    if f["tipo"] == "TD04":
        el.append(p(f"Riferita alla fattura {f['collegata_numero']} del {_it(f['collegata_data'])}"))
    if f["causale"]:
        el.append(p(f["causale"]))
    el.append(Spacer(1, 8))
    incl = "IVA incl." if f["ivati"] else "IVA escl."
    righe = [["Descrizione", "Q.tà", f"Prezzo {incl}", "IVA", f"Totale {incl}"]]
    righe += [[p(r["descrizione"]), f"{r['quantita']:f}", _eur(r["prezzo"]), f"{r['aliquota']:f}%",
               _eur(T.r2(r["quantita"] * r["prezzo"]))] for r in c["righe"]]
    griglia = [("GRID", (0, 0), (-1, -1), 0.4, colors.lightgrey), ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
               ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "TOP")]
    el += [Table(righe, colWidths=[245, 45, 85, 45, 90], style=TableStyle(griglia), repeatRows=1), Spacer(1, 10)]
    tot = [["Aliquota", "Imponibile", "Imposta"]]
    tot += [[f"{r['aliquota']:f}%", _eur(r["imponibile"]), _eur(r["imposta"])] for r in c["riepiloghi"]]
    tot.append(["Totale EUR", "", _eur(c["totale"])])
    el += [Table(tot, colWidths=[90, 90, 90], hAlign="RIGHT", style=TableStyle(griglia)), Spacer(1, 16),
           p("Copia di cortesia priva di valore fiscale. La fattura elettronica originale è trasmessa al Sistema di "
             "Interscambio ed è disponibile nell'area riservata dell'Agenzia delle Entrate.")]
    buf = BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=42, rightMargin=42, topMargin=42, bottomMargin=42,
                      title=f"{T.TIPI[f['tipo']]} {f['numero']}").build(el)
    return buf.getvalue()
