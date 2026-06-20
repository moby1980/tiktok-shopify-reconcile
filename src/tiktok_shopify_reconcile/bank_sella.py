from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass
class BankMovement:
    booking_date: str  # YYYY-MM-DD
    value_date: str  # YYYY-MM-DD
    description: str
    debit: float | None
    credit: float | None


def _parse_it_amount(s: str) -> float:
    s = s.strip().replace(".", "").replace(",", ".")
    return float(s)


def _dd_mm_yy_to_iso(chunk: str) -> str:
    parts = chunk.split()
    if len(parts) != 3:
        raise ValueError(f"bad date chunk: {chunk!r}")
    d, m, y = parts
    yy = int(y)
    year = 2000 + yy if yy < 70 else 1900 + yy
    return f"{year:04d}-{int(m):02d}-{int(d):02d}"


_MOVEMENT2 = re.compile(
    r"^(\d{2}\s+\d{2}\s+\d{2})\s+(\d{2}\s+\d{2}\s+\d{2})\s+(.+?)\s+([\d\.]+,\d{1,2})\s*$"
)
_MOVEMENT_COMPACT = re.compile(r"^(\d{6})\s+(\d{6})\s+(.+?)\s+([\d\.]+,\d{1,2})\s*$")
# Pagine 2+ PDF Sella: «13 03 25 13 03 25 DESCRIZIONE 85,82 128» (numero pagina opzionale)
_MOVEMENT_SPACED = re.compile(
    r"^(\d{2})\s+(\d{2})\s+(\d{2})\s+(\d{2})\s+(\d{2})\s+(\d{2})\s+(.+?)\s+([\d\.]+,\d{1,2})(?:\s+\d+)?\s*$",
    re.IGNORECASE,
)
_SALDO = re.compile(
    r"^(\d{2}\s+\d{2}\s+\d{2})\s+SALDO\s.+?\s+([\d\.]+,\d{2})\s*$",
    re.IGNORECASE,
)


def _desc_key(description: str) -> str:
    """Normalizza la descrizione: il PDF Sella spesso concatena le parole senza spazi."""
    return re.sub(r"\s+", "", (description or "").strip().upper())


def _classify_debit_credit(description: str, amount: float) -> tuple[float | None, float | None]:
    d = _desc_key(description)
    if d.startswith("SALDO"):
        return None, None
    # Entrate (incassi)
    if d.startswith("BONIFICODALL'ESTERO") or d.startswith("BONIFICODA"):
        return None, amount
    # Uscite tipiche
    if d.startswith("BONIFICOA"):
        return amount, None
    if d.startswith("TRASFERIM") and "ALL'ESTERO" in d:
        return amount, None
    if "CASSAAUTOMATICA" in d or ("CASSA" in d and "AUTOMATICA" in d and "ATM" in d):
        return amount, None
    if d.startswith("COMMISSIONI") or d.startswith("COMMISSIONE"):
        return amount, None
    if (
        d.startswith("PAGAMENTOPOS")
        or d.startswith("PAGAMENTOVISA")
        or d.startswith("PAGAMENTOSORGENIA")
    ):
        return amount, None
    if d.startswith("PAGAMENTOPAYPAL"):
        return amount, None
    if d.startswith("PAGAMENTO") and "SHOPIFY" in d:
        return amount, None
    if (
        "VALORIBOLLATI" in d
        or "SPESETENUTA" in d
        or "SPESETENUTADELCONTO" in d
        or "QUOTABANCOMAT" in d
        or "CANONEDELCONTO" in d
    ):
        return amount, None
    if d.startswith("PAGAMENTO") and not d.startswith("PAGAMENTOVISA"):
        return amount, None
    if "PAGAMENTO" in d[:24]:
        return amount, None
    return None, amount


def parse_sella_statement_text(full_text: str) -> list[BankMovement]:
    """Parse movimenti from extracted PDF text (all pages concatenated)."""
    lines = full_text.splitlines()
    started = False
    out: list[BankMovement] = []
    for raw in lines:
        line = raw.strip()
        print(f"[bank-parse] raw={raw!r} stripped={line!r}")
        line_norm = re.sub(r"\s+", "", line).upper()
        if not line:
            print("[bank-parse] skip: empty line")
            continue
        if "RIEPILOGOMOVIMENTI" in line_norm:
            started = True
            print("[bank-parse] marker found: RIEPILOGO MOVIMENTI")
            continue
        if not started:
            print("[bank-parse] skip: before movement section")
            continue
        if line.upper().startswith("DATA") and "CONTABILE" in line.upper():
            print("[bank-parse] skip: table header")
            continue
        if "SALDO FINALE" in line.upper() or "SALDO INIZIALE" in line.upper():
            m0 = _SALDO.match(line)
            if m0:
                print("[bank-parse] skip: saldo row")
                continue
        if "L'IMPORTO INIZIALE" in line.upper() or "COMUNICAZIONI" in line.upper():
            print("[bank-parse] stop: footer section reached")
            break

        m = _MOVEMENT2.match(line)
        compact = False
        spaced = False
        if not m:
            m = _MOVEMENT_COMPACT.match(line)
            compact = m is not None
        if not m:
            m = _MOVEMENT_SPACED.match(line)
            spaced = m is not None
        if not m:
            print("[bank-parse] skip: regex no-match")
            continue
        if spaced:
            d1, m1, y1, d2, m2, y2, desc, amt_raw = m.groups()
            dc_raw = f"{d1} {m1} {y1}"
            vv_raw = f"{d2} {m2} {y2}"
        else:
            dc_raw, vv_raw, desc, amt_raw = m.groups()
        try:
            amt = _parse_it_amount(amt_raw)
        except ValueError:
            print(f"[bank-parse] skip: bad amount {amt_raw!r}")
            continue
        desc = desc.strip()
        debit, credit = _classify_debit_credit(desc, amt)
        if debit is None and credit is None:
            print("[bank-parse] skip: saldo/no-op classification")
            continue
        try:
            if compact:
                bd = _dd_mm_yy_to_iso(f"{dc_raw[:2]} {dc_raw[2:4]} {dc_raw[4:6]}")
                vd = _dd_mm_yy_to_iso(f"{vv_raw[:2]} {vv_raw[2:4]} {vv_raw[4:6]}")
            else:
                bd = _dd_mm_yy_to_iso(dc_raw)
                vd = _dd_mm_yy_to_iso(vv_raw)
        except ValueError:
            print(f"[bank-parse] skip: bad date dc={dc_raw!r} vv={vv_raw!r}")
            continue
        out.append(
            BankMovement(
                booking_date=bd,
                value_date=vd,
                description=desc,
                debit=debit,
                credit=credit,
            )
        )
        print(
            f"[bank-parse] ok: booking_date={bd} value_date={vd} "
            f"description={desc!r} debit={debit} credit={credit}"
        )
    return out


def extract_pdf_text(path: str | Path) -> str:
    import pdfplumber

    chunks: list[str] = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            t = page.extract_text() or ""
            chunks.append(t)
    return "\n".join(chunks)


def parse_sella_statement_pdf(path: str | Path) -> list[BankMovement]:
    return parse_sella_statement_text(extract_pdf_text(path))
