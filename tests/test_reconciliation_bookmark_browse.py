import unittest

from starlette.requests import Request

from tiktok_shopify_reconcile.work_year import (
    WORK_YEAR_COOKIE_NAME,
    bank_browse_dates,
)


def _request(path: str, *, cookies: dict[str, str] | None = None) -> Request:
    headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1")]
    for name, val in (cookies or {}).items():
        headers.append((b"cookie", f"{name}={val}".encode()))
    q = path.split("?", 1)
    query = q[1] if len(q) > 1 else ""
    scope = {
        "type": "http",
        "method": "GET",
        "path": q[0],
        "query_string": query.encode(),
        "headers": headers,
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 1),
        "scheme": "http",
        "root_path": "",
    }
    return Request(scope)


class TestResumeBrowseDates(unittest.TestCase):
    def test_nocookie_honors_bookmark_month_despite_work_year(self):
        path = (
            "/browse/bank_transactions?"
            "apply_filter=1&from_date=2025-05-01&to_date=2025-05-31&nocookie=1"
        )
        req = _request(path, cookies={WORK_YEAR_COOKIE_NAME: "2026"})
        fd, td, custom = bank_browse_dates(req, section="bank")
        self.assertEqual(fd, "2025-05-01")
        self.assertEqual(td, "2025-05-31")
        self.assertTrue(custom)

    def test_filtra_honors_dates_despite_work_year_mismatch(self):
        path = (
            "/browse/paypal_transactions?"
            "apply_filter=1&from_date=2025-05-01&to_date=2025-05-31"
        )
        req = _request(path, cookies={WORK_YEAR_COOKIE_NAME: "2026"})
        fd, td, custom = bank_browse_dates(req, section="paypal")
        self.assertEqual(fd, "2025-05-01")
        self.assertEqual(td, "2025-05-31")
        self.assertTrue(custom)


if __name__ == "__main__":
    unittest.main()
