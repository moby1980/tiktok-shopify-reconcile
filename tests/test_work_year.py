from unittest.mock import MagicMock

from starlette.datastructures import QueryParams

from tiktok_shopify_reconcile.work_year import (
    WORK_YEAR_COOKIE_NAME,
    WORK_YEAR_REDIRECT_BUST_QS,
    bank_browse_dates,
    encode_browse_filter_cookie,
    next_url_after_work_year_change,
    normalize_browse_date,
    report_incassi_dates,
    saved_browse_query,
    work_year_bounds,
    work_year_nav_url,
    work_year_skip_filter_url,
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


def test_paypal_filtra_honors_dates_outside_work_year_header():
    req = _req(
        "apply_filter=1&from_date=2025-05-01&to_date=2025-05-31",
        {"shopify_hub_work_year": "2026"},
    )
    fd, td, custom = bank_browse_dates(req, section="paypal")
    assert fd == "2025-05-01"
    assert td == "2025-05-31"
    assert custom


def _redirect_query(url: str) -> dict[str, str]:
    from urllib.parse import parse_qs, urlparse

    q = urlparse(url).query
    return {k: v[0] for k, v in parse_qs(q).items()}


def test_year_change_resets_no_apply_filter():
    url = "/browse/bank_transactions?apply_filter=1&from_date=2025-04-01&to_date=2025-04-30"
    out = next_url_after_work_year_change(url, work_year=2025)
    qs = _redirect_query(out)
    assert "apply_filter" not in qs
    assert "from_date" not in qs
    assert "to_date" not in qs
    assert qs.get("page") == "1"
    assert WORK_YEAR_REDIRECT_BUST_QS in qs


def test_year_change_keeps_report_incassi_without_page():
    url = "/report/incassi?canale=paypal&apply_filter=1&from_date=2025-04-01&to_date=2025-04-30"
    out = next_url_after_work_year_change(url, work_year=2025)
    qs = _redirect_query(out)
    assert qs.get("canale") == "paypal"
    assert "page" not in qs
    assert "apply_filter" not in qs
    assert WORK_YEAR_REDIRECT_BUST_QS in qs


def test_year_change_home_has_no_page():
    out = next_url_after_work_year_change("/", work_year=2025)
    qs = _redirect_query(out)
    assert out.startswith("/")
    assert "page" not in qs
    assert WORK_YEAR_REDIRECT_BUST_QS in qs


def test_year_change_strips_nocookie():
    url = "/report/incassi?canale=bank&nocookie=1"
    out = next_url_after_work_year_change(url, work_year=2025)
    qs = _redirect_query(out)
    assert "nocookie" not in qs
    assert qs.get("canale") == "bank"


def test_year_change_strips_mostra_tutti():
    url = "/report/incassi?canale=bank&mostra_tutti=1"
    out = next_url_after_work_year_change(url, work_year=2025)
    qs = _redirect_query(out)
    assert "mostra_tutti" not in qs
    assert qs.get("canale") == "bank"


def test_report_incassi_default_ignores_nocookie():
    req = _req(
        "canale=bank&nocookie=1",
        {"shopify_hub_work_year": "2025"},
    )
    fd, td, custom = report_incassi_dates(req, section="bank")
    assert (fd, td) == work_year_bounds(2025)
    assert not custom


def test_report_incassi_mostra_tutti_skips_work_year():
    req = _req(
        "canale=bank&mostra_tutti=1",
        {"shopify_hub_work_year": "2025"},
    )
    fd, td, custom = report_incassi_dates(req, section="bank")
    assert fd == ""
    assert td == ""
    assert not custom


def test_report_incassi_filtra_keeps_april():
    req = _req(
        "apply_filter=1&from_date=2025-04-01&to_date=2025-04-30",
        {"shopify_hub_work_year": "2026"},
    )
    fd, td, custom = report_incassi_dates(req, section="bank")
    assert fd == "2025-04-01"
    assert td == "2025-04-30"
    assert custom


def test_saved_browse_query_apply_filter_clears_stale_cookie_q():
    cookie_val = encode_browse_filter_cookie(
        from_date="2025-04-01", to_date="2025-04-30", q="shopify"
    )
    req = _req(
        "apply_filter=1&from_date=2025-04-01&to_date=2025-04-30",
        {"shopify_hub_bf_bank": cookie_val},
    )
    assert saved_browse_query(req, section="bank", query="") == ""


def test_work_year_nav_url_receipts_includes_year_bounds():
    req = _req("", {"shopify_hub_work_year": "2026"})
    url = work_year_nav_url("/receipts", req, query={"page_size": "50"})
    assert url.startswith("/receipts?")
    assert "from_date=2026-01-01" in url
    assert "to_date=2026-12-31" in url
    assert "page_size=50" in url
    assert "nocookie" not in url


def test_work_year_nav_url_report_incassi_strips_mostra_tutti():
    req = _req("canale=bank&mostra_tutti=1", {"shopify_hub_work_year": "2026"})
    url = work_year_nav_url("/report/incassi", req, query={"canale": "bank"})
    assert "mostra_tutti" not in url
    assert "from_date=2026-01-01" in url
    assert "canale=bank" in url


def test_work_year_skip_filter_url_report_incassi_uses_mostra_tutti():
    req = _req("canale=bank", {"shopify_hub_work_year": "2026"})
    req.url = MagicMock()
    req.url.path = "/report/incassi"
    url = work_year_skip_filter_url(req)
    assert url.startswith("/report/incassi?")
    assert "mostra_tutti=1" in url
    assert "nocookie" not in url


def test_work_year_skip_filter_url_browse_uses_nocookie():
    req = _req("", {"shopify_hub_work_year": "2026"})
    req.url = MagicMock()
    req.url.path = "/receipts"
    url = work_year_skip_filter_url(req)
    assert url == "/receipts?nocookie=1"


def test_bank_filtra_empty_dates_resets_to_work_year():
    req = _req(
        "apply_filter=1",
        {"shopify_hub_work_year": "2025"},
    )
    fd, td, custom = bank_browse_dates(req, section="bank")
    assert (fd, td) == work_year_bounds(2025)
    assert not custom


def test_bank_filtra_accepts_italian_dates():
    req = _req(
        "apply_filter=1&from_date=01/05/2025&to_date=31/05/2025",
        {"shopify_hub_work_year": "2026"},
    )
    fd, td, custom = bank_browse_dates(req, section="credit_card")
    assert fd == "2025-05-01"
    assert td == "2025-05-31"
    assert custom


def test_normalize_browse_date_short_year():
    assert normalize_browse_date("01/05/25") == "2025-05-01"
    assert normalize_browse_date("0025-05-01") == "2025-05-01"
    assert normalize_browse_date("0025-05-31") == "2025-05-31"


def _real_request(query: str) -> "object":
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/browse/bank_transactions",
        "query_string": query.encode(),
        "headers": [(b"host", b"127.0.0.1")],
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 1),
        "scheme": "http",
        "root_path": "",
    }
    return Request(scope)


