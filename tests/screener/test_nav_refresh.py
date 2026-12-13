"""Held-trust NAV refresh from published NAVs (leonarduk/NestFeather#9232). No network: every fetch is stubbed."""

import json
from datetime import date

import pytest
import requests

from nestfeather_advanced.screener import nav_sources
from nestfeather_advanced.screener.nav_refresh import nav_update, refresh_held_trust_navs, refresh_trust_nav
from nestfeather_advanced.screener.nav_sources import (
    CachedFetcher,
    NavQuote,
    NavSourceError,
    StubNavSource,
    make_quote,
    source_for,
)

TODAY = date(2026, 10, 8)


def _account(*tickers):
    return {"account_type": "ISA", "holdings": [{"ticker": t, "units": 10} for t in tickers]}


PORTFOLIOS = [
    {"owner": "steve", "accounts": [_account("HFEL.L", "JEGI.L", "VWRL.L", "CASH.GBP")]},
    {"owner": "lucy", "accounts": [_account("hfel.l", "SERE.L", "BAD.L")]},
]


def _quote(value=1.0679, as_of=date(2026, 10, 7), currency="GBP"):
    return NavQuote(value, currency, as_of, "stub", "https://example.test/nav")


class _Store:
    """In-memory metadata store standing in for get/save_instrument_meta."""

    def __init__(self, meta):
        self.meta = {k: dict(v) for k, v in meta.items()}
        self.saved = []

    def load(self, ticker):
        return self.meta.get(ticker, {})

    def save(self, ticker, data, *, sort_keys=True):
        assert sort_keys is False
        self.saved.append(ticker)
        self.meta[ticker] = data


def _no_fetch(url):  # pragma: no cover - fails the test if a stub source ever fetches
    raise AssertionError(f"unexpected fetch of {url}")


# ───────────────────────────── units ─────────────────────────────


@pytest.mark.parametrize(
    "value, unit, expected",
    [
        (106.79, "GBX", (1.0679, "GBP")),
        (106.79, "GBp", (1.0679, "GBP")),
        (115.2, "EUR_CENTS", (1.152, "EUR")),
        (101.44, "USD_CENTS", (1.0144, "USD")),
        (1.0192, "usd", (1.0192, "USD")),
    ],
)
def test_make_quote_converts_minor_units_to_major(value, unit, expected):
    quote = make_quote(value, unit, TODAY, "src", "https://x")
    assert (quote.nav_per_share, quote.currency) == expected


@pytest.mark.parametrize("value, unit", [(0, "GBP"), (-1, "GBP"), (float("nan"), "GBP"), (1, "pounds")])
def test_make_quote_rejects_bad_values_and_units(value, unit):
    with pytest.raises(NavSourceError):
        make_quote(value, unit, TODAY, "src", "https://x")


# ───────────────────────────── parsers ─────────────────────────────

TFIF_HTML = """
<section class="section key-facts fund__key-facts">
  <div class="section__content key-facts__content">
    <div class="key-facts__column">
      <div class="key-facts__header">106.79</div>
      <div class="key-facts__body">NAV</div>
      <span class="key-facts__footer">
        As at 30 Sep 2026
      </span>
    </div>
    <div class="key-facts__column">
      <div class="key-facts__header">3.58%</div>
      <div class="key-facts__footer">Performance YTD</div>
    </div>
"""

THREE_I_HTML = """
<h3>Results for the year to 31 March 2026</h3>
<p style="margin: 0;"><span style="font-size: 4rem;">405.2p</span><br>NAV per share</p>
<p style="margin: 0;"><span style="font-size: 4rem;">&pound;3,737m</span><br>NAV</p>
"""

HFEL_HTML = """
<div class="overview__stat-upper">
    <span class="overview__stat-key">Share price </span>
    <span class="overview__stat-value notranslate">272.50p</span>
</div>
<div class="overview__stat-date">
    As of <span class="notranslate">06/10/2026</span>
</div>
<div class="overview__stat-upper">
    <span class="overview__stat-key">Estimated NAV</span>
    <span class="overview__stat-value notranslate">256.88p</span>
</div>
<div class="overview__stat-date">
    As of <span class="notranslate">06/10/2026</span>
</div>
"""


