"""get_instrument's optional ``fields`` (OHLCV / source per row, #407), with mocked frames."""

import copy
import datetime as dt
import json

import pandas as pd
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.timeseries import cache as ts_cache
from nestfeather_advanced.mcp_server import timeseries_fields, tools

PRICES = [
    {"date": "2024-01-02", "close": 50.0, "close_gbp": 50.0},
    {"date": "2024-01-03", "close": 51.0, "close_gbp": 51.0},
    {"date": "2024-01-05", "close": 52.0, "close_gbp": 52.0},
]

# The cached frame as the backend reads it: native pence (scale 0.01) and an
# extra bar (2024-01-04) that the spike guard dropped from PRICES.
FRAME = pd.DataFrame(
    {
        "Date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]),
        "Open": [4900.0, 5000.0, 9999.0, 5150.0],
        "High": [5050.0, 5150.0, 9999.0, 5250.0],
        "Low": [4850.0, 4950.0, 9999.0, float("nan")],
        "Close": [5000.0, 5100.0, 9999.0, 5200.0],
        "Volume": [1000.0, 0.0, 0.0, float("nan")],
        "Ticker": ["VHYL.L"] * 4,
        "Source": ["Yahoo", "FT", "Yahoo", None],
    }
)


def _payload():
    return {"prices": copy.deepcopy(PRICES), "mini": {"7": copy.deepcopy(PRICES[-2:]), "30": [], "180": []}}


@pytest.fixture
def fake(monkeypatch):
    calls = {"range": []}

    def fake_range(symbol, exchange, start_date, end_date):
        calls["range"].append((symbol, exchange, start_date, end_date))
        return FRAME.copy()

    monkeypatch.setattr(tools, "get_instrument_meta", lambda ticker: {"ticker": ticker})
    monkeypatch.setattr(tools, "timeseries_for_ticker", lambda ticker, start_date=None, end_date=None: _payload())
    monkeypatch.setattr(timeseries_fields, "resolve_series", lambda ticker: ("VHYL", "L"))
    monkeypatch.setattr(timeseries_fields, "load_meta_timeseries_range", fake_range)
    monkeypatch.setattr(timeseries_fields, "get_scaling_override", lambda symbol, exchange, requested: 0.01)
    monkeypatch.setattr(timeseries_fields, "instrument_currency", lambda symbol, exchange: "GBX")
    monkeypatch.setattr(tools, "stored_span", lambda ticker: (dt.date(2000, 1, 3), dt.date.today()))
    return calls


def test_default_output_is_unchanged(fake):
    result = tools.get_instrument("VHYL.L", include=["timeseries"])

    assert json.dumps(result, sort_keys=True) == json.dumps(
        {"ticker": "VHYL.L", "timeseries": _payload()}, sort_keys=True
    )
    assert fake["range"] == []  # no extra read without fields


def test_empty_fields_is_the_default(fake):
    assert tools.get_instrument("VHYL.L", include=["timeseries"], fields=[]) == {
        "ticker": "VHYL.L",
        "timeseries": _payload(),
    }
    assert fake["range"] == []


def test_ohlcv_adds_scaled_ohlc_and_volume(fake):
    ts = tools.get_instrument("VHYL.L", include=["timeseries"], fields=["ohlcv"])["timeseries"]

    first, second, third = ts["prices"]
    assert first == {
        "date": "2024-01-02",
        "close": 50.0,
        "close_gbp": 50.0,
        "open": 49.0,
        "high": 50.5,
        "low": 48.5,
        "volume": 1000,
    }
    assert second["volume"] == 0
    assert third["low"] is None and third["volume"] is None  # NaN in the cache -> null
    assert "source" not in first
    # Pence-corrected, so the units are pounds even though metadata says GBX.
    assert ts["price_currency"] == "GBP"
    assert ts["mini"]["7"] == [second, third]
    json.dumps(ts, allow_nan=False)  # no NaN leaks into the response


def test_spike_dropped_rows_stay_dropped(fake):
    ts = tools.get_instrument("VHYL.L", include=["timeseries"], fields=["ohlcv", "source"])["timeseries"]

    assert [row["date"] for row in ts["prices"]] == ["2024-01-02", "2024-01-03", "2024-01-05"]
    assert all(row.get("open") != 99.99 for row in ts["prices"])
    # Only the span of the returned rows is read.
    assert [(c[2].isoformat(), c[3].isoformat()) for c in fake["range"]] == [("2024-01-02", "2024-01-05")]


def test_source_only(fake):
    ts = tools.get_instrument("VHYL.L", include=["timeseries"], fields=[" Source "])["timeseries"]

    assert [row["source"] for row in ts["prices"]] == ["Yahoo", "FT", None]
    assert "open" not in ts["prices"][0]


