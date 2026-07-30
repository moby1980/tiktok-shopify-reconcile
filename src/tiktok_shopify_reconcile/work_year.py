"""Anno di lavoro globale (cookie) per filtrare browse e sync."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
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
WORK_YEAR_REDIRECT_BUST_QS = "_wy"
REPORT_INCASSI_MOSTRA_TUTTI_QS = "mostra_tutti"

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


def report_incassi_skip_work_year(request: Request) -> bool:
    """Report incassi: solo ``mostra_tutti=1`` disattiva l'anno di lavoro (non ``nocookie``)."""
    return (request.query_params.get(REPORT_INCASSI_MOSTRA_TUTTI_QS) or "").strip() == "1"


def work_year_bounds(year: int) -> tuple[str, str]:
    return f"{year:04d}-01-01", f"{year:04d}-12-31"


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IT_DATE = re.compile(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})$")


def normalize_browse_date(value: str | None) -> str | None:
    """Accetta ISO (yyyy-mm-dd) o date italiane gg/mm/aaaa e gg/mm/aa."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if _ISO_DATE.match(s[:10]):
        iso = s[:10]
        try:
            year = int(iso[:4])
            month = int(iso[5:7])
            day = int(iso[8:10])
        except ValueError:
            return None
        # Chrome/Edge con input type=date e digitazione gg/mm/aa → 0025-05-01
        if year < 100:
            year += 2000
        try:
            return datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            return None
    m = _IT_DATE.match(s)
    if not m:
        return None
    day, month, year_raw = int(m.group(1)), int(m.group(2)), int(m.group(3))
    year = year_raw + 2000 if year_raw < 100 else year_raw
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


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
    fd = normalize_browse_date(str(data.get("from_date") or "").strip()) or ""
    td = normalize_browse_date(str(data.get("to_date") or "").strip()) or ""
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
    # Viste temporanee (?nocookie=1: riprendi segnalibro, link nota→estratto,
    # «mostra tutti gli anni») non devono rendere persistente il filtro: senza
    # questo, il «riprendi» salvava il mese del segnalibro come filtro sticky e
    # la vista normale della banca restava filtrata.
    if browse_skip_work_year_cookie(request):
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
    raw_from = normalize_browse_date(
        (request.query_params.get("from_date") or "").strip() or None
    )
    raw_to = normalize_browse_date(
        (request.query_params.get("to_date") or "").strip() or None
    )
    apply = (request.query_params.get(BANK_APPLY_FILTER_QS) or "").strip() == "1"

    if apply and not raw_from and not raw_to:
        wy = get_work_year_from_request(request)
        if wy is not None and not browse_skip_work_year_cookie(request):
            fd, td = work_year_bounds(wy)
            return fd, td, False
        return "", "", False

    if not apply:
        saved = parse_browse_filter_cookie(request, section)
        if saved:
            raw_from = saved.get("from_date") or raw_from
            raw_to = saved.get("to_date") or raw_to
            apply = True

    if browse_skip_work_year_cookie(request):
        return raw_from or "", raw_to or "", apply and bool(raw_from or raw_to)

    wy = get_work_year_from_request(request)

    if apply and (raw_from or raw_to):
        if wy is None:
            return raw_from or "", raw_to or "", True
        custom = (raw_from, raw_to) != work_year_bounds(wy)
        return raw_from or "", raw_to or "", custom

    if wy is None:
        return raw_from or "", raw_to or "", apply and bool(raw_from or raw_to)

    if not apply:
        fd, td = work_year_bounds(wy)
        return fd, td, False

    fd, td = work_year_bounds(wy)
    return fd, td, False


def report_incassi_dates(
    request: Request, *, section: str = "bank"
) -> tuple[str, str, bool]:
    """
    Report incassi: sempre 01/01–31/12 dell'anno in header salvo ``mostra_tutti=1``.

    Ignora ``nocookie=1`` delle pagine browse; stesso cookie filtro di Banca/PayPal/Carta.
    """
    raw_from = normalize_browse_date(
        (request.query_params.get("from_date") or "").strip() or None
    )
    raw_to = normalize_browse_date(
        (request.query_params.get("to_date") or "").strip() or None
    )
    apply = (request.query_params.get(BANK_APPLY_FILTER_QS) or "").strip() == "1"

    if apply and not raw_from and not raw_to:
        wy = get_work_year_from_request(request)
        if wy is not None and not report_incassi_skip_work_year(request):
            fd, td = work_year_bounds(wy)
            return fd, td, False
        return "", "", False

    if not apply:
        saved = parse_browse_filter_cookie(request, section)
        if saved:
            raw_from = saved.get("from_date") or raw_from
            raw_to = saved.get("to_date") or raw_to
            apply = True

    if report_incassi_skip_work_year(request):
        return raw_from or "", raw_to or "", apply and bool(raw_from or raw_to)

    wy = get_work_year_from_request(request)

    if apply and (raw_from or raw_to):
        if wy is None:
            return raw_from or "", raw_to or "", True
        custom = (raw_from, raw_to) != work_year_bounds(wy)
        return raw_from or "", raw_to or "", custom

    if wy is None:
        return raw_from or "", raw_to or "", apply and bool(raw_from or raw_to)

    if not apply:
        fd, td = work_year_bounds(wy)
        return fd, td, False

    fd, td = work_year_bounds(wy)
    return fd, td, False


def saved_browse_query(request: Request, *, section: str, query: str) -> str:
    """Ripristina la ricerca testuale dal cookie se l'URL non ha ``q``."""
    q = (query or "").strip()
    apply = (request.query_params.get(BANK_APPLY_FILTER_QS) or "").strip() == "1"
    if apply:
        return q
    if q:
        return q
    saved = parse_browse_filter_cookie(request, section)
    if saved:
        return str(saved.get("q") or "").strip()
    return ""