def _set_cookie_headers(response: "object") -> list[str]:
    return [
        v.decode()
        for k, v in response.raw_headers
        if k.decode().lower() == "set-cookie"
    ]


def test_apply_filter_cookie_persists_custom_range():
    from starlette.responses import Response

    from tiktok_shopify_reconcile.work_year import apply_browse_filter_cookies

    req = _real_request(
        "apply_filter=1&from_date=2025-05-01&to_date=2025-05-31"
    )
    resp = apply_browse_filter_cookies(
        req,
        Response(),
        section="bank",
        from_date="2025-05-01",
        to_date="2025-05-31",
        custom=True,
        q="",
    )
    cookies = _set_cookie_headers(resp)
    assert any(c.startswith("shopify_hub_bf_bank=") and "2025-05-01" in c for c in cookies)


def test_resume_nocookie_does_not_persist_filter():
    """Il «riprendi» (nocookie=1) non deve salvare un filtro sticky."""
    from starlette.responses import Response

    from tiktok_shopify_reconcile.work_year import apply_browse_filter_cookies

    req = _real_request(
        "apply_filter=1&from_date=2026-07-01&to_date=2026-07-31&nocookie=1&resume_id=42"
    )
    resp = apply_browse_filter_cookies(
        req,
        Response(),
        section="bank",
        from_date="2026-07-01",
        to_date="2026-07-31",
        custom=True,
        q="",
    )
    cookies = _set_cookie_headers(resp)
    assert not any(c.startswith("shopify_hub_bf_bank") for c in cookies)