def _ashoka_release(day, nav, link="/news/news-details/2026/Net-Asset-Values-x/default.aspx"):
    body = (
        "<style>.q4default h1 { margin: 0 }</style><span>The Company announces that as at the close of business on "
        f"{day} its unaudited net asset value (&#8220;NAV&#8221;) per ordinary share was as follows:</span>"
        "<span>NAV per Share (including current financial year revenue items)</span>"
        f'<span class="rn-3">&#160;&#160; </span><span>{nav}p</span>'
    )
    return {"Headline": "Net Asset Value(s)", "Body": body, "LinkToDetailPage": link}


def _ashoka_feed(*releases):
    return json.dumps({"GetPressReleaseListResult": list(releases)})


BPCR_HTML = """
<h2 class="wp-block-heading line">Financial Highlights as at 31 December 2025</h2>
<div class="wp-block-spacer"></div>
<p class="half-margin"><strong>NAV per Share</strong></p>
<p class="has-text-color">$1.0192</p>
"""


def test_twentyfour_parser_reads_pence_nav_and_date():
    quote = source_for("TFIF.L").latest_nav("TFIF.L", lambda url: TFIF_HTML)
    assert quote.nav_per_share == pytest.approx(1.0679)
    assert quote.currency == "GBP"
    assert quote.as_of == date(2026, 9, 30)
    assert quote.source_url.startswith("https://www.twentyfouram.com/view/GG00B90J5Z95")


def test_three_i_parser_reads_pence_nav_and_results_date():
    quote = source_for("3IN.L").latest_nav("3IN.L", lambda url: THREE_I_HTML)
    assert (quote.nav_per_share, quote.currency, quote.as_of) == (4.052, "GBP", date(2026, 3, 31))


def test_three_i_parser_reads_half_year_heading():
    html = THREE_I_HTML.replace("year to 31 March 2026", "six months to 30 September 2026")
    assert source_for("3IN.L").latest_nav("3IN.L", lambda url: html).as_of == date(2026, 9, 30)


def test_three_i_parser_refuses_an_undated_nav():
    html = THREE_I_HTML.replace("<h3>Results for the year to 31 March 2026</h3>", "")
    with pytest.raises(NavSourceError, match="results date"):
        source_for("3IN.L").latest_nav("3IN.L", lambda url: html)


def test_biopharma_parser_reads_usd_nav():
    quote = source_for("BPCR.L").latest_nav("BPCR.L", lambda url: BPCR_HTML)
    assert (quote.nav_per_share, quote.currency, quote.as_of) == (1.0192, "USD", date(2025, 12, 31))


def test_janus_henderson_parser_reads_estimated_nav_not_share_price():
    quote = source_for("HFEL.L").latest_nav("HFEL.L", lambda url: HFEL_HTML)
    assert (quote.nav_per_share, quote.currency, quote.as_of) == (2.5688, "GBP", date(2026, 10, 6))
    assert quote.source == "janushenderson.com"


def test_ashoka_parser_takes_the_newest_announced_nav():
    feed = _ashoka_feed(
        _ashoka_release("5 October 2026", "258.10", link="/news/older/default.aspx"),
        {"Headline": "Director dealing", "Body": "<p>No NAV here</p>"},
        _ashoka_release("6 October 2026", "259.35"),
    )
    quote = source_for("AIE.L").latest_nav("AIE.L", lambda url: feed)
    assert (quote.nav_per_share, quote.currency, quote.as_of) == (2.5935, "GBP", date(2026, 10, 6))
    assert (
        quote.source_url == "https://ashoka2024eutfm.q4web.com/news/news-details/2026/Net-Asset-Values-x/default.aspx"
    )


def test_ashoka_parser_returns_none_for_an_empty_feed():
    assert source_for("AIE.L").latest_nav("AIE.L", lambda url: _ashoka_feed()) is None


@pytest.mark.parametrize("ticker", ["TFIF.L", "3IN.L", "BPCR.L", "HFEL.L"])
def test_parsers_return_none_when_no_nav_is_published(ticker):
    assert source_for(ticker).latest_nav(ticker, lambda url: "<html><body>Maintenance</body></html>") is None


def test_twentyfour_parser_rejects_a_value_that_is_not_pence():
    with pytest.raises(NavSourceError, match="plausible"):
        source_for("TFIF.L").latest_nav("TFIF.L", lambda url: TFIF_HTML.replace("106.79", "1.0679"))


