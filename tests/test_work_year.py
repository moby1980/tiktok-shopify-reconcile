from unittest.mock import MagicMock

from starlette.datastructures import QueryParams

from tiktok_shopify_reconcile.work_year import (
    bank_browse_dates,
    encode_browse_filter_cookie,
    next_url_after_work_year_change,
    work_year_bounds,
)


def _req(query: str = "", cookies: dict[str, str] | None = None) -> MagicMock:
    r = MagicMock()
    r.query_params = QueryParams(query)
    r.cookies = cookies or {}
    return r


def test_bank_default_ignores_stale_july_in_url():
    """URL con 01/07 senza Filtra → anno intero, non luglio."""
    req = _req(
        "from_date=2025-07-01&to_date=2025-12-31",
        {"shopify_hub_work_year": "2025"},
    )
    fd, td, custom = bank_browse_dates(req, section="bank")
    assert (fd, td) == work_year_bounds(2025)
    assert not custom


def test_bank_filtra_keeps_april():
    req = _req(
        "apply_filter=1&from_date=2025-04-01&to_date=2025-04-30",
        {"shopify_hub_work_year": "2025"},
    )
    fd, td, custom = bank_browse_dates(req, section="bank")
    assert fd == "2025-04-01"
    assert td == "2025-04-30"
    assert custom


def test_bank_cookie_restores_april_without_url_apply():
    cookie_val = encode_browse_filter_cookie(
        from_date="2025-04-01", to_date="2025-04-30", q=""
    )
    req = _req(
        "page=2",
        {"shopify_hub_work_year": "2025", "shopify_hub_bf_bank": cookie_val},
    )
    fd, td, custom = bank_browse_dates(req, section="bank")
    assert fd == "2025-04-01"
    assert td == "2025-04-30"
    assert custom


def test_paypal_cookie_isolated_from_bank():
    bank_cookie = encode_browse_filter_cookie(
        from_date="2025-04-01", to_date="2025-04-30", q=""
    )
    req = _req("", {"shopify_hub_work_year": "2025", "shopify_hub_bf_bank": bank_cookie})
    fd, td, custom = bank_browse_dates(req, section="paypal")
    assert (fd, td) == work_year_bounds(2025)
    assert not custom


def test_year_change_resets_no_apply_filter():
    url = "/browse/bank_transactions?apply_filter=1&from_date=2025-04-01&to_date=2025-04-30"
    out = next_url_after_work_year_change(url, work_year=2025)
    assert "apply_filter" not in out
    assert "from_date" not in out
    assert "to_date" not in out
    assert "page=1" in out
