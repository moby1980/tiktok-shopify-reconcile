"""Suggerimenti ordine Shopify per bonifici in entrata non abbinate."""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from datetime import date, timedelta
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table

# Nome/i del titolare del conto. Un bonifico in entrata «DA <titolare>» è tipicamente
# un pagamento cliente ricevuto dal titolare e poi «girato» sul conto aziendale: in
# quel caso il nome ordinante è il titolare, non il cliente, quindi non va usato per
# il confronto col nome dell'ordine (match solo per importo + data).
# Configurabile via env BANK_OWNER_NAMES (nomi separati da virgola).
_DEFAULT_OWNER_NAMES = "BIANCHI ENRICO"

# Bonifici piattaforma (PayPal, Stripe, …): non sono pagamenti cliente privato.
_PLATFORM_MARKERS = (
    "PAYPAL",
    "STRIPE",
    "GOOGLE",
    "SHOPIFY",
    "TIKTOK",
    "KLARNA",
    "AMAZON",
    "CRONO S.R.L",
)

# Nota: usiamo il matching *greedy* (``.+``) così da agganciare l'ultimo « DA »
# come separatore verso il codice banca. Questo gestisce sia i codici banca corti
# (es. « DA BPM ») sia i cognomi che contengono "da" (es. « MARIA DA SILVA »).
_RE_BONIFICO_SPACED = re.compile(
    r"^BONIFICO\s+DA\s+(.+)\s+DA\s+[A-Z0-9]{2,}",
    re.IGNORECASE,
)
_RE_BONIFICO_COMPACT = re.compile(
    r"^BONIFICODA(.+)DA[A-Z0-9]{2,}",
    re.IGNORECASE,
)
# Bonifico estero: «BONIFICO DALL'ESTERO <ordinante> DA <BIC> URI».
_RE_ESTERO_SPACED = re.compile(
    r"^BONIFICO\s+DALL['\u2019]?\s*ESTERO\s+(.+)\s+DA\s+[A-Z0-9]{2,}",
    re.IGNORECASE,
)
_RE_ESTERO_COMPACT = re.compile(
    r"^BONIFICODALL['\u2019]?ESTERO(.+?)DA[A-Z0-9]{2,}",
    re.IGNORECASE,
)


def _normalize_name(text: str) -> str:
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^A-Za-z0-9 ]+", " ", s)
    return " ".join(s.upper().split())


def _name_tokens(text: str) -> set[str]:
    return {t for t in _normalize_name(text).split() if len(t) >= 2}


def is_google_bank_transfer(description: object) -> bool:
    """Bonifico Google Ads / Ireland: gestito a parte, non in diff vendite."""
    return "GOOGLE" in str(description or "").upper()


def is_platform_incoming_bonifico(description: object) -> bool:
    """True se bonifico in entrata da piattaforma (PayPal/Stripe/Google/…).

    Sono i payout normalmente riconciliati via matching payout; qui servono per
    evidenziare quelli rimasti *non* riconciliati (da gestire a mano).
    """
    raw = str(description or "").strip()
    if not raw:
        return False
    compact = re.sub(r"\s+", "", raw).upper()
    if not compact.startswith("BONIFICO") or compact.startswith("BONIFICOA"):
        return False
    upper = raw.upper()
    return any(marker in upper for marker in _PLATFORM_MARKERS)


def is_private_incoming_bonifico(description: object) -> bool:
    """True se descrizione banca è bonifico in entrata da persona/azienda (non piattaforma)."""
    raw = str(description or "").strip()
    if not raw:
        return False
    compact = re.sub(r"\s+", "", raw).upper()
    if not compact.startswith("BONIFICO"):
        return False
    if compact.startswith("BONIFICOA"):
        return False
    # I bonifici esteri privati (es. cliente che paga da banca estera) sono validi:
    # le piattaforme (PayPal/Stripe/…) restano escluse dai _PLATFORM_MARKERS sotto.
    # NB: «BONIFICODALL'ESTERO…» inizia comunque con «BONIFICODA».
    if not (compact.startswith("BONIFICODA") or " BONIFICO DA " in f" {raw.upper()} "):
        return False
    upper = raw.upper()
    return not any(marker in upper for marker in _PLATFORM_MARKERS)