WORK_YEAR_PAGINATED_PREFIXES = ("/browse/",)
WORK_YEAR_PAGINATED_PATHS = frozenset({"/receipts", "/goodbarber", "/stripe-payouts"})


def work_year_change_resets_pagination(path: str) -> bool:
    p = path or "/"
    return p in WORK_YEAR_PAGINATED_PATHS or p.startswith(WORK_YEAR_PAGINATED_PREFIXES)


def next_url_after_work_year_change(
    path_and_query: str,
    *,
    work_year: int | None = None,
) -> str:
    """Cambio anno: reset filtro date → anno intero; page=1 solo su liste paginate."""
    _ = work_year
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
        if k not in BANK_QUERY_RESET_KEYS
        and k not in (
            "page",
            "nocookie",
            REPORT_INCASSI_MOSTRA_TUTTI_QS,
            WORK_YEAR_REDIRECT_BUST_QS,
        )
    ]
    if work_year_change_resets_pagination(path):
        items.append(("page", "1"))
    items.append((WORK_YEAR_REDIRECT_BUST_QS, str(int(time.time()))))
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


def append_report_incassi_query(
    url_query: dict[str, str], request: Request
) -> dict[str, str]:
    if report_incassi_skip_work_year(request):
        out = dict(url_query)
        out[REPORT_INCASSI_MOSTRA_TUTTI_QS] = "1"
        return out
    return url_query


def work_year_nav_url(
    path: str,
    request: Request,
    *,
    query: dict[str, str] | None = None,
) -> str:
    """
    URL di navigazione con anno di lavoro propagato (date in query su ricevute).

    Evita pagine stale da BFCache quando si passa tra report incassi e ricevute.
    """
    parsed = urlparse(path)
    base_path = parsed.path or path
    q: dict[str, str] = dict(query or {})
    if parsed.query:
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            q.setdefault(k, v)

    p = base_path.rstrip("/") or "/"
    if p.endswith("/report/incassi"):
        q.pop("nocookie", None)
        q.pop(REPORT_INCASSI_MOSTRA_TUTTI_QS, None)
        wy = get_work_year_from_request(request)
        if wy is not None:
            fd, td = work_year_bounds(wy)
            q["from_date"] = fd
            q["to_date"] = td
    elif p == "/receipts":
        q.pop("nocookie", None)
        wy = get_work_year_from_request(request)
        if wy is not None:
            fd, td = work_year_bounds(wy)
            q["from_date"] = fd
            q["to_date"] = td
    else:
        q = append_work_year_query(q, request)

    qs = urlencode(q)
    return f"{base_path}?{qs}" if qs else base_path


def work_year_skip_filter_url(request: Request) -> str:
    """Link «Mostra tutti gli anni» coerente con la pagina corrente."""
    path = (request.url.path or "/").rstrip("/") or "/"
    if path.endswith("/report/incassi"):
        q = append_report_incassi_query({}, request)
        q[REPORT_INCASSI_MOSTRA_TUTTI_QS] = "1"
        return f"{path}?" + urlencode(q)
    return f"{path}?nocookie=1"
