from __future__ import annotations

from pathlib import Path

from tiktok_shopify_reconcile.shopify_payments_csv_import import (
    build_shopify_payments_import_rows,
    import_shopify_payments_csv_exports,
    parse_shopify_payment_transactions_export_csv,
    parse_shopify_payouts_export_csv,
)


def test_parse_vs_payouts_and_transactions(tmp_path: Path) -> None:
    payouts = tmp_path / "payouts.csv"
    payouts.write_text(
        "Payout Date,Status,Charges,Refunds,Adjustments,Marketplace Sales Tax,"
        "Advances,Reserved Funds,Fees,Retried Amount,Total,Currency,Bank Reference\n"
        "2025-12-24,paid,42.90,0.00,0.00,0.00,0.00,0.00,1.07,0.00,41.83,EUR,REF1\n",
        encoding="utf-8",
    )
    txs = tmp_path / "txs.csv"
    txs.write_text(
        "Transaction Date,Type,Order,Card Brand,Card Source,Payout Status,Payout Date,"
        "Payout ID,Available On,Amount,Fee,Net,Checkout,Payment Method Name,"
        "Presentment Amount,Presentment Currency,Currency,VAT\n"
        "2025-12-21 11:30:19 +0100,charge,VS-1123,master,online,paid,2025-12-24,"
        "139543052629,2025-12-24,42.90,1.07,41.83,#49041896276309,card,"
        "42.90,EUR,EUR,0.00\n",
        encoding="utf-8",
    )
    payout_summaries = parse_shopify_payouts_export_csv(payouts)
    transactions = parse_shopify_payment_transactions_export_csv(txs)
    payout_rows, line_rows = build_shopify_payments_import_rows(
        payout_summaries=payout_summaries,
        transactions=transactions,
        export_source="VS",
    )
    assert len(payout_rows) == 1
    assert payout_rows[0]["shopify_payout_id"] == "139543052629"
    assert payout_rows[0]["recon_payout_amount"] == 41.83
    assert payout_rows[0]["status"] == "PAID"
    assert payout_rows[0]["export_source"] == "VS"
    assert len(line_rows) == 1
    assert line_rows[0]["order_name"] == "VS-1123"
    assert line_rows[0]["balance_transaction_id"] == "49041896276309"


def test_import_vs_csv_pair(tmp_path: Path) -> None:
    payouts = tmp_path / "payouts.csv"
    payouts.write_text(
        "Payout Date,Status,Charges,Refunds,Adjustments,Marketplace Sales Tax,"
        "Advances,Reserved Funds,Fees,Retried Amount,Total,Currency,Bank Reference\n"
        "2025-06-17,paid,0.00,-33.80,0.00,0.00,0.00,0.00,0.00,0.00,-33.80,EUR,\n"
        "2025-06-13,paid,33.80,0.00,0.00,0.00,0.00,0.00,0.89,0.00,32.91,EUR,REF2\n",
        encoding="utf-8",
    )
    txs = tmp_path / "txs.csv"
    txs.write_text(
        "Transaction Date,Type,Order,Card Brand,Card Source,Payout Status,Payout Date,"
        "Payout ID,Available On,Amount,Fee,Net,Checkout,Payment Method Name,"
        "Presentment Amount,Presentment Currency,Currency,VAT\n"
        "2025-06-14 10:25:59 +0200,refund,VS-1073,visa,online,paid,2025-06-17,"
        "130220589397,2025-06-14,-33.80,0.00,-33.80,#47552439550293,card,"
        "33.80,EUR,EUR,0.00\n"
        "2025-06-10 21:10:10 +0200,charge,VS-1073,visa,online,paid,2025-06-13,"
        "130105016661,2025-06-13,33.80,0.89,32.91,#47552439550293,card,"
        "33.80,EUR,EUR,0.00\n",
        encoding="utf-8",
    )
    db = tmp_path / "test.db"
    s = import_shopify_payments_csv_exports(
        db,
        transactions_csv=txs,
        payouts_csv=payouts,
        export_source="VS",
    )
    assert s.lines_inserted == 2
    assert s.payouts_inserted == 2
    assert not s.errors

    s2 = import_shopify_payments_csv_exports(
        db,
        transactions_csv=txs,
        payouts_csv=payouts,
        export_source="VS",
    )
    assert s2.payouts_skipped == 2
    assert s2.lines_skipped == 2
