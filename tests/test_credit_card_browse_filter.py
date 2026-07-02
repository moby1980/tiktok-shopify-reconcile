"""Credit card browse date filter."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.web.app import app
from tiktok_shopify_reconcile.work_year import normalize_browse_date


def test_normalize_browse_date_italian():
    assert normalize_browse_date("01/05/2025") == "2025-05-01"
    assert normalize_browse_date("31/05/25") == "2025-05-31"
    assert normalize_browse_date("2025-05-01") == "2025-05-01"
    assert normalize_browse_date("0025-05-01") == "2025-05-01"


def test_credit_card_filtra_browser_wrong_century_iso():
    """Browser type=date con 01/05/25 digitato invia from_date=0025-05-01."""
    src = Path("data/reconcile.db")
    if not src.is_file():
        return
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "reconcile.db"
        shutil.copy(src, db)
        os.environ["TSR_DB"] = str(db)
        try:
            client = TestClient(app)
            r = client.get(
                "/browse/credit_card_transactions",
                params={
                    "apply_filter": "1",
                    "from_date": "0025-05-01",
                    "to_date": "0025-05-31",
                },
                cookies={"shopify_hub_work_year": "2025"},
            )
            assert r.status_code == 200
            assert "Nessun movimento" not in r.text
            assert "2025-05-01" in r.text
        finally:
            os.environ.pop("TSR_DB", None)


def test_credit_card_filtra_may_outside_work_year():
    src = Path("data/reconcile.db")
    if not src.is_file():
        return
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "reconcile.db"
        shutil.copy(src, db)
        os.environ["TSR_DB"] = str(db)
        try:
            client = TestClient(app)
            r = client.get(
                "/browse/credit_card_transactions",
                params={
                    "apply_filter": "1",
                    "from_date": "2025-05-01",
                    "to_date": "2025-05-31",
                },
                cookies={"shopify_hub_work_year": "2026"},
            )
            assert r.status_code == 200
            assert "Nessun movimento" not in r.text
        finally:
            os.environ.pop("TSR_DB", None)


def test_credit_card_filtra_italian_date_query():
    src = Path("data/reconcile.db")
    if not src.is_file():
        return
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "reconcile.db"
        shutil.copy(src, db)
        os.environ["TSR_DB"] = str(db)
        try:
            client = TestClient(app)
            r = client.get(
                "/browse/credit_card_transactions",
                params={
                    "apply_filter": "1",
                    "from_date": "01/05/2025",
                    "to_date": "31/05/2025",
                },
                cookies={"shopify_hub_work_year": "2025"},
            )
            assert r.status_code == 200
            assert "Nessun movimento" not in r.text
        finally:
            os.environ.pop("TSR_DB", None)