def test_row_without_cached_bar_gets_null_fields(fake, monkeypatch):
    monkeypatch.setattr(timeseries_fields, "load_meta_timeseries_range", lambda *a, **k: FRAME.iloc[:1].copy())

    ts = tools.get_instrument("VHYL.L", include=["timeseries"], fields=["ohlcv", "source"])["timeseries"]

    assert ts["prices"][1]["open"] is None and ts["prices"][1]["source"] is None
    assert ts["prices"][1]["close"] == 51.0


def test_non_pence_currency_is_reported_as_is(fake, monkeypatch):
    monkeypatch.setattr(timeseries_fields, "get_scaling_override", lambda symbol, exchange, requested: 1.0)
    monkeypatch.setattr(timeseries_fields, "instrument_currency", lambda symbol, exchange: "USD")

    ts = tools.get_instrument("VHYL.L", include=["timeseries"], fields=["ohlcv"])["timeseries"]

    assert ts["price_currency"] == "USD"
    assert ts["prices"][0]["open"] == 4900.0


def test_empty_timeseries_is_returned_as_is(fake, monkeypatch):
    empty = {"prices": [], "mini": {"7": [], "30": [], "180": []}}
    monkeypatch.setattr(tools, "timeseries_for_ticker", lambda ticker, start_date=None, end_date=None: empty)

    assert tools.get_instrument("NOPE.L", include=["timeseries"], fields=["ohlcv"])["timeseries"] == empty
    assert fake["range"] == []


@pytest.mark.parametrize("bad", [["volume"], ["ohlcv", "nope"], [1], [""], "ohlcv"])
def test_unknown_field_is_an_error(fake, bad):
    with pytest.raises(ToolError, match="fields must be a list drawn from"):
        tools.get_instrument("VHYL.L", fields=bad)


def test_fields_without_timeseries_is_an_error(fake):
    with pytest.raises(ToolError, match="fields only apply to the timeseries"):
        tools.get_instrument("VHYL.L", include=["metadata"], fields=["ohlcv"])


# ─────── proxy in the static details (#547) ───────

PROXY = {
    "daily": [{"ticker": "IGLT.L", "weight": 1.0, "currency": "GBP", "scale": 1.0, "from": None, "to": None}],
    "long_history": [{"column": "uk_govt_bond_10y", "weight": 1.0}],
    "basis": "total_return",
    "rationale": "UK gilts; IGLT is the closest stored series",
    "reviewed": "2026-10-05",
}


@pytest.fixture
def instruments_dir(tmp_path, monkeypatch):
    """A temporary instruments directory read by the real ``get_instrument_meta``."""
    from backend.common import instruments

    root = tmp_path / "instruments"
    (root / "L").mkdir(parents=True)
    monkeypatch.setattr(instruments, "_INSTRUMENTS_DIR", root)
    monkeypatch.setattr(instruments, "_s3_location", lambda: None)
    # tools holds its own reference to the function, and a test elsewhere that
    # importlib.reload()s ``instruments`` leaves that reference a different
    # lru_cache from ``instruments.get_instrument_meta``: clear both.
    caches = {instruments.get_instrument_meta, tools.get_instrument_meta}
    for cached in caches:
        cached.cache_clear()
    yield root
    for cached in caches:
        cached.cache_clear()


def _write_meta(root, symbol, meta):
    (root / "L" / f"{symbol}.json").write_text(json.dumps(meta), encoding="utf-8")


def test_metadata_passes_the_proxy_block_through(instruments_dir):
    _write_meta(instruments_dir, "GBPG", {"ticker": "GBPG.L", "name": "Gilts 0-5", "proxy": PROXY})

    result = tools.get_instrument("GBPG.L", include=["metadata"])

    assert result["metadata"]["proxy"] == PROXY


def test_metadata_without_a_proxy_has_no_proxy_key(instruments_dir):
    _write_meta(instruments_dir, "VHYL", {"ticker": "VHYL.L", "name": "Vanguard"})

    assert "proxy" not in tools.get_instrument("VHYL.L", include=["metadata"])["metadata"]


@pytest.mark.parametrize("bad", ["not a block", [1, 2], {"daily": [{"weight": "x"}]}, {"long_history": 3}])
def test_malformed_proxy_is_returned_as_stored_without_crashing(instruments_dir, bad):
    _write_meta(instruments_dir, "BAD", {"ticker": "BAD.L", "name": "Bad", "proxy": bad})

    assert tools.get_instrument("BAD.L", include=["metadata"])["metadata"]["proxy"] == bad


# -- read-only: never fetch, say when the stored history is short (#648) --


