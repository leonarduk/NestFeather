import json
import sys
import types
from pathlib import Path

import anyio
import pandas as pd
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import admin_tools as at
from nestfeather_advanced.mcp_server.tool_switches import TOOLSET_OF

GBP_INFO = at.ProviderInfo(currency="GBP", name="Gilt ETF", isin="-", quote_type="ETF")


def _history(closes, volumes=None, flat=()):
    dates = pd.bdate_range("2020-01-01", periods=len(closes))
    volumes = volumes or [1000.0] * len(closes)
    rows = []
    for i, (day, close, volume) in enumerate(zip(dates, closes, volumes)):
        spread = 0.0 if i in flat else 0.5
        rows.append(
            {
                "Date": day.date(),
                "Open": close,
                "High": close + spread,
                "Low": close - spread,
                "Close": close,
                "Volume": volume,
                "Ticker": "X.L",
                "Source": "Yahoo",
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A temporary data root with mocked provider, preview fetch and backfill."""
    root = tmp_path / "data"
    (root / "instruments" / "L").mkdir(parents=True)
    state = {"info": GBP_INFO, "history": _history([100.0 + i for i in range(30)]), "backfills": []}

    def targets(symbol, exchange):
        return at.Targets(
            data_root=root,
            instruments_dir=root / "instruments",
            scaling_overrides=root / "scaling_overrides.json",
            classification_overrides=root / "instrument_classification_overrides.json",
            timeseries_file=str(root / "timeseries" / "meta" / f"{symbol}_{exchange}.parquet"),
        )

    def backfill(full_ticker, days):
        state["backfills"].append((full_ticker, days))
        symbol, exchange = full_ticker.split(".")
        path = Path(targets(symbol, exchange).timeseries_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        state["history"].to_pickle(path)
        return True

    def stored(symbol, exchange):
        return pd.read_pickle(targets(symbol, exchange).timeseries_file)

    monkeypatch.setattr(at, "configured_targets", targets)
    monkeypatch.setattr(at, "lookup_provider", lambda symbol: state["info"])
    monkeypatch.setattr(at, "fetch_history_preview", lambda symbol, exchange, days: state["history"])
    monkeypatch.setattr(at, "backfill_history", backfill)
    monkeypatch.setattr(at, "load_stored_history", stored)
    state["root"] = root
    return state


def _files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_dry_run_is_the_default_and_writes_nothing(env):
    result = at.add_instrument("gltl.l")

    assert result["status"] == "dry_run"
    assert result["dry_run"] is True
    assert result["target_root"] == str(env["root"])
    assert result["files"]["instrument"]["content"]["currency"] == "GBP"
    assert result["history"]["rows"] == 30
    assert result["history"]["first_date"] == "2020-01-01"
    assert "price_basis" in result and "#9340" in result["price_basis"]
    assert _files(env["root"]) == []
    assert env["backfills"] == []


def test_real_run_writes_metadata_and_backfills(env):
    result = at.add_instrument("GLTL.L", dry_run=False, history_days=400)

    assert result["status"] == "written"
    path = env["root"] / "instruments" / "L" / "GLTL.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    assert list(meta)[:5] == ["ticker", "name", "exchange", "currency", "instrumentType"]
    assert meta["ticker"] == "GLTL.L" and meta["name"] == "Gilt ETF"
    assert meta["asset_class"] == "bond"
    assert env["backfills"] == [("GLTL.L", 400)]
    assert result["stored_history"]["rows"] == 30
    assert str(path) in result["files_written"]
    assert not (env["root"] / "scaling_overrides.json").exists()


def test_pence_quote_is_tagged_gbx_with_a_scaling_override(env):
    scaling = env["root"] / "scaling_overrides.json"
    scaling.write_bytes(b'{\r\n  "L": {\r\n    "VOD": 0.01\r\n  }\r\n}\r\n')
    env["info"] = at.ProviderInfo(currency="GBp", name="World ETF", isin="-", quote_type="ETF")

    dry = at.add_instrument("IWRD.L")
    assert dry["files"]["instrument"]["content"]["currency"] == "GBX"
    assert dry["files"]["scaling_override"]["entry"] == {"L": {"IWRD": 0.01}}
    assert dry["files"]["scaling_override"]["action"] == "add"
    assert b"IWRD" not in scaling.read_bytes()

    at.add_instrument("IWRD.L", dry_run=False)

    raw = scaling.read_bytes()
    assert json.loads(raw) == {"L": {"VOD": 0.01, "IWRD": 0.01}}
    assert raw.count(b"\r\n") == raw.count(b"\n")  # line endings kept


def test_conflicting_scaling_override_is_left_alone_with_a_warning(env):
    scaling = env["root"] / "scaling_overrides.json"
    scaling.write_text('{"L": {"IWRD": 1}}', encoding="utf-8")
    env["info"] = at.ProviderInfo(currency="GBp", name="World ETF", isin="-", quote_type="ETF")

    result = at.add_instrument("IWRD.L", dry_run=False)

    assert result["files"]["scaling_override"]["action"] == "conflict"
    assert any("left unchanged" in w for w in result["warnings"])
    assert json.loads(scaling.read_text(encoding="utf-8")) == {"L": {"IWRD": 1}}


@pytest.mark.parametrize("raw", ["-", "", "  ", None])
def test_isin_is_omitted_when_the_provider_supplies_none(env, raw):
    env["info"] = GBP_INFO._replace(isin=raw)

    result = at.add_instrument("GLTL.L")

    assert "isin" not in result["files"]["instrument"]["content"]
    assert any(w.startswith("no ISIN") for w in result["warnings"])


# "GB00B4WRCC6" is a real ISIN shape cut to 11 characters, so it fails the shape check, not just the check digit.
@pytest.mark.parametrize("raw", ["not-an-isin", "GB00B4WRCC6"])
def test_malformed_provider_isin_is_named_not_called_missing(env, raw):
    env["info"] = GBP_INFO._replace(isin=raw)

    result = at.add_instrument("GLTL.L")

    assert "isin" not in result["files"]["instrument"]["content"]
    assert f"the provider's ISIN {raw!r} is malformed, so none is written." in result["warnings"]
    assert not any(w.startswith("no ISIN") for w in result["warnings"])


def test_provider_isin_is_kept(env):
    env["info"] = at.ProviderInfo(currency="USD", name="Gold Miners", isin="US92189F1066", quote_type="ETF")

    result = at.add_instrument("GDX.N")

    assert result["files"]["instrument"]["content"]["isin"] == "US92189F1066"


@pytest.mark.parametrize("isin", ["US92189F1067", "GB00B4WRCH13"])
def test_provider_isin_with_a_bad_check_digit_is_dropped(env, isin):
    env["info"] = GBP_INFO._replace(isin=isin)

    result = at.add_instrument("GDX.N" if isin.startswith("US") else "GLTL.L")

    assert "isin" not in result["files"]["instrument"]["content"]
    assert f"the provider's ISIN {isin} fails its check digit, so none is written; add the right one by hand." in (
        result["warnings"]
    )
    assert not any(w.startswith("no ISIN") or "malformed" in w for w in result["warnings"])


@pytest.mark.parametrize("isin", ["US92189F1066", "GB00B4WRCH12", "IE00B8GKDB10", "US0378331005"])
def test_isin_check_digit_accepts_real_isins(isin):
    assert at.isin_check_digit_ok(isin)


# _clear_backend_caches reaches into private nestfeather caches; every add_instrument
# test fakes the backfill that calls it, so run it against the real backend here.
def test_clear_backend_caches_runs_against_the_real_backend():
    at._clear_backend_caches()


@pytest.mark.parametrize(
    ("ticker", "isin"),
    [
        ("BMY.L", "US1101221083"),  # Bloomsbury given Bristol-Myers' ISIN (nestfeather#9295)
        ("WIX.L", "IL0011301780"),  # Wickes given Wix.com's
        ("GLTL.N", "GB0033147751"),
    ],
)
def test_provider_isin_whose_prefix_does_not_fit_the_exchange_is_dropped(env, ticker, isin):
    env["info"] = GBP_INFO._replace(isin=isin)

    result = at.add_instrument(ticker)

    assert "isin" not in result["files"]["instrument"]["content"]
    assert any(isin in w and "does not fit exchange" in w for w in result["warnings"])
    assert not any(w.startswith("no ISIN") for w in result["warnings"])


@pytest.mark.parametrize(
    ("ticker", "isin"),
    [("GLTL.L", "GB00B4WRCH12"), ("IWRD.L", "IE00B0M62Q58"), ("PHAU.L", "JE00B1VS3770"), ("X.TO", "US1101221083")],
)
def test_provider_isin_that_fits_or_is_unchecked_is_kept(env, ticker, isin):
    env["info"] = GBP_INFO._replace(isin=isin)

    result = at.add_instrument(ticker)

    assert result["files"]["instrument"]["content"]["isin"] == isin


def test_history_preview_fetches_traded_closes(monkeypatch):
    calls = {}

    class FakeTicker:
        def __init__(self, symbol):
            calls["symbol"] = symbol

        def history(self, **kwargs):
            calls["kwargs"] = kwargs
            return pd.DataFrame()

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=FakeTicker))

    at.fetch_history_preview("GLTL", "L", 30)

    assert calls["symbol"] == "GLTL.L"
    assert calls["kwargs"]["auto_adjust"] is False


def test_existing_instrument_file_is_refused_and_not_overwritten(env):
    path = env["root"] / "instruments" / "L" / "GLTL.json"
    path.write_text('{"ticker": "GLTL.L"}', encoding="utf-8")

    for dry_run in (True, False):
        result = at.add_instrument("GLTL.L", dry_run=dry_run)
        assert result["status"] == "refused"
        assert any("already exists" in r for r in result["refusals"])

    assert path.read_text(encoding="utf-8") == '{"ticker": "GLTL.L"}'
    assert env["backfills"] == []


def test_scale_switch_is_refused_unless_allowed(env):
    # Euro cents to pounds: ~100x down that never reverts (like IBGS.L on 2009-01-02).
    env["history"] = _history([12000.0 + i for i in range(15)] + [119.0 + i * 0.1 for i in range(15)])

    refused = at.add_instrument("IBGS.L", dry_run=False)

    assert refused["status"] == "refused"
    switch = refused["history"]["scale_switches"][0]
    assert switch["date"] == "2020-01-22"
    assert switch["level_change"].endswith("x down")
    assert any("allow_scale_switch" in r for r in refused["refusals"])
    assert _files(env["root"]) == []

    allowed = at.add_instrument("IBGS.L", dry_run=False, allow_scale_switch=True)

    assert allowed["status"] == "written"
    assert (env["root"] / "instruments" / "L" / "IBGS.json").exists()


def test_a_one_day_spike_that_reverts_is_not_a_scale_switch(env):
    closes = [100.0] * 15 + [10000.0] + [100.0] * 15
    env["history"] = _history(closes)

    result = at.add_instrument("GLTL.L")

    assert result["history"]["scale_switches"] == []
    assert result["status"] == "dry_run"


def test_guard_drops_and_largest_moves_are_reported(env):
    closes = [100.0] * 10 + [130.0] + [100.0] * 10
    volumes = [1000.0] * 10 + [0.0] + [1000.0] * 10
    env["history"] = _history(closes, volumes, flat={10})

    history = at.add_instrument("GLTL.L")["history"]

    assert history["guard_drops"] == [{"date": "2020-01-15", "close": 130.0, "volume": 0.0, "source": "Yahoo"}]
    top = history["largest_moves"][0]
    assert top["change_pct"] == 30.0
    assert top["date"] == "2020-01-15"
    assert top["volume"] == 0.0  # the zero-volume spike row itself


def test_empty_history_or_missing_currency_is_refused(env):
    env["history"] = _history([])
    env["info"] = GBP_INFO._replace(currency=None)

    result = at.add_instrument("GLTL.L", dry_run=False)

    assert result["status"] == "refused"
    assert any("no quote currency" in r for r in result["refusals"])
    assert any("no price history" in r for r in result["refusals"])
    assert _files(env["root"]) == []


def test_failed_backfill_removes_the_new_instrument_file(env, monkeypatch):
    monkeypatch.setattr(at, "backfill_history", lambda ticker, days: False)

    with pytest.raises(ValueError, match="stored no history"):
        at.add_instrument("GLTL.L", dry_run=False)

    assert _files(env["root"]) == []


def test_failed_scaling_override_write_rolls_back_the_new_files(env, monkeypatch):
    scaling = env["root"] / "scaling_overrides.json"
    scaling.write_text('{"L": {"VOD": 0.01}}', encoding="utf-8")
    env["info"] = at.ProviderInfo(currency="GBp", name="World ETF", isin="-", quote_type="ETF")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(at.os, "replace", fail)

    with pytest.raises(ValueError, match="instrument file and timeseries file were removed"):
        at.add_instrument("IWRD.L", dry_run=False)

    assert _files(env["root"]) == ["scaling_overrides.json"]  # no temp file left behind either
    assert json.loads(scaling.read_text(encoding="utf-8")) == {"L": {"VOD": 0.01}}


def test_failed_scaling_override_write_keeps_a_timeseries_file_that_already_existed(env, monkeypatch):
    scaling = env["root"] / "scaling_overrides.json"
    scaling.write_text('{"L": {"VOD": 0.01}}', encoding="utf-8")
    env["info"] = at.ProviderInfo(currency="GBp", name="World ETF", isin="-", quote_type="ETF")
    existing = env["root"] / "timeseries" / "meta" / "IWRD_L.parquet"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"older history")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(at.os, "replace", fail)

    with pytest.raises(ValueError, match="the new instrument file was removed"):
        at.add_instrument("IWRD.L", dry_run=False)

    # Only this call's instrument file is undone; the pre-existing series (now merged into) stays.
    assert _files(env["root"]) == ["scaling_overrides.json", "timeseries/meta/IWRD_L.parquet"]
    assert json.loads(scaling.read_text(encoding="utf-8")) == {"L": {"VOD": 0.01}}


def test_malformed_scaling_overrides_fails_before_anything_is_written(env):
    (env["root"] / "scaling_overrides.json").write_text("{not json", encoding="utf-8")
    env["info"] = at.ProviderInfo(currency="GBp", name="World ETF", isin="-", quote_type="ETF")

    with pytest.raises(ValueError):
        at.add_instrument("IWRD.L", dry_run=False)

    assert _files(env["root"]) == ["scaling_overrides.json"]
    assert env["backfills"] == []


@pytest.mark.parametrize("ticker", ["GLTL", "", "GL/TL.L", "GLTL.ZZ", "../X.L"])
def test_bad_ticker_is_a_tool_error(env, ticker):
    server = MCPServer("t")
    at.register_admin_tools(server)

    with pytest.raises(ToolError):
        anyio.run(server.call_tool, "add_instrument", {"ticker": ticker})


def test_history_days_is_bounded(env):
    with pytest.raises(ValueError, match="history_days"):
        at.add_instrument("GLTL.L", history_days=0)
    with pytest.raises(ValueError, match="history_days"):
        at.add_instrument("GLTL.L", history_days=at.MAX_HISTORY_DAYS + 1)


def test_add_instrument_is_in_the_admin_toolset_only():
    assert TOOLSET_OF["add_instrument"] == "admin"


def test_add_instrument_is_on_the_main_server():
    from nestfeather_advanced.mcp_server import tools

    names = {t.name for t in anyio.run(MCPServer.list_tools, tools.mcp)}

    assert "add_instrument" in names


@pytest.mark.parametrize("raw, expected", [("GBp", "GBX"), ("GBX", "GBX"), ("gbp", "GBP"), ("USD", "USD"), ("", None)])
def test_provider_currency(raw, expected):
    assert at.provider_currency(raw) == expected


# ─────── proxy (#547) ───────


def _proxy(**overrides):
    proxy = {
        "daily": [{"ticker": "IGLT.L", "weight": 1.0, "currency": "GBP", "scale": 1.0, "from": None, "to": None}],
        "long_history": [{"column": "uk_govt_bond_10y", "weight": 1.0}],
        "basis": "total_return",
        "rationale": "UK gilts; IGLT is the closest stored series with history to 2007",
        "reviewed": "2026-10-05",
    }
    proxy.update(overrides)
    return proxy


def _store_series(root, *tickers):
    meta_dir = root / "timeseries" / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    for ticker in tickers:
        symbol, exchange = ticker.split(".")
        (meta_dir / f"{symbol}_{exchange}.parquet").write_bytes(b"x")


def test_no_proxy_means_no_proxy_report(env):
    result = at.add_instrument("GLTL.L")

    assert result["proxy"] is None
    assert "proxy" not in result["files"]["instrument"]["content"]


def test_valid_proxy_is_shown_in_the_dry_run_and_written(env):
    _store_series(env["root"], "IGLT.L")

    dry = at.add_instrument("GLTL.L", proxy=_proxy())

    assert dry["status"] == "dry_run"
    assert dry["proxy"] == {"block": _proxy(), "problems": []}
    assert dry["files"]["instrument"]["content"]["proxy"] == _proxy()
    assert not (env["root"] / "instruments" / "L" / "GLTL.json").exists()

    written = at.add_instrument("GLTL.L", dry_run=False, proxy=_proxy())

    assert written["status"] == "written"
    meta = json.loads((env["root"] / "instruments" / "L" / "GLTL.json").read_text(encoding="utf-8"))
    assert meta["proxy"] == _proxy()


def test_bad_weights_are_listed_in_the_dry_run_and_refuse_a_write(env):
    _store_series(env["root"], "IGLT.L", "IGLS.L")
    bad = _proxy(
        daily=[
            {"ticker": "IGLT.L", "weight": 0.5},
            {"ticker": "IGLS.L", "weight": 0.2},
        ]
    )

    dry = at.add_instrument("GLTL.L", proxy=bad)

    assert dry["status"] == "refused"
    assert dry["proxy"]["block"] == bad
    assert any("weights sum to 0.7" in p for p in dry["proxy"]["problems"])
    assert any("proxy block is invalid" in r and "weights sum to 0.7" in r for r in dry["refusals"])

    real = at.add_instrument("GLTL.L", dry_run=False, proxy=bad)

    assert real["status"] == "refused"
    assert not any(f.startswith("instruments") for f in _files(env["root"]))
    assert env["backfills"] == []


def test_proxy_ticker_must_be_a_stored_series(env):
    result = at.add_instrument("GLTL.L", dry_run=False, proxy=_proxy())

    assert result["status"] == "refused"
    assert any("unknown ticker IGLT.L" in p for p in result["proxy"]["problems"])
    assert env["backfills"] == []


def test_long_history_columns_come_from_the_csv_header(env):
    _store_series(env["root"], "IGLT.L")
    csv = env["root"] / "timeseries" / "long_history" / "annual_returns_gbp.csv"
    csv.parent.mkdir(parents=True)
    # gbp_per_usd is an FX level, never a return column, even though it is in the header.
    csv.write_text("year,uk_cash,gbp_per_usd\n2024,0.05,0.79\n", encoding="utf-8")

    gilts = at.add_instrument("GLTL.L", proxy=_proxy())
    fx = at.add_instrument("GLTL.L", proxy=_proxy(long_history=[{"column": "gbp_per_usd", "weight": 1.0}]))
    cash = at.add_instrument("GLTL.L", proxy=_proxy(long_history=[{"column": "uk_cash", "weight": 1.0}]))

    assert any("unknown long-history column 'uk_govt_bond_10y'" in p for p in gilts["proxy"]["problems"])
    assert any("unknown long-history column 'gbp_per_usd'" in p for p in fx["proxy"]["problems"])
    assert cash["proxy"]["problems"] == []


def test_proxy_is_accepted_through_the_mcp_tool(env):
    _store_series(env["root"], "IGLT.L")
    server = MCPServer("t")
    at.register_admin_tools(server)

    async def call():
        return await server.call_tool("add_instrument", {"ticker": "GLTL.L", "proxy": _proxy(reviewed=None)})

    text = json.dumps(anyio.run(call), default=str)  # whatever shape call_tool returns, it holds the report

    assert "proxy.reviewed is required" in text
