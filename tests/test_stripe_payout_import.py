"""Test import Stripe payouts e riscontro banca."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tiktok_shopify_reconcile.goodbarber_stripe_match import rematch_goodbarber_payment_chain
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.stripe_payout_import import (
    import_stripe_payouts_csv,
    match_stripe_payouts_to_bank,
    parse_stripe_payouts_csv,
)

SAMPLE_CSV = """id,Amount,Created (UTC),Currency,Arrival Date (UTC),Source Type,Status,Type,Method,Balance Transaction,Destination Name,Destination Country,Destination Last 4
po_test1,"52,74",2025-07-24 00:00,eur,2025-07-24 00:00,card,paid,bank_account,standard,txn_test,BANCA SELLA,IT,6750
po_test2,"31,07",2025-12-23 00:22,eur,2025-12-23 00:00,card,paid,bank_account,standard,txn_test2,BANCA SELLA,IT,6750
"""


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    conn = sqlite3.connect(path)
    try:
        ensure_extended_schema(conn)
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, description, credit, imported_at
            ) VALUES ('h1', '2025-07-24', 'BONIFICO STRIPE TECHNOLOGY', 52.74, '2025-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO goodbarber_orders (
              goodbarber_order_id, order_num, order_date, total_eur,
              source_file, imported_at, row_hash, regiva_number, regiva_display
            ) VALUES ('gb226', 226, '2025-07-21', 53.8, 't.csv', '2025-01-01', 'rh', 288, '288')
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path


def test_parse_stripe_payouts_csv(tmp_path: Path) -> None:
    p = tmp_path / "stripe.csv"
    p.write_text(SAMPLE_CSV, encoding="utf-8")
    rows = parse_stripe_payouts_csv(p)
    assert len(rows) == 2
    assert rows[0].payout_id == "po_test1"
    assert rows[0].amount_eur == pytest.approx(52.74)
    assert rows[0].arrival_date == "2025-07-24"


def test_import_and_bank_match(db: Path, tmp_path: Path) -> None:
    p = tmp_path / "stripe.csv"
    p.write_text(SAMPLE_CSV, encoding="utf-8")
    summary = import_stripe_payouts_csv(db, p)
    assert summary.rows_seen == 2
    assert summary.inserted == 2
    assert summary.bank_matched == 1
    assert summary.bank_unmatched == 1

    conn = sqlite3.connect(db)
    try:
        matched = conn.execute(
            "SELECT payout_id, bank_matched, bank_transaction_id FROM stripe_payouts ORDER BY arrival_date"
        ).fetchall()
        assert matched[0] == ("po_test1", 1, 1)
        assert matched[1][1] == 0
        chain = rematch_goodbarber_payment_chain(conn)
        conn.commit()
        assert chain.linked == 1
        gb = conn.execute(
            "SELECT chain_status, stripe_payout_id FROM goodbarber_orders WHERE order_num = 226"
        ).fetchone()
        assert gb[0] == "linked"
        assert gb[1] is not None
    finally:
        conn.close()


def test_rematch_bank_only(db: Path, tmp_path: Path) -> None:
    p = tmp_path / "stripe.csv"
    p.write_text(SAMPLE_CSV, encoding="utf-8")
    import_stripe_payouts_csv(db, p, rematch_bank=False)
    conn = sqlite3.connect(db)
    try:
        bm = match_stripe_payouts_to_bank(conn)
        conn.commit()
        assert bm.matched == 1
    finally:
        conn.close()