def test_timeseries_and_fields_are_read_cache_only(fake, monkeypatch):
    seen = []

    def fake_timeseries(ticker, start_date=None, end_date=None):
        seen.append(("timeseries", ts_cache.is_cache_only()))
        return _payload()

    def fake_range(symbol, exchange, start_date, end_date):
        seen.append(("fields", ts_cache.is_cache_only()))
        return FRAME.copy()

    monkeypatch.setattr(tools, "timeseries_for_ticker", fake_timeseries)
    monkeypatch.setattr(timeseries_fields, "load_meta_timeseries_range", fake_range)

    tools.get_instrument("VHYL.L", include=["timeseries"], fields=["ohlcv"])

    assert seen == [("timeseries", True), ("fields", True)]
    assert ts_cache.is_cache_only() is False


def test_start_before_stored_history_warns(fake, monkeypatch):
    monkeypatch.setattr(tools, "stored_span", lambda ticker: (dt.date(2025, 10, 6), dt.date.today()))

    ts = tools.get_instrument("HFEL.L", include=["timeseries"], start_date="2015-12-01")["timeseries"]

    assert ts["stored_from"] == "2025-10-06"
    assert ts["warnings"] == [
        "Stored history for HFEL.L starts on 2025-10-06, after the requested start 2015-12-01; "
        "get_instrument never fetches, so nothing earlier is returned."
    ]
    assert ts["prices"] == PRICES


def test_default_window_before_stored_history_warns(fake, monkeypatch):
    monkeypatch.setattr(tools, "stored_span", lambda ticker: (dt.date.today() - dt.timedelta(days=30), dt.date.today()))

    ts = tools.get_instrument("NEW.L", include=["timeseries"])["timeseries"]

    assert ts["stored_from"] == (dt.date.today() - dt.timedelta(days=30)).isoformat()
    assert len(ts["warnings"]) == 1


def test_stored_start_within_grace_days_is_not_short(fake, monkeypatch):
    # 2024-01-01 is a holiday: a series starting on the next business days still covers it.
    monkeypatch.setattr(tools, "stored_span", lambda ticker: (dt.date(2024, 1, 8), dt.date.today()))

    ts = tools.get_instrument("VHYL.L", include=["timeseries"], start_date="2024-01-01")["timeseries"]

    assert "stored_from" not in ts and "warnings" not in ts


def test_covered_window_has_no_short_history_keys(fake, monkeypatch):
    monkeypatch.setattr(tools, "stored_span", lambda ticker: (dt.date(2020, 1, 2), dt.date.today()))

    ts = tools.get_instrument("VHYL.L", include=["timeseries"], start_date="2024-01-01")["timeseries"]

    assert ts == _payload()


def test_default_window_follows_the_backend_signature():
    assert tools._default_window() == dt.timedelta(days=365)


def test_stored_series_ending_early_warns(fake, monkeypatch):
    monkeypatch.setattr(tools, "stored_span", lambda ticker: (dt.date(2010, 1, 4), dt.date(2024, 1, 10)))

    ts = tools.get_instrument("OLD.L", include=["timeseries"], start_date="2023-01-01", end_date="2024-06-28")[
        "timeseries"
    ]

    assert "stored_from" not in ts
    assert ts["stored_to"] == "2024-01-10"
    assert len(ts["warnings"]) == 1


def test_a_few_days_stale_is_not_flagged(fake, monkeypatch):
    monkeypatch.setattr(
        tools, "stored_span", lambda ticker: (dt.date(2010, 1, 4), dt.date.today() - dt.timedelta(days=4))
    )

    ts = tools.get_instrument("VHYL.L", include=["timeseries"])["timeseries"]

    assert ts == _payload()