def test_trusts_without_a_permitted_source_have_no_parser():
    # Manager terms or robots.txt forbid automated access, or no machine-readable NAV is published.
    for ticker in ("SERE.L", "JEGI.L", "BUT.L", "HICL.L", "NESF.L", "FSFL.L", "UKW.L"):
        assert source_for(ticker) is None


def test_every_registered_source_records_the_terms_it_was_checked_against():
    for source in nav_sources.SOURCES.values():
        assert source.terms_url.startswith("https://")


# ───────────────────────────── fetcher ─────────────────────────────


class _Response:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


class _Session:
    def __init__(self):
        self.urls = []

    def get(self, url, headers, timeout):
        self.urls.append(url)
        return _Response(f"body of {url}")


def test_cached_fetcher_caches_and_spaces_requests_per_host():
    clock = [100.0]
    sleeps = []
    session = _Session()
    fetch = CachedFetcher(ttl=60, min_interval=2, session=session, clock=lambda: clock[0], sleep=sleeps.append)

    assert fetch("https://a.test/1") == "body of https://a.test/1"
    assert fetch("https://a.test/1") == "body of https://a.test/1"  # cached
    fetch("https://a.test/2")  # same host, immediately: waits
    fetch("https://b.test/1")  # other host: no wait
    clock[0] += 61
    fetch("https://a.test/1")  # cache expired

    assert session.urls == ["https://a.test/1", "https://a.test/2", "https://b.test/1", "https://a.test/1"]
    assert sleeps == [2.0]


def test_cached_fetcher_honours_a_hosts_crawl_delay():
    clock = [0.0]
    sleeps = []
    fetch = CachedFetcher(
        min_interval=2,
        crawl_delays={"slow.test": 10.0},
        session=_Session(),
        clock=lambda: clock[0],
        sleep=sleeps.append,
    )
    fetch("https://slow.test/1")
    fetch("https://slow.test/2")
    assert sleeps == [10.0]


# ───────────────────────────── newer-wins rule ─────────────────────────────


def test_nav_update_sets_only_nav_fields_and_keeps_key_order():
    meta = {"ticker": "HFEL.L", "name": "Henderson Far East", "instrument_type": "Investment Trust", "sector": "X"}
    updated = nav_update(meta, _quote())
    assert list(updated)[:4] == list(meta)
    assert {k: updated[k] for k in meta} == meta
    assert updated["nav_per_share"] == 1.0679
    assert updated["nav_currency"] == "GBP"
    assert updated["nav_as_of"] == "2026-10-07"
    assert updated["nav_source"] == "stub"
    assert updated["nav_source_url"] == "https://example.test/nav"


def test_nav_update_never_replaces_a_newer_recorded_nav():
    meta = {"nav_per_share": 2.5, "nav_as_of": "2026-10-08"}
    assert nav_update(meta, _quote(as_of=date(2026, 10, 7))) is None


def test_nav_update_keeps_a_same_day_recorded_nav():
    meta = {"nav_per_share": 2.5, "nav_as_of": "2026-10-07"}
    assert nav_update(meta, _quote(as_of=date(2026, 10, 7))) is None


@pytest.mark.parametrize("recorded", [None, "", "not a date", "28/02/2026"])
def test_nav_update_replaces_an_undated_recorded_nav(recorded):
    meta = {"nav_per_share": 2.5, "nav_as_of": recorded}
    assert nav_update(meta, _quote())["nav_per_share"] == 1.0679


def test_nav_update_replaces_an_older_recorded_nav():
    meta = {"nav_per_share": 2.5, "nav_as_of": "2026-02-28", "nav_source": "manual"}
    updated = nav_update(meta, _quote())
    assert (updated["nav_as_of"], updated["nav_source"]) == ("2026-10-07", "stub")


# ───────────────────────────── the refresh run ─────────────────────────────

META = {
    "HFEL.L": {
        "instrument_type": "Investment Trust",
        "name": "Henderson Far East",
        "nav_as_of": "2026-02-28",
        "nav_per_share": 2.4,
    },
    "JEGI.L": {"instrumentType": "closed-end fund", "name": "JPM European Growth & Income"},
    "SERE.L": {"instrument_type": "Investment Trust", "name": "SEREIT"},
    "BAD.L": {"instrument_type": "Investment Trust"},
    "VWRL.L": {"instrument_type": "ETF"},
}


