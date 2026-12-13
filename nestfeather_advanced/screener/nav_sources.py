"""Where held investment trusts' published NAVs come from (leonarduk/NestFeather#9232).

A :class:`NavSource` returns a trust's latest published NAV per share as a
:class:`NavQuote` (``nav_per_share``, ``currency``, ``as_of``, ``source_url``),
or ``None`` when the source publishes no NAV for it. Each source is one
manager's own NAV page or file, used only where that manager's terms and
robots.txt allow automated access for personal use; the terms URL each parser
was checked against is kept on the source as ``terms_url``. A licensed RNS
feed can replace them later by registering a different source per ticker --
nothing else changes.

Trusts with no permitted source have no entry in :data:`SOURCES`; the refresh
job reports them as ``no_source`` and their NAV stays flagged in
``nav_attention``.

NAVs are recorded as published, converted only from minor to major units
(pence to pounds, euro cents to euros) so every stored ``nav_per_share`` is in
the major unit its ``nav_currency`` names. Nothing is estimated.

All network access goes through a :class:`Fetcher`, so tests and offline runs
pass a stub instead; :class:`CachedFetcher` is the live one, which caches
responses and spaces out requests to each host.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from html import unescape
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Tuple
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)

# Published minor units -> (major unit, divisor). Pence appear as GBX or GBp.
_MINOR_UNITS: Dict[str, Tuple[str, int]] = {
    "GBX": ("GBP", 100),
    "GBp": ("GBP", 100),
    "EUR_CENTS": ("EUR", 100),
    "USD_CENTS": ("USD", 100),
}

USER_AGENT = "nestfeather-nav-refresh/1.0 (personal portfolio tracker)"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_CACHE_TTL_SECONDS = 3600.0
DEFAULT_MIN_INTERVAL_SECONDS = 2.0
# Hosts whose robots.txt asks for a longer gap between requests (``Crawl-delay``).
CRAWL_DELAYS: Dict[str, float] = {"ashoka2024eutfm.q4web.com": 10.0}


class NavSourceError(RuntimeError):
    """A source was reached but its response could not be read (layout changed, bad value)."""


@dataclass(frozen=True)
class NavQuote:
    """One published NAV per share, in the major unit of ``currency``."""

    nav_per_share: float
    currency: str
    as_of: date
    source: str
    source_url: str


def make_quote(value: float, unit: str, as_of: date, source: str, source_url: str) -> NavQuote:
    """A :class:`NavQuote` from a value in its published ``unit`` (``GBX``/``GBp`` pence, ``EUR_CENTS``, ``GBP``...).

    Raises :class:`NavSourceError` for a non-positive value or a unit that is
    not a three-letter currency code or a known minor unit.
    """

    if not math.isfinite(value) or value <= 0:
        raise NavSourceError(f"{source}: implausible NAV {value!r}")
    if unit in _MINOR_UNITS:
        major, divisor = _MINOR_UNITS[unit]
        return NavQuote(round(value / divisor, 6), major, as_of, source, source_url)
    if len(unit) != 3 or not unit.isalpha():
        raise NavSourceError(f"{source}: unknown NAV unit {unit!r}")
    return NavQuote(round(value, 6), unit.upper(), as_of, source, source_url)


Fetcher = Callable[[str], str]
"""``fetch(url) -> response text``; raises ``requests.RequestException`` on failure."""


class CachedFetcher:
    """Live HTTP GETs, cached for ``ttl`` seconds and at least ``min_interval`` apart per host.

    A host listed in ``crawl_delays`` (default :data:`CRAWL_DELAYS`) is given
    the longer of the two gaps.

    Several trusts can share one manager page, so the cache also stops a run
    fetching the same page twice.
    """

    def __init__(
        self,
        *,
        ttl: float = DEFAULT_CACHE_TTL_SECONDS,
        min_interval: float = DEFAULT_MIN_INTERVAL_SECONDS,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        crawl_delays: Optional[Mapping[str, float]] = None,
        session: Optional[requests.Session] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ttl = ttl
        self.min_interval = min_interval
        self.timeout = timeout
        self.crawl_delays = dict(CRAWL_DELAYS if crawl_delays is None else crawl_delays)
        self._session = session or requests.Session()
        self._clock = clock
        self._sleep = sleep
        self._cache: Dict[str, Tuple[float, str]] = {}
        self._last_request: Dict[str, float] = {}
        self._lock = threading.Lock()

    def __call__(self, url: str) -> str:
        with self._lock:
            cached = self._cache.get(url)
            if cached is not None and self._clock() - cached[0] < self.ttl:
                return cached[1]
            self._wait_for_host(urlsplit(url).netloc)
            response = self._session.get(url, headers={"User-Agent": USER_AGENT}, timeout=self.timeout)
            response.raise_for_status()
            self._cache[url] = (self._clock(), response.text)
            return response.text

    def _wait_for_host(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is not None:
            gap = max(self.min_interval, self.crawl_delays.get(host, 0.0))
            wait = gap - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = self._clock()


class NavSource(Protocol):
    """A publisher of trust NAVs. ``latest_nav`` returns ``None`` when none is published for ``ticker``."""

    name: str
    terms_url: str

    def latest_nav(self, ticker: str, fetch: Fetcher) -> Optional[NavQuote]: ...


class StubNavSource:
    """Offline/test source returning fixed quotes (``None`` for tickers it has none for)."""

    name = "stub"
    terms_url = ""

    def __init__(self, quotes: Mapping[str, Optional[NavQuote]]) -> None:
        self._quotes = dict(quotes)

    def latest_nav(self, ticker: str, fetch: Fetcher) -> Optional[NavQuote]:
        return self._quotes.get(ticker)


# ───────────────────────────── parsing helpers ─────────────────────────────


def _text(html: str) -> str:
    """``html`` as plain text: tags dropped, entities decoded, whitespace collapsed."""

    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html))).strip()


def _parse_day(text: str, source: str) -> date:
    """A ``31 March 2026``/``30 Sep 2026``/``30/06/2026`` style date."""

    cleaned = text.strip()
    for fmt in ("%d %B %Y", "%d %b %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise NavSourceError(f"{source}: unreadable NAV date {cleaned!r}")


def _number(text: str, source: str) -> float:
    try:
        return float(text.replace(",", ""))
    except ValueError as exc:
        raise NavSourceError(f"{source}: unreadable NAV value {text!r}") from exc


def _plausible_pence(value: float, source: str) -> float:
    """Guard pages that print pence without a unit: a value outside 10p..£100 means the layout changed."""

    if not 10 <= value <= 10_000:
        raise NavSourceError(f"{source}: NAV {value} is not a plausible pence-per-share figure")
    return value


# ───────────────────────────── manager parsers ─────────────────────────────


class JanusHendersonTrustPage:
    """Janus Henderson UK investment trust page (Henderson Far East Income).

    The overview strip shows the "Estimated NAV" per share in pence (``256.88p``)
    with an "As of DD/MM/YYYY" date -- the trust's daily published NAV.
    """

    name = "janushenderson.com"
    terms_url = "https://www.janushenderson.com/en-gb/uk-investment-trusts/legal/"
    _PATTERN = re.compile(
        r'overview__stat-key">\s*Estimated NAV\s*</span>\s*<span class="overview__stat-value[^"]*">\s*([\d.,]+)p\s*'
        r'</span>\s*</div>\s*<div class="overview__stat-date">\s*As of\s*<span[^>]*>\s*(\d{2}/\d{2}/\d{4})',
        re.IGNORECASE,
    )

    def __init__(self, url: str) -> None:
        self.url = url

    def latest_nav(self, ticker: str, fetch: Fetcher) -> Optional[NavQuote]:
        match = self._PATTERN.search(fetch(self.url))
        if match is None:
            return None
        value = _number(match.group(1), self.name)
        return make_quote(value, "GBX", _parse_day(match.group(2), self.name), self.name, self.url)


class AshokaNavAnnouncements:
    """Ashoka India Equity's daily "Net Asset Value(s)" announcements, from its investor site's news feed.

    Each announcement reads "as at the close of business on 6 October 2026 its
    unaudited net asset value ... NAV per Share (including current financial
    year revenue items) 259.35p". The newest announcement with a NAV wins.
    """

    name = "ashokaindiaequity.com"
    terms_url = "https://www.ashokaindiaequity.com/ (site terms modal)"
    _HOST = "https://ashoka2024eutfm.q4web.com"
    url = (
        f"{_HOST}/feed/PressRelease.svc/GetPressReleaseList?LanguageId=1&bodyType=2&pressReleaseDateFilter=3"
        "&categoryId=1cb807d2-208f-4bc3-9133-6a9ad45ac3b0&pageSize=5&pageNumber=0&tagList=nav&includeTags=true"
        "&year=-1&excludeSelection=1"
    )
    _DATE = re.compile(r"close of business on (\d{1,2} [A-Za-z]+ \d{4})")
    _NAV = re.compile(r"NAV per Share \(including[^)]*\)\s*([\d.,]+)p")

    def latest_nav(self, ticker: str, fetch: Fetcher) -> Optional[NavQuote]:
        payload = json.loads(fetch(self.url))
        releases = payload.get("GetPressReleaseListResult") or []
        quotes = [quote for quote in (self._quote(release) for release in releases) if quote is not None]
        return max(quotes, key=lambda quote: quote.as_of) if quotes else None

    def _quote(self, release: Dict[str, Any]) -> Optional[NavQuote]:
        body = re.sub(r"<style.*?</style>", " ", str(release.get("Body") or ""), flags=re.DOTALL | re.IGNORECASE)
        text = _text(body)
        as_of, nav = self._DATE.search(text), self._NAV.search(text)
        if as_of is None or nav is None:
            return None
        link = release.get("LinkToDetailPage")
        source_url = f"{self._HOST}{link}" if isinstance(link, str) and link.startswith("/") else self.url
        value = _number(nav.group(1), self.name)
        return make_quote(value, "GBX", _parse_day(as_of.group(1), self.name), self.name, source_url)


class TwentyFourFundPage:
    """TwentyFour Asset Management fund page (TwentyFour Income Fund).

    The "key facts" strip shows the latest month-end NAV per ordinary share,
    in pence, with an "As at 30 Sep 2026" date. The page also embeds a
    price series, which is a total-return index, not NAV, so it is ignored.
    """

    name = "twentyfouram.com"
    terms_url = "https://www.twentyfouram.com/important-information"
    _PATTERN = re.compile(
        r'key-facts__header">\s*([\d.,]+)\s*</div>\s*<div class="key-facts__body">\s*NAV\s*</div>'
        r'\s*<span class="key-facts__footer">\s*As at ([^<]+?)\s*</span>',
        re.IGNORECASE,
    )

    def __init__(self, url: str) -> None:
        self.url = url

    def latest_nav(self, ticker: str, fetch: Fetcher) -> Optional[NavQuote]:
        match = self._PATTERN.search(fetch(self.url))
        if match is None:
            return None
        value = _plausible_pence(_number(match.group(1), self.name), self.name)
        return make_quote(value, "GBX", _parse_day(match.group(2), self.name), self.name, self.url)


class ThreeIInfrastructurePage:
    """3i Infrastructure "performance highlights" page.

    NAV per share is shown in pence (``405.2p``) under a "Results for the
    year/six months to <date>" heading; the NAV is published twice a year.
    """

    name = "3i-infrastructure.com"
    terms_url = "https://www.3i-infrastructure.com/site-tools/terms-conditions/"
    url = "https://www.3i-infrastructure.com/investors/our-performance/performance-highlights/"
    _DATE = re.compile(r"Results for the [\w\s]+? to (\d{1,2} [A-Za-z]+ \d{4})")
    _NAV = re.compile(r"([\d.,]+)p NAV per share")

    def latest_nav(self, ticker: str, fetch: Fetcher) -> Optional[NavQuote]:
        text = _text(fetch(self.url))
        nav, as_of = self._NAV.search(text), self._DATE.search(text)
        if nav is None:
            return None
        if as_of is None:
            raise NavSourceError(f"{self.name}: NAV per share found without its results date")
        value = _plausible_pence(_number(nav.group(1), self.name), self.name)
        return make_quote(value, "GBX", _parse_day(as_of.group(1), self.name), self.name, self.url)


class BioPharmaCreditHomePage:
    """BioPharma Credit plc home page "Financial Highlights as at <date>" (NAV per share in US dollars).

    Only the latest audited/half-year highlights appear here, so this NAV is
    often months old; it is recorded with its date and stays flagged stale.
    """

    name = "bpcruk.com"
    terms_url = "https://bpcruk.com/ (US-person disclaimer; no other terms page)"
    url = "https://bpcruk.com/"
    _PATTERN = re.compile(
        r"Financial Highlights as at (\d{1,2} [A-Za-z]+ \d{4}).*?NAV per Share \$\s?([\d.,]+)", re.IGNORECASE
    )

    def latest_nav(self, ticker: str, fetch: Fetcher) -> Optional[NavQuote]:
        match = self._PATTERN.search(_text(fetch(self.url)))
        if match is None:
            return None
        value = _number(match.group(2), self.name)
        return make_quote(value, "USD", _parse_day(match.group(1), self.name), self.name, self.url)


# Canonical ticker -> its permitted source. A trust missing here has no source
# whose terms allow automated access (see the module docstring).
SOURCES: Dict[str, NavSource] = {
    "HFEL.L": JanusHendersonTrustPage(
        "https://www.janushenderson.com/en-gb/uk-investment-trusts/trust/henderson-far-east-income-limited/"
    ),
    "AIE.L": AshokaNavAnnouncements(),
    "TFIF.L": TwentyFourFundPage("https://www.twentyfouram.com/view/GG00B90J5Z95/twentyfour-income-fund"),
    "3IN.L": ThreeIInfrastructurePage(),
    "BPCR.L": BioPharmaCreditHomePage(),
}


def source_for(ticker: str, sources: Optional[Mapping[str, NavSource]] = None) -> Optional[NavSource]:
    """The registered source for ``ticker`` (canonical, e.g. ``HFEL.L``), or ``None``."""

    return (SOURCES if sources is None else sources).get(ticker.upper())
