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
_SALDO = re.compile(
    r"^(\d{2}\s+\d{2}\s+\d{2})\s+SALDO\s.+?\s+([\d\.]+,\d{2})\s*$",
    re.IGNORECASE,
)


def _classify_debit_credit(description: str, amount: float) -> tuple[float | None, float | None]:
    d = description.strip().upper()
    if d.startswith("SALDO"):
        return None, None
    # Entrate (incassi)
    if d.startswith("BONIFICO DALL'ESTERO") or d.startswith("BONIFICO DA "):
        return None, amount
    # Uscite tipiche
    if d.startswith("BONIFICO A "):
        return amount, None
    if d.startswith("COMMISSIONI"):
        return amount, None
    if d.startswith("PAGAMENTO POS") or d.startswith("PAGAMENTO VISA") or d.startswith(
        "PAGAMENTO SORGENIA"
    ):
        return amount, None
    if d.startswith("PAGAMENTO PAYPAL"):
        return amount, None
    if d.startswith("PAGAMENTO ") and "SHOPIFY" in d:
        return amount, None
    if "VALORI BOLLATI" in d or "SPESE TENUTA" in d or "QUOTA BANCOMAT" in d:
        return amount, None
    if d.startswith("PAGAMENTO ") and not d.startswith("PAGAMENTO VISA"):
        return amount, None
    # default: tratta come uscita se contiene PAGAMENTO
    if "PAGAMENTO" in d[:20]:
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
        if not m:
            m = _MOVEMENT_COMPACT.match(line)
            compact = m is not None
        if not m:
            print("[bank-parse] skip: regex no-match")
            continue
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
