"""Anno di lavoro globale (cookie) per filtrare browse e sync."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import Request
from starlette.responses import Response

BROWSE_DATE_QUERY_KEYS = frozenset({"from_date", "to_date"})
BANK_APPLY_FILTER_QS = "apply_filter"
BROWSE_CLEAR_FILTER_QS = "clear_browse_filter"
BANK_QUERY_RESET_KEYS = frozenset(
    {"from_date", "to_date", BANK_APPLY_FILTER_QS, BROWSE_CLEAR_FILTER_QS}
)
BROWSE_FILTER_SECTIONS = frozenset({"bank", "paypal", "credit_card"})
BROWSE_FILTER_COOKIE_PREFIX = "shopify_hub_bf_"
BROWSE_FILTER_COOKIE_MAX_AGE = 30 * 24 * 3600

APP_DISPLAY_NAME = "Shopify Hub"
WORK_YEAR_COOKIE_NAME = "shopify_hub_work_year"
WORK_YEAR_COOKIE_LEGACY = "tsr_work_year"
WORK_YEAR_COOKIE_MAX_AGE = 400 * 24 * 3600


def get_work_year_from_request(request: Request) -> int | None:
    for name in (WORK_YEAR_COOKIE_NAME, WORK_YEAR_COOKIE_LEGACY):
        raw = (request.cookies.get(name) or "").strip()
        if not raw:
            continue
        try:
            y = int(raw)
            if 1990 <= y <= 2100:
                return y
        except ValueError:
            continue
    return None


def browse_skip_work_year_cookie(request: Request) -> bool:
    return (request.query_params.get("nocookie") or "").strip() == "1"


def work_year_bounds(year: int) -> tuple[str, str]:
    return f"{year:04d}-01-01", f"{year:04d}-12-31"


def _year_from_iso_date(value: str | None) -> int | None:
    if not value or len(value) < 4:
        return None
    try:
        return int(value.strip()[:4])
    except ValueError:
        return None


def query_dates_fully_within_work_year(
    from_date: str | None, to_date: str | None, work_year: int
) -> bool:
    for d in (from_date, to_date):
        y = _year_from_iso_date(d)
        if y is not None and y != work_year:
            return False
    return True


def browse_filter_cookie_name(section: str) -> str:
    return f"{BROWSE_FILTER_COOKIE_PREFIX}{section}"


def parse_browse_filter_cookie(
    request: Request, section: str
) -> dict[str, str] | None:
    if section not in BROWSE_FILTER_SECTIONS:
        return None
    raw = (request.cookies.get(browse_filter_cookie_name(section)) or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    fd = str(data.get("from_date") or "").strip()
    td = str(data.get("to_date") or "").strip()
    if not fd and not td:
        return None
    return {
        "from_date": fd,
        "to_date": td,
        "q": str(data.get("q") or ""),
    }


def encode_browse_filter_cookie(
    *, from_date: str, to_date: str, q: str = ""
) -> str:
    return json.dumps(
        {"from_date": from_date, "to_date": to_date, "q": q},
        separators=(",", ":"),
    )


def clear_all_browse_filter_cookies(response: Response) -> None:
    for section in BROWSE_FILTER_SECTIONS:
        response.delete_cookie(browse_filter_cookie_name(section), path="/")


def apply_browse_filter_cookies(
    request: Request,
    response: Response,
    *,
    section: str,
    from_date: str,
    to_date: str,
    custom: bool,
    q: str = "",
) -> Response:
    """Salva o rimuove il filtro Da/A (e q) dopo Filtra / Anno intero."""
    if section not in BROWSE_FILTER_SECTIONS:
        return response
    name = browse_filter_cookie_name(section)
    if (request.query_params.get(BROWSE_CLEAR_FILTER_QS) or "").strip() == "1":
        response.delete_cookie(name, path="/")
        return response
    if (request.query_params.get(BANK_APPLY_FILTER_QS) or "").strip() == "1":
        if custom and (from_date or to_date):
            response.set_cookie(
                name,
                encode_browse_filter_cookie(
                    from_date=from_date, to_date=to_date, q=q
                ),
                max_age=BROWSE_FILTER_COOKIE_MAX_AGE,
                path="/",
                httponly=False,
                samesite="lax",
            )
        else:
            response.delete_cookie(name, path="/")
    return response


def bank_browse_dates(
    request: Request, *, section: str = "bank"
) -> tuple[str, str, bool]:
    """
    Banca / PayPal / Carta: date in URL dopo «Filtra``, oppure da cookie salvato.

    - Senza Filtra e senza cookie → 01/01 … 31/12 dell'anno in header.
    - Con Filtra o cookie → mantiene Da/A fino ad Anno intero o cambio anno.
    """
    raw_from = (request.query_params.get("from_date") or "").strip() or None
    raw_to = (request.query_params.get("to_date") or "").strip() or None
    apply = (request.query_params.get(BANK_APPLY_FILTER_QS) or "").strip() == "1"

    if not apply:
        saved = parse_browse_filter_cookie(request, section)
        if saved:
            raw_from = saved.get("from_date") or raw_from
            raw_to = saved.get("to_date") or raw_to
            apply = True

    if browse_skip_work_year_cookie(request):
        return raw_from or "", raw_to or "", apply and bool(raw_from or raw_to)

    wy = get_work_year_from_request(request)
    if wy is None:
        return raw_from or "", raw_to or "", apply

    if not apply:
        fd, td = work_year_bounds(wy)
        return fd, td, False

    if not query_dates_fully_within_work_year(raw_from, raw_to, wy):
        fd, td = work_year_bounds(wy)
        return fd, td, False

    custom = (raw_from, raw_to) != work_year_bounds(wy)
    return raw_from or "", raw_to or "", custom


def saved_browse_query(request: Request, *, section: str, query: str) -> str:
    """Ripristina la ricerca testuale dal cookie se l'URL non ha ``q``."""
    q = (query or "").strip()
    if q:
        return q
    saved = parse_browse_filter_cookie(request, section)
    if saved:
        return str(saved.get("q") or "").strip()
    return ""