def test_nothing_stored_warns_without_reading_the_backend(fake, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("backend read for an unstored series")

    monkeypatch.setattr(tools, "stored_span", lambda ticker: None)
    monkeypatch.setattr(tools, "timeseries_for_ticker", boom)

    ts = tools.get_instrument("NONE.L", include=["timeseries"], start_date="2024-01-01", fields=["ohlcv"])["timeseries"]

    assert ts == {
        "prices": [],
        "mini": {"7": [], "30": [], "180": []},
        "stored_from": None,
        "warnings": ["No price history is stored for NONE.L; get_instrument never fetches."],
    }
    assert fake["range"] == []


def test_metadata_only_does_not_read_coverage(fake, monkeypatch):
    def boom(ticker):
        raise AssertionError("coverage read without a timeseries")

    monkeypatch.setattr(tools, "stored_span", boom)

    result = tools.get_instrument("VHYL.L", include=["metadata"])

    assert result == {"ticker": "VHYL.L", "metadata": {"ticker": "VHYL.L"}}


@pytest.fixture
def live_cache(tmp_path, monkeypatch):
    """The real backend in live mode (as the MCP server runs) over an empty temp cache.

    Fetches and background-refresh requests are recorded, not made: the backend
    serves the cache anyway when a fetch raises, so raising would hide one.
    """
    (tmp_path / "meta").mkdir()
    calls = {"fetches": [], "queued": [], "meta": tmp_path / "meta"}

    def no_fetch(*args, **kwargs):
        calls["fetches"].append(kwargs)
        return pd.DataFrame()

    # Offline mode serves the cache anyway, so it would hide a live fetch.
    monkeypatch.setattr(ts_cache, "OFFLINE_MODE", False)
    monkeypatch.setattr(ts_cache.config, "offline_mode", False)
    monkeypatch.setattr(ts_cache, "_CACHE_BASE", str(tmp_path))
    monkeypatch.setattr(ts_cache, "fetch_meta_timeseries", no_fetch)
    monkeypatch.setattr(ts_cache.refresh_queue, "enqueue", lambda *key: calls["queued"].append(key))
    ts_cache._memoized_range_cached.cache_clear()
    ts_cache._load_meta_timeseries_cached.cache_clear()
    monkeypatch.setattr(tools, "get_instrument_meta", lambda ticker: {})
    return calls


def _store_short_series(meta):
    """SHORT.L stored for three days in March 2024 only; returns the parquet path."""
    stored = pd.DataFrame(
        {
            "Date": pd.to_datetime(["2024-03-01", "2024-03-04", "2024-03-05"]),
            "Open": [10.0, 11.0, 12.0],
            "High": [10.0, 11.0, 12.0],
            "Low": [10.0, 11.0, 12.0],
            "Close": [10.0, 11.0, 12.0],
            "Volume": [100.0, 100.0, 100.0],
            "Ticker": ["SHORT.L"] * 3,
            "Source": ["Yahoo"] * 3,
        }
    )
    path = meta / "SHORT_L.parquet"
    stored.to_parquet(path, index=False)
    return path


def test_start_before_stored_history_leaves_the_cache_file_untouched(live_cache):
    """End to end through the real backend: no fetch and no parquet write (#648)."""
    path = _store_short_series(live_cache["meta"])
    before = path.read_bytes()

    ts = tools.get_instrument("SHORT.L", include=["timeseries"], start_date="2015-12-01", end_date="2024-03-05")[
        "timeseries"
    ]

    assert live_cache["fetches"] == []
    assert live_cache["queued"] == []  # nor a background refresh (a historical window needs none)
    assert path.read_bytes() == before
    assert [row["date"] for row in ts["prices"]] == ["2024-03-01", "2024-03-04", "2024-03-05"]
    assert ts["stored_from"] == "2024-03-01"


def test_window_after_the_stored_series_says_so(live_cache):
    """A series that stopped updating says where it ends instead of returning nothing silently (#648).

    The backend's cache-only last-close fallback lies outside the requested
    window, so timeseries_for_ticker filters it out; the warning is the signal.
    """
    path = _store_short_series(live_cache["meta"])
    before = path.read_bytes()

    ts = tools.get_instrument("SHORT.L", include=["timeseries"])["timeseries"]

    assert live_cache["fetches"] == []
    assert path.read_bytes() == before
    assert ts["prices"] == []
    assert ts["stored_to"] == "2024-03-05"
    assert ts["warnings"][-1].startswith("Stored history for SHORT.L ends on 2024-03-05, before the requested end")


@pytest.mark.parametrize("dates", [{}, {"start_date": "2015-12-01", "end_date": "2024-03-05"}])
def test_unstored_ticker_is_not_primed(live_cache, dates):
    """No fetch, no queued refresh and no new parquet for a series that isn't stored (#648)."""
    ts = tools.get_instrument("NOTHING.L", include=["timeseries"], **dates)["timeseries"]

    assert live_cache["fetches"] == []
    assert live_cache["queued"] == []
    assert list(live_cache["meta"].iterdir()) == []
    assert ts["prices"] == [] and ts["stored_from"] is None


# resolve_series deliberately calls a private backend helper; every other test
# here fakes it, so this one runs the real one to catch a rename in nestfeather.
@pytest.mark.parametrize(
    "ticker, expected",
    [("VHYL.L", ("VHYL", "L")), ("vhyl.l", ("VHYL", "L")), ("BP.", ("BP", "L")), ("", None)],
)
def test_resolve_series_uses_the_real_backend_resolver(ticker, expected):
    assert timeseries_fields.resolve_series(ticker) == expected
