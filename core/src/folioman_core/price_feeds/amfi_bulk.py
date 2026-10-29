"""AMFI bulk NAV feed — every scheme's latest NAV in one file.

AMFI publishes the whole market's current NAV as a single ``;``-delimited text
file, refreshed each business day. One GET replaces a per-scheme ``/latest`` call
in the daily refresh — the difference between one request and thousands.

Both that file and the NAV history report have one header line, then bare
AMC/scheme-type names as section headers between blocks of data rows (header
wrapped here)::

    Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;
        Plan;Option;Net Asset Value;Date
    135762;INF846K01WO1;-;Axis Children's Fund;Direct Plan;Growth Option;28.9693;28-Oct-2026

Columns are located by header name, never by position: AMFI has inserted columns
before (``Plan;Option``), which silently shifted every positional read. A header
missing a required column raises :class:`NAVFetchError`, so a future layout change
surfaces as a warning instead of an empty map. Section names, blank lines and rows
whose NAV is non-numeric ("N.A.") are skipped.
"""

from __future__ import annotations

import csv
import io
import time
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import httpx

from folioman_core.models.nav import NAVPoint
from folioman_core.price_feeds.errors import NAVFetchError

# The portal host serves NAVAll.txt reliably; the www host is frequently
# unreachable (connection timeouts), so it isn't used.
BASE_URL = "https://portal.amfiindia.com"
_NAVALL_PATH = "/spages/NAVAll.txt"
# Historical NAV report — all schemes across a date range in one file (~0.9 MB/day).
_HISTORY_PATH = "/DownloadNAVHistoryReport_Po.aspx"
DEFAULT_TIMEOUT = 60.0  # the file is a few MB — generous for a cold connect

# Free public feed: retry only transient failures (timeouts, 429/5xx), fail fast
# on the rest. Indirected through ``_SLEEP`` so tests stub the wait.
_MAX_RETRIES = 2
_BACKOFF_BASE = 0.5
_TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
_SLEEP = time.sleep

__all__ = [
    "NAVFetchError",
    "fetch_all_latest",
    "fetch_range",
    "parse_nav_history",
    "parse_navall",
    "shared_client",
]


def shared_client() -> httpx.Client:
    """A client for the single bulk call. Caller closes."""
    return httpx.Client(base_url=BASE_URL, timeout=DEFAULT_TIMEOUT)


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _TRANSIENT_STATUS
    return False


def fetch_all_latest(*, client: httpx.Client | None = None) -> dict[str, NAVPoint]:
    """Latest NAV for every scheme, keyed by AMFI code **and** each ISIN.

    A scheme's numeric AMFI code and its payout/growth/reinvest ISINs all map to
    the same point, so a caller looks it up by whichever identifier it stores.
    """
    return parse_navall(_fetch_text(_NAVALL_PATH, client=client))


def parse_navall(text: str) -> dict[str, NAVPoint]:
    """Parse NAVAll.txt into ``{amfi_code | isin: NAVPoint}``.

    Raises :class:`NAVFetchError` when nothing parses: the file always lists the
    whole market, so an empty result means the feed is broken, not quiet.
    """
    out: dict[str, NAVPoint] = {}
    for keys, point in _iter_rows(text):
        for key in keys:
            out.setdefault(key, point)
    if not out:
        msg = "amfi NAVAll.txt: no NAV rows parsed"
        raise NAVFetchError(msg)
    return out


def fetch_range(
    frmdt: date, todt: date, *, client: httpx.Client | None = None
) -> dict[str, list[NAVPoint]]:
    """Every scheme's NAVs across ``[frmdt, todt]``, keyed by AMFI code and each ISIN.

    One request backfills a whole date-range gap for the entire MF universe, instead
    of a per-scheme call each. The report caps at ~90 days per request; callers keep
    the window small (a fortnight-ish catch-up) since the file grows ~0.9 MB/day.
    """
    path = f"{_HISTORY_PATH}?frmdt={frmdt:%d-%b-%Y}&todt={todt:%d-%b-%Y}"
    return parse_nav_history(_fetch_text(path, client=client))


def parse_nav_history(text: str) -> dict[str, list[NAVPoint]]:
    """Parse the NAV history report into ``{amfi_code | isin: [NAVPoint, ...]}``.

    Points accumulate per key across the requested dates. A report with no rows
    (a range of market holidays) is an empty map, not an error.
    """
    out: dict[str, list[NAVPoint]] = defaultdict(list)
    for keys, point in _iter_rows(text):
        for key in keys:
            out[key].append(point)
    return dict(out)


def _header_key(name: str) -> str:
    # The two files spell the same column differently ("ISIN Div Payout/ ISIN
    # Growth" vs "ISIN Div Payout/ISIN Growth"), so compare without whitespace.
    return "".join(name.split()).lower()


def _iter_rows(text: str) -> Iterator[tuple[list[str], NAVPoint]]:
    """Yield ``(keys, point)`` per data row; keys are the AMFI code and each ISIN."""
    # QUOTE_NONE: scheme names carry apostrophes and never quote a field.
    reader = csv.DictReader(
        io.StringIO(text.lstrip("\ufeff \t\r\n")), delimiter=";", quoting=csv.QUOTE_NONE
    )
    header = reader.fieldnames or []
    by_key = {_header_key(name): name for name in header}
    isin_cols = [name for name in header if "isin" in _header_key(name)]
    required = ("schemecode", "netassetvalue", "date")
    if not isin_cols or any(key not in by_key for key in required):
        msg = f"amfi: unrecognised file layout, header {header!r}"
        raise NAVFetchError(msg)
    code_col, nav_col, date_col = (by_key[key] for key in required)

    for row in reader:
        raw_nav, raw_date = row.get(nav_col), row.get(date_col)
        if raw_nav is None or raw_date is None:  # a bare AMC/scheme-type name
            continue
        try:
            nav = Decimal(raw_nav.strip())
            when = datetime.strptime(raw_date.strip(), "%d-%b-%Y").date()
        except (ValueError, InvalidOperation):
            continue
        ids = (row.get(code_col), *(row.get(col) for col in isin_cols))
        keys = [key.strip() for key in ids if key and key.strip() not in ("", "-")]
        yield keys, NAVPoint(date=when, nav=nav)


def _fetch_text(
    path: str,
    *,
    client: httpx.Client | None,
    retries: int = _MAX_RETRIES,
    backoff: float = _BACKOFF_BASE,
) -> str:
    """GET ``path`` as text; wrap any failure as ``NAVFetchError`` (transient retried)."""
    owned = client is None
    if owned:
        client = shared_client()
    try:
        for attempt in range(retries + 1):
            try:
                response = client.get(path)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                if attempt < retries and _is_transient(exc):
                    _SLEEP(backoff * (2**attempt))
                    continue
                msg = f"amfi GET {path} failed: {exc}"
                raise NAVFetchError(msg) from exc
            if not response.text or ";" not in response.text:
                msg = f"amfi GET {path}: unexpected body"
                raise NAVFetchError(msg)
            return response.text
        msg = f"amfi GET {path}: exhausted retries"  # unreachable
        raise NAVFetchError(msg)
    finally:
        if owned:
            client.close()