def extract_bonifico_payer_name(description: object) -> str:
    """Estrae il nome ordinante da «BONIFICO [DALL'ESTERO] DA … DA BIC …»."""
    raw = str(description or "").strip()
    if not raw:
        return ""
    spaced = re.sub(r"\s+", " ", raw).strip()
    # I pattern estero vanno provati prima: la forma « DA » interna dei domestici
    # non deve agganciare erroneamente il bonifico estero.
    for rx in (_RE_ESTERO_SPACED, _RE_BONIFICO_SPACED):
        m = rx.match(spaced)
        if m:
            return m.group(1).strip()
    compact = re.sub(r"\s+", "", spaced).upper()
    for rx in (_RE_ESTERO_COMPACT, _RE_BONIFICO_COMPACT):
        m = rx.match(compact)
        if m:
            return m.group(1).strip()
    return ""


def _parse_booking_date(value: object) -> date | None:
    """ISO (yyyy-mm-dd) o data browse IT (dd/mm/yyyy)."""
    s = str(value or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    if len(s) >= 10 and s[2] == "/" and s[5] == "/":
        try:
            return date(int(s[6:10]), int(s[3:5]), int(s[0:2]))
        except ValueError:
            return None
    return None


def names_compliant_with_bonifico(payer: str, *order_names: str) -> bool:
    """Confronto token nome bonifico ↔ cliente/destinatario ordine."""
    payer_tokens = _name_tokens(payer)
    payer_compact = _normalize_name(payer).replace(" ", "")
    if not payer_tokens and not payer_compact:
        return False
    for raw in order_names:
        order_tokens = _name_tokens(raw)
        if not order_tokens:
            continue
        common = payer_tokens & order_tokens
        if len(common) >= 2:
            return True
        if len(payer_tokens) == 1 and len(order_tokens) == 1 and common:
            return True
        if payer_tokens and (payer_tokens <= order_tokens or order_tokens <= payer_tokens):
            return True
        if payer_compact and all(t in payer_compact for t in order_tokens):
            return True
        # Un solo token in comune ma "forte" (cognome, lunghezza >= 4): es. un
        # familiare che paga («Biagio Narzisi» → ordine «Cindy Narzisi»). Resta
        # comunque vincolato da importo esatto + finestra data a monte.
        if any(len(t) >= 4 for t in common):
            return True
    return False


def _owner_name_token_sets() -> list[set[str]]:
    """Set di token per ciascun nome titolare configurato (env BANK_OWNER_NAMES)."""
    raw = os.environ.get("BANK_OWNER_NAMES") or _DEFAULT_OWNER_NAMES
    out: list[set[str]] = []
    for part in raw.split(","):
        tokens = _name_tokens(part)
        if tokens:
            out.append(tokens)
    return out


def is_owner_payer(payer: object) -> bool:
    """True se l'ordinante del bonifico è il titolare del conto (pagamento «girato»)."""
    payer_tokens = _name_tokens(str(payer or ""))
    if len(payer_tokens) < 2:
        return False
    for owner_tokens in _owner_name_token_sets():
        if len(owner_tokens) >= 2 and owner_tokens <= payer_tokens:
            return True
    return False


def _shopify_order_date_sql() -> str:
    return "COALESCE(NULLIF(substr(order_date, 1, 10), ''), NULLIF(substr(paid_at, 1, 10), ''))"


def is_bonifico_payment_method(payment_method: object) -> bool:
    """True se payment_method Shopify indica bonifico / bank deposit / manual."""
    pm = str(payment_method or "").lower()
    return (
        "bank deposit" in pm
        or pm == "manual"
        or "bonific" in pm
    )


def bank_row_unmatched_for_bonifico_suggest(
    *,
    description: object,
    credit: object,
    reconcile_ref: object = None,
    shopify_order_labels: object = None,
) -> bool:
    """Bonifico privato in entrata senza match SH: salvato (candidato suggest UI)."""
    if str(shopify_order_labels or "").strip():
        return False
    ref = str(reconcile_ref or "").strip()
    if "SH:" in ref.upper():
        return False
    try:
        credit_f = float(credit or 0)
    except (TypeError, ValueError):
        return False
    return credit_f > 0 and is_private_incoming_bonifico(description)


def suggest_shopify_orders_for_bonifico(
    conn: sqlite3.Connection,
    *,
    credit: object,
    booking_date: object,
    description: object,
    amount_tolerance: float = 0.02,
    day_slack_before: int = 45,
    day_slack_after: int = 7,
    exclude_bank_id: int | None = None,
    assigned_order_ids: set[int] | None = None,
) -> list[dict[str, object]]:
    """
    Ordini Shopify candidati: stesso importo + nome compatibile con descrizione bonifico.
    Solo suggerimento UI; non scrive nel DB.

    Esclude ordini già assegnati ad altre righe banca (``SH:`` / etichette).
    """
    if not is_private_incoming_bonifico(description):
        return []
    try:
        amount = float(credit)
    except (TypeError, ValueError):
        return []
    if amount <= 0:
        return []

    payer = extract_bonifico_payer_name(description)
    if not payer:
        return []

    # Bonifico «girato» dal titolare: il nome ordinante è il titolare, non il
    # cliente, quindi si abbina solo per importo + data (nome non confrontabile).
    owner_forwarded = is_owner_payer(payer)

    bank_d = _parse_booking_date(booking_date)
    if bank_d is None:
        return []

    ensure_shopify_table(conn)
    from tiktok_shopify_reconcile.bank_match import (
        filter_unassigned_shopify_order_ids,
        shopify_order_ids_assigned_on_bank,
    )

    taken = (
        assigned_order_ids
        if assigned_order_ids is not None
        else shopify_order_ids_assigned_on_bank(conn, exclude_bank_id=exclude_bank_id)
    )

    date_expr = _shopify_order_date_sql()
    d_min = (bank_d - timedelta(days=day_slack_before)).isoformat()
    d_max = (bank_d + timedelta(days=day_slack_after)).isoformat()

    rows = conn.execute(
        f"""
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS lbl,
               total_sales,
               substr({date_expr}, 1, 10) AS odt,
               COALESCE(shipping_name, '') AS ship,
               COALESCE(customer_name, '') AS cust
        FROM shopify_orders
        WHERE total_sales IS NOT NULL
          AND ABS(total_sales - ?) <= ?
          AND substr({date_expr}, 1, 10) >= ?
          AND substr({date_expr}, 1, 10) <= ?
          AND TRIM({date_expr}) != ''
        ORDER BY substr({date_expr}, 1, 10) DESC, shopify_order_id DESC
        """,
        (amount, amount_tolerance, d_min, d_max),
    ).fetchall()

    free_ids = set(
        filter_unassigned_shopify_order_ids(
            conn,
            [int(sid) for sid, *_ in rows],
            exclude_bank_id=exclude_bank_id,
            assigned_order_ids=taken,
        )
    )

    out: list[dict[str, object]] = []
    for sid, lbl, total, odt, ship, cust in rows:
        oid = int(sid)
        if oid not in free_ids:
            continue
        display = str(ship or "") or str(cust or "")
        if not owner_forwarded and not names_compliant_with_bonifico(
            payer, str(ship or ""), str(cust or "")
        ):
            continue
        out.append(
            {
                "shopify_order_id": oid,
                "order_label": str(lbl or ""),
                "customer_name": display,
                "order_date": str(odt or ""),
                "total_sales": float(total) if total is not None else amount,
                "owner_forwarded": owner_forwarded,
            }
        )
    return out


def format_bonifico_order_suggestion(candidates: list[dict[str, object]]) -> str | None:
    """Testo compatto per hint sotto reg PN (es. ``#2097`` o ``#2097 · VS-1013``)."""
    if not candidates:
        return None
    labels: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        lbl = str(c.get("order_label") or "").strip()
        if not lbl or lbl in seen:
            continue
        seen.add(lbl)
        labels.append(lbl)
    if not labels:
        return None
    return " · ".join(labels)


def _regiva_display_for_order_label(
    conn: sqlite3.Connection,
    order_label: object,
) -> str | None:
    """Reg PN solo per etichetta ordine esatta (es. #2097), non prefissi di altri ordini."""
    from tiktok_shopify_reconcile.receipt_archive_import import format_regiva_pn

    lbl = str(order_label or "").strip()
    if not lbl:
        return None
    row = conn.execute(
        """
        SELECT regiva_number, COALESCE(payment_prefix, '')
        FROM receipt_regiva_index
        WHERE TRIM(order_label) = ? OR order_label GLOB ?
        ORDER BY CASE WHEN TRIM(order_label) = ? THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (lbl, f"{lbl}*", lbl),
    ).fetchone()
    if row:
        return format_regiva_pn(row[1], row[0])
    rec = conn.execute(
        """
        SELECT r.regiva_number
        FROM receipts r
        LEFT JOIN shopify_orders s ON s.shopify_order_id = r.shopify_order_id
        WHERE TRIM(COALESCE(r.order_name, s.order_label, s.order_name, '')) = ?
           OR TRIM(COALESCE(r.order_name, s.order_label, s.order_name, '')) GLOB ?
        ORDER BY CASE
          WHEN TRIM(COALESCE(r.order_name, s.order_label, s.order_name, '')) = ? THEN 0
          ELSE 1
        END
        LIMIT 1
        """,
        (lbl, f"{lbl}*", lbl),
    ).fetchone()
    if rec:
        return format_regiva_pn("", rec[0])
    return None


def regiva_suggest_for_bonifico_candidates(
    conn: sqlite3.Connection,
    candidates: list[dict[str, object]],
) -> str | None:
    """Reg IVA da indice ricevute archiviate (solo se registrata; solo UI)."""
    if not candidates:
        return None
    from tiktok_shopify_reconcile.receipt_archive_import import (
        format_regiva_pn,
        regiva_index_by_shopify_ids,
        suggest_regiva_for_bank_row,
    )

    labels = "|".join(
        lbl
        for lbl in dict.fromkeys(
            str(c.get("order_label") or "").strip() for c in candidates
        )
        if lbl
    )
    oids: list[int] = []
    for c in candidates:
        try:
            oid = int(c.get("shopify_order_id"))
        except (TypeError, ValueError):
            continue
        if oid not in oids:
            oids.append(oid)

    reconcile_ref = "|".join(f"SH:{oid}" for oid in oids) if oids else None
    suggested = suggest_regiva_for_bank_row(
        conn,
        reconcile_ref=reconcile_ref,
        shopify_order_labels=labels or None,
    )
    if suggested:
        return suggested

    for oid in oids:
        info = regiva_index_by_shopify_ids(conn, [oid]).get(oid)
        if info:
            return format_regiva_pn(info.get("payment_prefix"), info["regiva_number"])

    for c in candidates:
        lbl = str(c.get("order_label") or "").strip()
        if lbl:
            by_lbl = _regiva_display_for_order_label(conn, lbl)
            if by_lbl:
                return by_lbl

    return None


def bonifico_suggestion_detail(
    candidates: list[dict[str, object]],
    *,
    payer: str = "",
    regiva_display: str = "",
) -> str:
    parts: list[str] = []
    if payer:
        parts.append(f"Bonifico da: {payer}")
    if any(c.get("owner_forwarded") for c in candidates):
        parts.append("(girato dal titolare · match per importo/data)")
    if regiva_display:
        parts.append(f"reg PN: {regiva_display.replace('|', ' · ')}")
    for c in candidates[:5]:
        lbl = c.get("order_label")
        cust = c.get("customer_name")
        odt = c.get("order_date")
        amt = c.get("total_sales")
        line = f"{lbl}"
        if cust:
            line += f" ({cust})"
        if odt:
            line += f" · {odt}"
        if amt is not None:
            line += f" · €{float(amt):.2f}"
        parts.append(line)
    if len(candidates) > 5:
        parts.append(f"… +{len(candidates) - 5} altri")
    return " — ".join(parts)


def merge_sh_into_reconcile_ref(
    existing: object, shopify_order_ids: list[int]
) -> str:
    """Unisce ``SH:<id>`` a ``reconcile_ref`` preservando PN:/altri segmenti."""
    parts = [p.strip() for p in str(existing or "").split("|") if p.strip()]
    kept: list[str] = []
    have_sh: set[int] = set()
    for p in parts:
        up = p.upper()
        if up.startswith("SH:") and p[3:].strip().isdigit():
            oid = int(p[3:].strip())
            if oid in have_sh:
                continue
            have_sh.add(oid)
            kept.append(f"SH:{oid}")
        else:
            kept.append(p)
    for oid in shopify_order_ids:
        oid_i = int(oid)
        if oid_i in have_sh:
            continue
        have_sh.add(oid_i)
        kept.append(f"SH:{oid_i}")
    return "|".join(kept)


def confirm_bonifico_order_suggestion(
    db_path: Path,
    bank_id: int,
    shopify_order_id: int,
) -> str:
    """Accetta il suggest: scrive ``SH:`` + labels sulla riga banca.

    Preserva eventuali ``PN:`` già presenti. Propaga ``reg_iva`` banca → ordine
    se valorizzato. Ritorna l'etichetta ordine collegata.
    """
    from tiktok_shopify_reconcile.bank_match import shopify_order_ids_from_reconcile_ref
    from tiktok_shopify_reconcile.receipt_archive_import import (
        sync_shopify_orders_reg_pn_from_statement,
    )
    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        row = conn.execute(
            """
            SELECT id, booking_date, credit, description, reconcile_ref,
                   shopify_order_labels, TRIM(COALESCE(reg_iva, ''))
            FROM bank_transactions WHERE id = ?
            """,
            (int(bank_id),),
        ).fetchone()
        if not row:
            raise ValueError("Movimento banca non trovato.")
        _bid, booking_date, credit, description, old_ref, old_labels, reg_iva = row
        oid = int(shopify_order_id)
        already = set(shopify_order_ids_from_reconcile_ref(old_ref))
        if oid in already:
            ord_row = conn.execute(
                """
                SELECT COALESCE(order_label, order_name, '#' || shopify_order_id)
                FROM shopify_orders WHERE shopify_order_id = ?
                """,
                (oid,),
            ).fetchone()
            return str(ord_row[0]) if ord_row else f"#{oid}"

        candidates = suggest_shopify_orders_for_bonifico(
            conn,
            credit=credit,
            booking_date=booking_date,
            description=description,
            exclude_bank_id=int(bank_id),
        )
        cand_ids = {int(c["shopify_order_id"]) for c in candidates}
        if oid not in cand_ids:
            raise ValueError(
                "Ordine non tra i suggerimenti attuali (importo/data/nome o già assegnato)."
            )

        new_ref = merge_sh_into_reconcile_ref(old_ref, [oid])
        ord_row = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(order_label), ''),
                            NULLIF(TRIM(order_name), ''),
                            '#' || shopify_order_id)
            FROM shopify_orders WHERE shopify_order_id = ?
            """,
            (oid,),
        ).fetchone()
        new_label = str(ord_row[0]) if ord_row else f"#{oid}"

        label_parts = [
            p.strip()
            for p in str(old_labels or "").replace(",", "|").split("|")
            if p.strip()
        ]
        if new_label not in label_parts:
            label_parts.append(new_label)
        labels_joined = "|".join(label_parts)

        conn.execute(
            """
            UPDATE bank_transactions
            SET reconcile_ref = ?, shopify_order_labels = ?
            WHERE id = ?
            """,
            (new_ref, labels_joined, int(bank_id)),
        )
        if reg_iva:
            sync_shopify_orders_reg_pn_from_statement(
                conn,
                table="bank_transactions",
                tx_id=int(bank_id),
                reg_pn=str(reg_iva),
            )
        conn.commit()
        return new_label
    finally:
        conn.close()