def test_reset_still_clears_cookie_even_with_nocookie():
    from starlette.responses import Response

    from tiktok_shopify_reconcile.work_year import apply_browse_filter_cookies

    req = _real_request("clear_browse_filter=1&nocookie=1")
    resp = apply_browse_filter_cookies(
        req,
        Response(),
        section="bank",
        from_date="",
        to_date="",
        custom=False,
        q="",
    )
    cookies = _set_cookie_headers(resp)
    # delete_cookie emette un Set-Cookie con Max-Age=0 / expires nel passato.
    assert any(
        c.startswith("shopify_hub_bf_bank=") and ("Max-Age=0" in c or "expires=" in c.lower())
        for c in cookies
    )


def test_set_work_year_redirect_sets_cookie_and_bust():
    import os
    import tempfile
    from pathlib import Path

    from starlette.testclient import TestClient

    from tiktok_shopify_reconcile.web.app import app

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["TSR_DB"] = str(Path(tmp) / "reconcile.db")
        client = TestClient(app)

        for label, next_url, expect_path in (
            ("/", "/", "/"),
            (
                "/report/incassi",
                "/report/incassi?canale=bank&nocookie=1",
                "/report/incassi",
            ),
            (
                "/browse/bank_transactions",
                "/browse/bank_transactions?page=3&apply_filter=1&from_date=2025-04-01",
                "/browse/bank_transactions",
            ),
        ):
            resp = client.post(
                "/set-work-year",
                data={"year": "2026", "next_url": next_url},
                follow_redirects=False,
            )
            assert resp.status_code == 303, label
            loc = resp.headers["location"]
            assert loc.startswith(expect_path), (label, loc)
            assert WORK_YEAR_REDIRECT_BUST_QS in loc, label
            assert "nocookie" not in loc, label
            assert resp.headers.get("cache-control") == "no-store", label
            follow = client.get(loc)
            assert follow.status_code == 200, label
            assert client.cookies.get(WORK_YEAR_COOKIE_NAME) == "2026", label
            assert "2026 attivo" in follow.text, label


def test_report_incassi_to_receipts_preserves_work_year():
    import os
    import re
    import sqlite3
    import tempfile
    from pathlib import Path

    from starlette.testclient import TestClient

    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
    from tiktok_shopify_reconcile.web.app import app

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "reconcile.db"
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shopify_orders (
                  shopify_order_id INTEGER PRIMARY KEY,
                  order_name TEXT,
                  order_label TEXT,
                  customer_name TEXT,
                  total_sales REAL,
                  order_date TEXT,
                  paid_at TEXT,
                  order_created_at TEXT
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        os.environ["TSR_DB"] = str(db)
        client = TestClient(app)
        client.post(
            "/set-work-year",
            data={"year": "2026", "next_url": "/report/incassi?canale=bank"},
            follow_redirects=True,
        )

        report = client.get("/report/incassi?canale=bank", follow_redirects=False)
        assert report.status_code == 200
        assert "2026 attivo" in report.text
        assert "/receipts" in report.text
        assert "from_date=2026-01-01" in report.text

        receipts = client.get("/receipts", follow_redirects=False)
        assert receipts.status_code == 302
        loc = receipts.headers["location"]
        assert "from_date=2026-01-01" in loc
        assert "to_date=2026-12-31" in loc

        page = client.get(loc)
        assert page.status_code == 200
        assert "2026 attivo" in page.text
        m = re.search(r'id="from_date"[^>]*value="([^"]*)"', page.text)
        assert m and m.group(1) == "2026-01-01"