def next_url_after_work_year_change(
    path_and_query: str,
    *,
    work_year: int | None = None,
) -> str:
    """Cambio anno su Banca: reset filtro → 01-01 … 31-12 (senza apply_filter)."""
    parsed = urlparse(path_and_query)
    path = parsed.path or "/"
    items = (
        [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)]
        if parsed.query
        else []
    )
    items = [
        (k, v)
        for k, v in items
        if k not in BANK_QUERY_RESET_KEYS and k != "page"
    ]
    items.append(("page", "1"))
    new_query = urlencode(items)
    return urlunparse(
        (parsed.scheme, parsed.netloc, path, parsed.params, new_query, parsed.fragment)
    )


def effective_browse_dates(
    request: Request,
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[str | None, str | None]:
    """PayPal e altre pagine (non Banca)."""
    if browse_skip_work_year_cookie(request):
        return from_date, to_date
    fd = (from_date or "").strip() or None
    td = (to_date or "").strip() or None
    wy = get_work_year_from_request(request)
    if wy is not None:
        if fd or td:
            if query_dates_fully_within_work_year(fd, td, wy):
                return fd, td
            return work_year_bounds(wy)
        return work_year_bounds(wy)
    return fd, td


def effective_order_year(
    request: Request,
    order_year: int | None = None,
) -> int | None:
    if browse_skip_work_year_cookie(request):
        return order_year
    wy = get_work_year_from_request(request)
    if wy is None:
        return order_year
    return wy


def append_work_year_query(url_query: dict[str, str], request: Request) -> dict[str, str]:
    if browse_skip_work_year_cookie(request):
        out = dict(url_query)
        out["nocookie"] = "1"
        return out
    return url_query
