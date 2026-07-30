"""Incasso banca / PayPal per browse ordini Shopify (colonna Incasso, filtro senza incasso).

Regole browse / incasso (fase 2a):
- Ordini a totale zero: nascosti di default in browse; esclusi da contatore/filtro/highlight senza incasso.
- Ordini annullati (voided/cancelled): visibili in browse ma esclusi da gestione incasso.
- Ordini zero senza spedizione: tipici ebook/virtuali; non entrano in incasso (coperti dal filtro totale zero).
- Rimborsi (refunded): da trattare in un passo successivo; non inclusi in questa fase.

Senza incasso (fase 2b — solo bonifico):
- Solo ordini con metodo bonifico/manual/bank deposit pagati, in attesa di conferma banca.
- Confermato (escluso da senza incasso): reg PN su ordine o riga banca con SH:<id> salvato;
  oppure SH:<id> + reg PN su banca; PayPal / Shopify Payments / TikTok-Klarna con traccia banca.
- Suggerimento bonifico (~ bonifico?) senza associazione salvata → ancora senza incasso.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from tiktok_shopify_reconcile.bank_bonifico_suggest import (
    bank_row_unmatched_for_bonifico_suggest,
    bonifico_suggestion_detail,
    extract_bonifico_payer_name,
    is_bonifico_payment_method,
    is_private_incoming_bonifico,
    names_compliant_with_bonifico,
    suggest_shopify_orders_for_bonifico,
)
from tiktok_shopify_reconcile.bank_match import parse_shopify_payout_ids
from tiktok_shopify_reconcile.database import quote_ident


def is_paypal_payment_method(payment_method: object) -> bool:
    return "paypal" in str(payment_method or "").lower()


_ZERO_TOTAL_EPS = 0.005


def is_shopify_order_effectively_zero(total_sales: object) -> bool:
    if total_sales is None:
        return True
    try:
        return abs(float(total_sales)) <= _ZERO_TOTAL_EPS
    except (TypeError, ValueError):
        return True


def is_shopify_order_cancelled(*, financial_status: object) -> bool:
    fs = str(financial_status or "").strip().lower()
    return fs in ("voided", "cancelled")


def is_shopify_zero_virtual_no_shipping(
    *,
    total_sales: object,
    shipping_amount: object = None,
    shipping_method: object = None,
) -> bool:
    """Ordine a zero senza spedizione (ebook / prodotto virtuale tipico)."""
    if not is_shopify_order_effectively_zero(total_sales):
        return False
    if shipping_amount is not None:
        try:
            if abs(float(shipping_amount)) > _ZERO_TOTAL_EPS:
                return False
        except (TypeError, ValueError):
            pass
    if str(shipping_method or "").strip():
        return False
    return True


def is_shopify_order_relevant_for_incasso(row: dict[str, object]) -> bool:
    if is_shopify_order_cancelled(financial_status=row.get("financial_status")):
        return False
    if is_shopify_order_effectively_zero(row.get("total_sales")):
        return False
    return True


def is_shopify_order_eligible_for_receipt(row: dict[str, object]) -> bool:
    """Ordini ammessi a ricevuta REGIVA (esclusi annullati e a totale zero)."""
    return is_shopify_order_relevant_for_incasso(row)


def is_shopify_order_paid(*, financial_status: object, paid_at: object) -> bool:
    fs = str(financial_status or "").strip().lower()
    if fs in ("voided", "refunded", "cancelled"):
        return False
    if fs in ("paid", "partially_paid"):
        return True
    return bool(str(paid_at or "").strip())


def _date_it(value: object) -> str:
    s = str(value or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    if len(s) >= 10 and s[2] == "/" and s[5] == "/":
        return s[:10]
    return s


def _amount_eur(value: object) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _trimmed(value: object) -> str:
    return str(value or "").strip()


def _order_reg_iva_set(row: dict[str, object]) -> bool:
    return bool(_trimmed(row.get("reg_iva")))


def _sh_ref_matches_order(reconcile_ref: object, shopify_order_id: int) -> bool:
    ref = str(reconcile_ref or "").strip()
    if not ref:
        return False
    token = f"SH:{shopify_order_id}"
    for part in ref.split("|"):
        if part.strip().upper() == token.upper():
            return True
    return False


@dataclass(frozen=True)
class BankIncassoHit:
    bank_id: int
    booking_date: str
    credit: float | None
    kind: str  # sh_bank | sp_payout | recon_bank | tt_kl_bank


def _bonifico_confirmed_for_order(
    row: dict[str, object],
    *,
    sh_bank_hit: BankIncassoHit | None,
    open_corrispettivo_pn: bool = False,
) -> bool:
    """Bonifico/manual con associazione banca confermata (reg PN o SH: salvato).

    Una nota PN da corrispettivo *aperta* non conta come conferma: il Reg PN
    sull'ordine è solo il collegamento alla nota, non un incasso canale.
    """
    if not is_bonifico_payment_method(row.get("payment_method")):
        return False
    if sh_bank_hit is not None:
        return True
    if open_corrispettivo_pn:
        return False
    if _order_reg_iva_set(row):
        return True
    return False


@dataclass(frozen=True)
class OrderIncassoView:
    kind: str
    label: str
    bank_id: int | None = None
    bank_date: str = ""
    bank_amount: float | None = None
    bonifico_bank_id: int | None = None
    bonifico_detail: str = ""
    has_full_trace: bool = False

    def to_template_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "label": self.label,
            "bank_id": self.bank_id,
            "bank_date": self.bank_date,
            "bank_amount": self.bank_amount,
            "bonifico_bank_id": self.bonifico_bank_id,
            "bonifico_detail": self.bonifico_detail,
            "has_full_trace": self.has_full_trace,
        }


def _bank_hit_label(hit: BankIncassoHit) -> str:
    parts = ["Banca"]
    if hit.booking_date:
        parts.append(hit.booking_date)
    if hit.credit is not None:
        parts.append(f"€{hit.credit:.2f}")
    return " · ".join(parts)


class ShopifyOrderIncassoIndex:
    """Dati precaricati per arricchire un batch di ordini browse."""

    def __init__(self) -> None:
        self._rm_paypal: dict[int, int] = {}
        self._rm_bank: dict[int, BankIncassoHit] = {}
        self._sh_bank: dict[int, BankIncassoHit] = {}
        self._sp_bank: dict[int, BankIncassoHit] = {}
        self._tt_kl_bank: dict[int, BankIncassoHit] = {}
        self._bonifico_hint: dict[int, tuple[int, str]] = {}
        # Note PN da corrispettivo (marker shopify:<id>) → {id, resolved, reg_pn, ...}
        self._pn_by_order: dict[int, dict[str, object]] = {}

    @classmethod
    def load(
        cls,
        conn: sqlite3.Connection,
        order_rows: list[dict[str, object]],
    ) -> ShopifyOrderIncassoIndex:
        idx = cls()
        if not order_rows:
            return idx
        order_ids = [int(r["shopify_order_id"]) for r in order_rows]
        idx._load_reconciliation_matches(conn, order_ids)
        idx._load_sh_bank(conn, order_ids)
        idx._load_sp_bank(conn, order_ids)
        idx._load_tt_kl_bank(conn, order_rows)
        idx._load_bonifico_hints(conn, order_rows)
        idx._load_pn_corrispettivi(conn, order_ids)
        return idx

    def _pn_open(self, oid: int) -> bool:
        pn = self._pn_by_order.get(oid)
        return bool(pn) and not bool(pn.get("resolved"))

    def _pn_resolved(self, oid: int) -> bool:
        pn = self._pn_by_order.get(oid)
        return bool(pn) and bool(pn.get("resolved"))

    def has_canonical_incasso(self, oid: int) -> bool:
        """Incasso via canale (banca SH/SP, PayPal, riconciliazione, …)."""
        if oid in self._rm_paypal:
            return True
        if oid in self._sp_bank or oid in self._rm_bank or oid in self._tt_kl_bank:
            return True
        if oid in self._sh_bank:
            return True
        return False

    def is_pn_giustificato(self, row: dict[str, object]) -> bool:
        """Nota PN risolta, senza traccia canale: storico giustificato."""
        oid = int(row["shopify_order_id"])
        if not self._pn_resolved(oid):
            return False
        if self.has_canonical_incasso(oid):
            return False
        return is_bonifico_payment_method(row.get("payment_method"))

    def _load_pn_corrispettivi(
        self, conn: sqlite3.Connection, order_ids: list[int]
    ) -> None:
        """Carica note PN create da registro corrispettivi (marker ``shopify:<id>``)."""
        import re

        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pn_notes'"
        )
        if cur.fetchone() is None or not order_ids:
            return
        id_set = set(int(x) for x in order_ids)
        rows = conn.execute(
            """
            SELECT id, TRIM(COALESCE(reg_pn, '')), COALESCE(notes, ''),
                   COALESCE(resolved, 0)
            FROM pn_notes
            WHERE notes LIKE '%shopify:%'
            ORDER BY resolved ASC, note_date DESC, id DESC
            """
        ).fetchall()
        for note_id, reg_pn, notes, resolved in rows:
            for m in re.finditer(r"shopify:(\d+)", str(notes or ""), flags=re.I):
                oid = int(m.group(1))
                if oid not in id_set or oid in self._pn_by_order:
                    continue
                self._pn_by_order[oid] = {
                    "id": int(note_id),
                    "reg_pn": str(reg_pn or "").strip(),
                    "notes": str(notes or ""),
                    "resolved": bool(int(resolved or 0)),
                }

    def resolve(self, row: dict[str, object]) -> OrderIncassoView:
        oid = int(row["shopify_order_id"])
        payment_method = row.get("payment_method")
        sh_hit = self._sh_bank.get(oid)
        pn = self._pn_by_order.get(oid)

        if oid in self._rm_paypal or is_paypal_payment_method(payment_method):
            return OrderIncassoView(kind="paypal", label="PayPal", has_full_trace=True)

        for source in (self._sp_bank, self._rm_bank, self._tt_kl_bank):
            hit = source.get(oid)
            if hit is not None:
                return OrderIncassoView(
                    kind=hit.kind,
                    label=_bank_hit_label(hit),
                    bank_id=hit.bank_id,
                    bank_date=hit.booking_date,
                    bank_amount=hit.credit,
                    has_full_trace=True,
                )

        if sh_hit is not None:
            return OrderIncassoView(
                kind=sh_hit.kind,
                label=_bank_hit_label(sh_hit),
                bank_id=sh_hit.bank_id,
                bank_date=sh_hit.booking_date,
                bank_amount=sh_hit.credit,
                has_full_trace=True,
            )

        # Nota corrispettivo risolta → giustificato fuori canale (non «Confermato» banca).
        if pn and bool(pn.get("resolved")) and is_bonifico_payment_method(payment_method):
            reg = str(pn.get("reg_pn") or row.get("reg_iva") or "").strip()
            label = f"Nota PN {reg} · non canale" if reg else "Nota PN · non canale"
            return OrderIncassoView(
                kind="pn_giustificato",
                label=label,
                has_full_trace=False,
            )

        if _bonifico_confirmed_for_order(
            row,
            sh_bank_hit=None,
            open_corrispettivo_pn=self._pn_open(oid),
        ):
            return OrderIncassoView(
                kind="bonifico_confirmed",
                label="Confermato",
                has_full_trace=True,
            )

        if pn and not bool(pn.get("resolved")) and is_bonifico_payment_method(payment_method):
            reg = str(pn.get("reg_pn") or row.get("reg_iva") or "").strip()
            label = f"Nota PN {reg} aperta" if reg else "Nota PN aperta"
            return OrderIncassoView(
                kind="pn_nota_aperta",
                label=label,
                has_full_trace=False,
            )

        if oid in self._bonifico_hint:
            bank_id, detail = self._bonifico_hint[oid]
            return OrderIncassoView(
                kind="bonifico_hint",
                label="~ bonifico?",
                bonifico_bank_id=bank_id,
                bonifico_detail=detail,
                has_full_trace=False,
            )

        if is_bonifico_payment_method(payment_method):
            return OrderIncassoView(
                kind="bonifico_hint",
                label="~ bonifico?",
                has_full_trace=False,
            )

        return OrderIncassoView(kind="none", label="—", has_full_trace=False)

    def senza_incasso(self, row: dict[str, object]) -> bool:
        if not is_shopify_order_relevant_for_incasso(row):
            return False
        if not is_shopify_order_paid(
            financial_status=row.get("financial_status"),
            paid_at=row.get("paid_at"),
        ):
            return False
        if not is_bonifico_payment_method(row.get("payment_method")):
            return False
        oid = int(row["shopify_order_id"])
        if is_paypal_payment_method(row.get("payment_method")):
            return False
        if self.has_canonical_incasso(oid):
            return False
        # Nota aperta: resta senza incasso (aprire la nota ≠ chiuso).
        if self._pn_open(oid):
            return True
        # Nota risolta senza canale: giustificato → non è più «senza incasso».
        if self._pn_resolved(oid):
            return False
        if _bonifico_confirmed_for_order(
            row,
            sh_bank_hit=self._sh_bank.get(oid),
            open_corrispettivo_pn=False,
        ):
            return False
        return True

    def _load_reconciliation_matches(
        self,
        conn: sqlite3.Connection,
        order_ids: list[int],
    ) -> None:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reconciliation_matches'",
        )
        if cur.fetchone() is None:
            return
        placeholders = ",".join("?" * len(order_ids))
        rows = conn.execute(
            f"""
            SELECT m.shopify_order_id,
                   m.paypal_transaction_id,
                   m.bank_transaction_id,
                   b.booking_date,
                   b.credit
            FROM reconciliation_matches m
            LEFT JOIN bank_transactions b ON b.id = m.bank_transaction_id
            WHERE m.shopify_order_id IN ({placeholders})
            """,
            order_ids,
        ).fetchall()
        for oid_raw, pp_id, bank_id, booking_date, credit in rows:
            oid = int(oid_raw)
            if pp_id is not None:
                self._rm_paypal[oid] = int(pp_id)
            if bank_id is not None:
                self._rm_bank[oid] = BankIncassoHit(
                    bank_id=int(bank_id),
                    booking_date=_date_it(booking_date),
                    credit=_amount_eur(credit),
                    kind="recon_bank",
                )

    def _load_sh_bank(self, conn: sqlite3.Connection, order_ids: list[int]) -> None:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bank_transactions'",
        )
        if cur.fetchone() is None:
            return
        rows = conn.execute(
            """
            SELECT id, booking_date, credit, reconcile_ref
            FROM bank_transactions
            WHERE reconcile_ref IS NOT NULL
              AND TRIM(reconcile_ref) != ''
              AND UPPER(reconcile_ref) LIKE '%SH:%'
            """,
        ).fetchall()
        id_set = set(order_ids)
        for bank_id, booking_date, credit, reconcile_ref in rows:
            for oid in id_set:
                if oid in self._sh_bank:
                    continue
                if _sh_ref_matches_order(reconcile_ref, oid):
                    self._sh_bank[oid] = BankIncassoHit(
                        bank_id=int(bank_id),
                        booking_date=_date_it(booking_date),
                        credit=_amount_eur(credit),
                        kind="sh_bank",
                    )

    def _load_sp_bank(self, conn: sqlite3.Connection, order_ids: list[int]) -> None:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payout_transactions'",
        )
        if cur.fetchone() is None:
            return
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bank_transactions'",
        )
        if cur.fetchone() is None:
            return
        placeholders = ",".join("?" * len(order_ids))
        payout_rows = conn.execute(
            f"""
            SELECT shopify_order_id, shopify_payout_id
            FROM shopify_payout_transactions
            WHERE shopify_order_id IN ({placeholders})
              AND shopify_payout_id IS NOT NULL
              AND TRIM(CAST(shopify_payout_id AS TEXT)) != ''
            """,
            order_ids,
        ).fetchall()
        if not payout_rows:
            return
        payout_by_order: dict[int, set[str]] = {}
        all_payouts: set[str] = set()
        for oid_raw, payout_id in payout_rows:
            oid = int(oid_raw)
            pid = str(payout_id).strip()
            if not pid:
                continue
            payout_by_order.setdefault(oid, set()).add(pid)
            all_payouts.add(pid)
        bank_rows = conn.execute(
            """
            SELECT id, booking_date, credit, reconcile_ref, shopify_payout_ids
            FROM bank_transactions
            WHERE (reconcile_ref IS NOT NULL AND TRIM(reconcile_ref) != '')
               OR (shopify_payout_ids IS NOT NULL AND TRIM(shopify_payout_ids) != '')
            """,
        ).fetchall()
        for oid, payout_ids in payout_by_order.items():
            if oid in self._sp_bank:
                continue
            for bank_id, booking_date, credit, reconcile_ref, shopify_payout_ids in bank_rows:
                matched = parse_shopify_payout_ids(
                    reconcile_ref=reconcile_ref,
                    shopify_payout_ids=shopify_payout_ids,
                )
                if payout_ids.intersection(matched):
                    self._sp_bank[oid] = BankIncassoHit(
                        bank_id=int(bank_id),
                        booking_date=_date_it(booking_date),
                        credit=_amount_eur(credit),
                        kind="sp_payout",
                    )
                    break

    def _load_tt_kl_bank(
        self,
        conn: sqlite3.Connection,
        order_rows: list[dict[str, object]],
    ) -> None:
        tt_by_oid: dict[int, str] = {}
        for row in order_rows:
            tt = str(row.get("tiktok_order_id") or "").strip()
            if tt:
                tt_by_oid[int(row["shopify_order_id"])] = tt
        if not tt_by_oid:
            return
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bank_transactions'",
        )
        if cur.fetchone() is None:
            return
        rows = conn.execute(
            """
            SELECT id, booking_date, credit, reconcile_ref, tiktok_payment_ids
            FROM bank_transactions
            WHERE reconcile_ref IS NOT NULL
              AND TRIM(reconcile_ref) != ''
              AND (
                UPPER(reconcile_ref) LIKE 'TT:%'
                OR UPPER(reconcile_ref) LIKE '%|TT:%'
                OR UPPER(reconcile_ref) LIKE 'KL:%'
                OR UPPER(reconcile_ref) LIKE '%|KL:%'
              )
            """,
        ).fetchall()
        payment_to_orders: dict[str, list[str]] = {}
        cur_tp = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_payments'",
        )
        if cur_tp.fetchone():
            for payment_id, tt_oid in conn.execute(
                """
                SELECT payment_id, tiktok_order_id
                FROM tiktok_payments
                WHERE payment_id IS NOT NULL AND tiktok_order_id IS NOT NULL
                """,
            ).fetchall():
                pid = str(payment_id).strip()
                tid = str(tt_oid).strip()
                if pid and tid:
                    payment_to_orders.setdefault(pid, []).append(tid)

        for bank_id, booking_date, credit, reconcile_ref, tiktok_payment_ids in rows:
            ref_u = str(reconcile_ref or "").strip().upper()
            if not (ref_u.startswith("TT:") or "|TT:" in ref_u):
                continue
            linked_tt_ids: set[str] = set()
            raw_ids = str(tiktok_payment_ids or "").strip()
            if raw_ids:
                for part in raw_ids.split("|"):
                    for tid in payment_to_orders.get(part.strip(), []):
                        linked_tt_ids.add(tid)
            body = str(reconcile_ref or "")[3:].strip()
            for part in body.split("|"):
                p = part.strip()
                if not p or p.upper().startswith("ORDER="):
                    continue
                for tid in payment_to_orders.get(p, []):
                    linked_tt_ids.add(tid)
            for oid, tt_id in tt_by_oid.items():
                if oid in self._tt_kl_bank:
                    continue
                if tt_id in linked_tt_ids:
                    self._tt_kl_bank[oid] = BankIncassoHit(
                        bank_id=int(bank_id),
                        booking_date=_date_it(booking_date),
                        credit=_amount_eur(credit),
                        kind="tt_kl_bank",
                    )

    def _load_bonifico_hints(
        self,
        conn: sqlite3.Connection,
        order_rows: list[dict[str, object]],
    ) -> None:
        candidates = [
            row
            for row in order_rows
            if is_bonifico_payment_method(row.get("payment_method"))
        ]
        if not candidates:
            return
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bank_transactions'",
        )
        if cur.fetchone() is None:
            return
        bank_rows = conn.execute(
            """
            SELECT id, booking_date, credit, description, reconcile_ref, shopify_order_labels
            FROM bank_transactions
            WHERE credit IS NOT NULL AND credit > 0
            """,
        ).fetchall()
        unmatched_banks: list[tuple[int, object, object, object, object, object]] = []
        for bank_row in bank_rows:
            if bank_row_unmatched_for_bonifico_suggest(
                description=bank_row[3],
                credit=bank_row[2],
                reconcile_ref=bank_row[4],
                shopify_order_labels=bank_row[5],
            ):
                unmatched_banks.append(bank_row)

        for row in candidates:
            oid = int(row["shopify_order_id"])
            if oid in self._sh_bank or oid in self._sp_bank or oid in self._rm_bank:
                continue
            if oid in self._rm_paypal:
                continue
            total = _amount_eur(row.get("total_sales"))
            cust = str(row.get("shipping_name") or row.get("customer_name") or "")
            for bank_id, booking_date, credit, description, _ref, _labels in unmatched_banks:
                if not is_private_incoming_bonifico(description):
                    continue
                try:
                    credit_f = float(credit or 0)
                except (TypeError, ValueError):
                    continue
                if total is not None and abs(credit_f - total) > 0.02:
                    continue
                payer = extract_bonifico_payer_name(description)
                if payer and not names_compliant_with_bonifico(payer, cust):
                    continue
                hits = suggest_shopify_orders_for_bonifico(
                    conn,
                    credit=credit,
                    booking_date=booking_date,
                    description=description,
                )
                if any(int(h.get("shopify_order_id") or 0) == oid for h in hits):
                    detail = bonifico_suggestion_detail(
                        hits,
                        payer=payer,
                        regiva_display="",
                    )
                    self._bonifico_hint[oid] = (int(bank_id), detail)
                    break
                if payer and names_compliant_with_bonifico(payer, cust) and total is not None:
                    if abs(credit_f - total) <= 0.02:
                        self._bonifico_hint[oid] = (
                            int(bank_id),
                            f"Bonifico da: {payer} · €{total:.2f}",
                        )
                        break


def shopify_order_paid_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    fs = f"LOWER(COALESCE({prefix}financial_status, ''))"
    paid_at = f"COALESCE({prefix}paid_at, '')"
    return f"""(
        {fs} NOT IN ('voided', 'refunded', 'cancelled')
        AND (
            {fs} IN ('paid', 'partially_paid')
            OR (TRIM({paid_at}) != '')
        )
    )"""


def shopify_order_has_positive_total_sql(alias: str = "o") -> str:
    ts = f"{alias}.total_sales"
    return f"({ts} IS NOT NULL AND ABS({ts}) > {_ZERO_TOTAL_EPS})"


def shopify_order_not_cancelled_sql(alias: str = "o") -> str:
    fs = f"LOWER(COALESCE({alias}.financial_status, ''))"
    return f"({fs} NOT IN ('voided', 'cancelled'))"


def shopify_order_relevant_for_incasso_sql(alias: str = "o") -> str:
    return (
        f"({shopify_order_not_cancelled_sql(alias)} "
        f"AND {shopify_order_has_positive_total_sql(alias)})"
    )


def shopify_order_eligible_for_receipt_sql(alias: str = "o") -> str:
    """Stesse regole di ``shopify_order_relevant_for_incasso_sql`` (ricevute REGIVA)."""
    return shopify_order_relevant_for_incasso_sql(alias)


def shopify_exclude_zero_total_sql(alias: str = "o") -> str:
    return shopify_order_has_positive_total_sql(alias)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (name,),
    )
    return cur.fetchone() is not None


def shopify_bonifico_payment_method_sql(alias: str = "o") -> str:
    pm = f"LOWER(COALESCE({alias}.payment_method, ''))"
    return (
        f"({pm} LIKE '%bank deposit%' OR {pm} = 'manual' OR {pm} LIKE '%bonific%')"
    )


def _shopify_sh_bank_match_sql(alias: str, bank_alias: str = "b") -> str:
    sid = f"CAST({alias}.shopify_order_id AS TEXT)"
    b = bank_alias
    return f"""(
        {b}.reconcile_ref = 'SH:' || {sid}
        OR {b}.reconcile_ref LIKE 'SH:' || {sid} || '|%'
        OR {b}.reconcile_ref LIKE '%|SH:' || {sid} || '|%'
        OR {b}.reconcile_ref LIKE '%|SH:' || {sid}
    )"""


def shopify_bonifico_confirmed_sql(alias: str = "o") -> str:
    """Bonifico/manual con reg PN su ordine o SH:<id> salvato su banca.

    Reg PN legato a una nota corrispettivo *aperta* non conta come conferma.
    """
    sh_match = _shopify_sh_bank_match_sql(alias)
    open_pn = f"""EXISTS (
            SELECT 1 FROM pn_notes n
            WHERE COALESCE(n.resolved, 0) = 0
              AND n.notes LIKE '%shopify:' || CAST({alias}.shopify_order_id AS TEXT) || '%'
        )"""
    return f"""(
        (
            TRIM(COALESCE({alias}.reg_iva, '')) <> ''
            AND NOT ({open_pn})
        )
        OR EXISTS (
            SELECT 1 FROM bank_transactions b
            WHERE {sh_match}
        )
    )"""


def shopify_has_non_bonifico_incasso_sql(
    alias: str = "o",
    *,
    include_reconciliation: bool = True,
    include_sp_payout: bool = True,
    include_tt_kl_bank: bool = False,
) -> str:
    """PayPal, riconciliazione, SP payout, TikTok/Klarna — esclusi da senza incasso bonifico."""
    parts: list[str] = [
        f"LOWER(COALESCE({alias}.payment_method, '')) LIKE '%paypal%'",
    ]
    if include_reconciliation:
        parts.append(
            f"""EXISTS (
            SELECT 1 FROM reconciliation_matches rm
            WHERE rm.shopify_order_id = {alias}.shopify_order_id
              AND (
                rm.paypal_transaction_id IS NOT NULL
                OR rm.bank_transaction_id IS NOT NULL
              )
        )"""
        )
    if include_sp_payout:
        parts.append(
            f"""EXISTS (
            SELECT 1
            FROM shopify_payout_transactions t
            INNER JOIN bank_transactions b ON (
                COALESCE(b.reconcile_ref, '') LIKE '%SP:' || t.shopify_payout_id || '%'
                OR COALESCE(b.shopify_payout_ids, '') LIKE '%' || t.shopify_payout_id || '%'
            )
            WHERE t.shopify_order_id = {alias}.shopify_order_id
              AND t.shopify_payout_id IS NOT NULL
              AND TRIM(CAST(t.shopify_payout_id AS TEXT)) != ''
        )"""
        )
    if include_tt_kl_bank:
        parts.append(
            f"""EXISTS (
            SELECT 1
            FROM bank_transactions b
            INNER JOIN tiktok_payments tp ON tp.tiktok_order_id = {alias}.tiktok_order_id
            WHERE TRIM(COALESCE({alias}.tiktok_order_id, '')) <> ''
              AND TRIM(COALESCE(tp.payment_id, '')) <> ''
              AND (
                COALESCE(b.reconcile_ref, '') LIKE '%' || tp.payment_id || '%'
                OR COALESCE(b.tiktok_payment_ids, '') LIKE '%' || tp.payment_id || '%'
              )
        )"""
        )
    return "(" + " OR ".join(parts) + ")"


def shopify_has_full_incasso_sql(
    alias: str = "o",
    *,
    include_reconciliation: bool = True,
    include_sp_payout: bool = True,
) -> str:
    """Compat: traccia incasso piena (qualsiasi metodo pagamento)."""
    sh_match = _shopify_sh_bank_match_sql(alias)
    parts: list[str] = [
        f"LOWER(COALESCE({alias}.payment_method, '')) LIKE '%paypal%'",
        f"""EXISTS (
            SELECT 1 FROM bank_transactions b
            WHERE {sh_match}
        )""",
        shopify_bonifico_confirmed_sql(alias),
    ]
    if include_reconciliation:
        parts.insert(
            0,
            f"""EXISTS (
            SELECT 1 FROM reconciliation_matches rm
            WHERE rm.shopify_order_id = {alias}.shopify_order_id
              AND (
                rm.paypal_transaction_id IS NOT NULL
                OR rm.bank_transaction_id IS NOT NULL
              )
        )""",
        )
    if include_sp_payout:
        parts.append(
            f"""EXISTS (
            SELECT 1
            FROM shopify_payout_transactions t
            INNER JOIN bank_transactions b ON (
                COALESCE(b.reconcile_ref, '') LIKE '%SP:' || t.shopify_payout_id || '%'
                OR COALESCE(b.shopify_payout_ids, '') LIKE '%' || t.shopify_payout_id || '%'
            )
            WHERE t.shopify_order_id = {alias}.shopify_order_id
              AND t.shopify_payout_id IS NOT NULL
              AND TRIM(CAST(t.shopify_payout_id AS TEXT)) != ''
        )"""
        )
    return "(" + " OR ".join(parts) + ")"


def shopify_senza_incasso_sql(
    alias: str = "o",
    *,
    include_reconciliation: bool = True,
    include_sp_payout: bool = True,
    include_tt_kl_bank: bool = False,
) -> str:
    return (
        f"({shopify_order_relevant_for_incasso_sql(alias)} AND "
        f"{shopify_order_paid_sql(alias)} AND "
        f"{shopify_bonifico_payment_method_sql(alias)} AND NOT "
        f"{shopify_bonifico_confirmed_sql(alias)} AND NOT "
        f"{shopify_has_non_bonifico_incasso_sql(alias, include_reconciliation=include_reconciliation, include_sp_payout=include_sp_payout, include_tt_kl_bank=include_tt_kl_bank)})"
    )


def shopify_senza_incasso_sql_for_conn(conn: sqlite3.Connection, alias: str = "o") -> str:
    has_tt = (
        _table_exists(conn, "tiktok_payments")
        and _table_exists(conn, "bank_transactions")
    )
    return shopify_senza_incasso_sql(
        alias,
        include_reconciliation=_table_exists(conn, "reconciliation_matches"),
        include_sp_payout=_table_exists(conn, "shopify_payout_transactions"),
        include_tt_kl_bank=has_tt,
    )


def count_shopify_senza_incasso(
    conn: sqlite3.Connection,
    *,
    where_parts: list[str],
    params: list[object],
    alias_table: str = "shopify_orders",
) -> int:
    if not _table_exists(conn, alias_table):
        return 0
    has_tt = (
        _table_exists(conn, "tiktok_payments")
        and _table_exists(conn, "bank_transactions")
    )
    senza_sql = shopify_senza_incasso_sql(
        "o",
        include_reconciliation=_table_exists(conn, "reconciliation_matches"),
        include_sp_payout=_table_exists(conn, "shopify_payout_transactions"),
        include_tt_kl_bank=has_tt,
    )
    where_sql = " AND ".join(where_parts + [senza_sql])
    row = conn.execute(
        f"SELECT COUNT(*) FROM {quote_ident(alias_table)} AS o WHERE {where_sql}",
        params,
    ).fetchone()
    return int(row[0] if row else 0)