def _run(sources, store, fetch=_no_fetch):
    return refresh_held_trust_navs(
        PORTFOLIOS, fetch=fetch, sources=sources, load_meta=store.load, save_meta=store.save, today=TODAY
    )


class _FailingSource:
    name = "flaky"
    terms_url = "https://flaky.test/terms"

    def __init__(self, exc):
        self.exc = exc

    def latest_nav(self, ticker, fetch):
        raise self.exc


def test_refresh_reports_one_outcome_per_held_trust(caplog):
    store = _Store(META)
    sources = {
        "HFEL.L": StubNavSource({"HFEL.L": _quote(value=2.6)}),
        "JEGI.L": StubNavSource({}),  # reachable, but no NAV published
        "BAD.L": _FailingSource(requests.ConnectionError("down")),
    }
    report = _run(sources, store)

    outcomes = {row["ticker"]: row["outcome"] for row in report["results"]}
    assert outcomes == {"BAD.L": "failed", "HFEL.L": "updated", "JEGI.L": "no_announcement", "SERE.L": "no_source"}
    assert report["counts"] == {
        "held_trusts": 4,
        "updated": 1,
        "unchanged": 0,
        "no_source": 1,
        "no_announcement": 1,
        "failed": 1,
    }
    assert store.saved == ["HFEL.L"]
    assert store.meta["HFEL.L"]["nav_per_share"] == 2.6
    assert store.meta["HFEL.L"]["name"] == "Henderson Far East"
    hfel = next(row for row in report["results"] if row["ticker"] == "HFEL.L")
    assert hfel["previous_nav_as_of"] == "2026-02-28"
    assert hfel["owners"] == ["lucy", "steve"]
    # Failures and missing announcements are logged, not silent.
    assert "BAD.L" in caplog.text and "JEGI.L" in caplog.text


def test_refresh_does_not_overwrite_a_newer_hand_entered_nav():
    store = _Store(
        {**META, "HFEL.L": {"instrument_type": "Investment Trust", "nav_per_share": 2.7, "nav_as_of": "2026-10-08"}}
    )
    row = refresh_trust_nav(
        "HFEL.L",
        ["steve"],
        fetch=_no_fetch,
        sources={"HFEL.L": StubNavSource({"HFEL.L": _quote(value=2.6, as_of=date(2026, 10, 7))})},
        load_meta=store.load,
        save_meta=store.save,
        today=TODAY,
    )
    assert row["outcome"] == "unchanged"
    assert store.saved == []
    assert store.meta["HFEL.L"]["nav_per_share"] == 2.7


def test_refresh_rejects_a_future_dated_nav():
    store = _Store(META)
    row = refresh_trust_nav(
        "HFEL.L",
        ["steve"],
        fetch=_no_fetch,
        sources={"HFEL.L": StubNavSource({"HFEL.L": _quote(as_of=date(2026, 10, 9))})},
        load_meta=store.load,
        save_meta=store.save,
        today=TODAY,
    )
    assert row["outcome"] == "failed"
    assert store.saved == []


def test_refresh_treats_a_layout_change_as_a_failure_not_a_crash():
    store = _Store(META)
    sources = {"HFEL.L": _FailingSource(NavSourceError("layout changed")), "JEGI.L": _FailingSource(KeyError("x"))}
    report = _run(sources, store)
    assert report["counts"]["failed"] == 2
    assert store.saved == []


def test_refresh_uses_registered_sources_through_the_fetcher():
    store = _Store({"TFIF.L": {"instrument_type": "Investment Trust", "nav_per_share": 1.0, "nav_as_of": "2026-08-31"}})
    fetched = []

    def fetch(url):
        fetched.append(url)
        return TFIF_HTML

    report = refresh_held_trust_navs(
        [{"owner": "steve", "accounts": [_account("TFIF.L")]}],
        fetch=fetch,
        load_meta=store.load,
        save_meta=store.save,
        today=TODAY,
    )
    assert report["results"][0]["outcome"] == "updated"
    assert fetched == ["https://www.twentyfouram.com/view/GG00B90J5Z95/twentyfour-income-fund"]
    assert store.meta["TFIF.L"]["nav_source"] == "twentyfouram.com"
