import pytest

from nestfeather_advanced.screener import Fundamentals
from nestfeather_advanced.screener import peers as peers_module
from nestfeather_advanced.screener.peers import find_sector_peers, peer_comparison

INSTRUMENTS = [
    {"ticker": "AAA.L", "sector": "Utilities"},
    {"ticker": "BBB.L", "sector": "utilities"},
    {"ticker": "CCC.L", "sector": "Utilities "},
    {"ticker": "DDD.L", "sector": "Utilities"},
    {"ticker": "EEE.L", "sector": "Energy"},
    {"ticker": "CASH.GBP", "sector": "Utilities"},
    {"ticker": "FFF.L", "sector": None},
]

FUNDAMENTALS = {
    "AAA.L": Fundamentals(ticker="AAA.L", pe_ratio=8.0, pb_ratio=1.0, ps_ratio=2.0, dividend_yield=0.05),
    "BBB.L": Fundamentals(ticker="BBB.L", pe_ratio=10.0, pb_ratio=1.0, ps_ratio=None, dividend_yield=0.04),
    "CCC.L": Fundamentals(ticker="CCC.L", pe_ratio=12.0, pb_ratio=-2.0, ps_ratio=3.0, dividend_yield=0.0),
    "DDD.L": Fundamentals(ticker="DDD.L", pe_ratio=14.0, pb_ratio=1.1, ps_ratio=None, dividend_yield=0.03),
}


@pytest.fixture
def tracked(monkeypatch):
    monkeypatch.setattr(peers_module, "list_instruments", lambda: INSTRUMENTS)
    monkeypatch.setattr(
        peers_module,
        "get_instrument_meta",
        lambda t: next((dict(i) for i in INSTRUMENTS if i["ticker"] == t), {}),
    )


def _fetch(ticker):
    return FUNDAMENTALS[ticker]


def test_find_sector_peers_matches_sector_case_insensitively_and_skips_self_and_cash():
    assert find_sector_peers("AAA.L", "UTILITIES", INSTRUMENTS) == ["BBB.L", "CCC.L", "DDD.L"]


def test_find_sector_peers_caps_the_peer_count():
    many = [{"ticker": f"T{i:02d}.L", "sector": "Energy"} for i in range(20)]
    assert len(find_sector_peers("X.L", "Energy", many, limit=5)) == 5


def test_peer_comparison_positions_each_multiple_against_the_peer_median(tracked):
    result = peer_comparison("aaa.l", fetch=_fetch)

    assert result["ticker"] == "AAA.L"
    assert result["sector"] == "Utilities"
    assert result["peers"] == ["BBB.L", "CCC.L", "DDD.L"]
    assert result["peers_failed"] == []

    pe = result["metrics"]["pe_ratio"]
    assert (pe["value"], pe["peer_median"], pe["peer_count"]) == (8.0, 12.0, 3)
    assert pe["vs_median_pct"] == -33.3
    assert pe["position"] == "below"

    # CCC's negative P/B is excluded, leaving only two usable peers.
    assert result["metrics"]["pb_ratio"]["peer_count"] == 2
    assert result["metrics"]["pb_ratio"]["position"] == "insufficient_peers"

    # A zero dividend yield is a real value, so it counts towards the median.
    dy = result["metrics"]["dividend_yield"]
    assert dy["peer_count"] == 3
    assert dy["peer_median"] == 0.03
    assert dy["position"] == "above"
    assert "not a fair-value estimate" in result["note"]


def test_peer_comparison_marks_values_within_band_as_in_line(tracked):
    own = FUNDAMENTALS["AAA.L"].model_copy(update={"pe_ratio": 12.5})

    result = peer_comparison("AAA.L", fetch=lambda t: own if t == "AAA.L" else _fetch(t))

    assert result["metrics"]["pe_ratio"]["position"] == "in_line"


def test_peer_comparison_flags_negative_own_multiple_as_not_comparable(tracked):
    own = FUNDAMENTALS["AAA.L"].model_copy(update={"pe_ratio": -4.0})

    result = peer_comparison("AAA.L", fetch=lambda t: own if t == "AAA.L" else _fetch(t))

    pe = result["metrics"]["pe_ratio"]
    assert pe["position"] == "not_comparable"
    assert pe["peer_median"] == 12.0
    assert pe["vs_median_pct"] is None


def test_peer_comparison_reports_peers_that_fail_to_fetch(tracked):
    def fetch(ticker):
        if ticker == "CCC.L":
            raise RuntimeError("provider down")
        return _fetch(ticker)

    result = peer_comparison("AAA.L", fetch=fetch)

    assert result["peers"] == ["BBB.L", "DDD.L"]
    assert result["peers_failed"] == ["CCC.L"]


def test_peer_comparison_uses_explicit_peers_over_the_sector(tracked):
    result = peer_comparison("EEE.L", peers=["bbb.l", "CCC.L", "DDD.L", "EEE.L"], fetch=_fetch_with_eee)

    assert result["peers"] == ["BBB.L", "CCC.L", "DDD.L"]


def test_peer_comparison_canonicalises_padded_epics(tracked, monkeypatch):
    # Only one- and two-character EPICs are dot-padded (BP., AV.); see
    # backend.common.ticker_utils.split_ticker.
    monkeypatch.setattr(
        peers_module, "list_instruments", lambda: INSTRUMENTS + [{"ticker": "GG.L", "sector": "Utilities"}]
    )
    monkeypatch.setattr(
        peers_module,
        "get_instrument_meta",
        lambda t: {"ticker": t, "sector": "Utilities"} if t == "GG.L" else {},
    )
    padded = {"GG.L": Fundamentals(ticker="GG.L", pe_ratio=9.0), "AA.L": Fundamentals(ticker="AA.L", pe_ratio=8.0)}
    seen = []

    def fetch(ticker):
        seen.append(ticker)
        return padded[ticker] if ticker in padded else _fetch(ticker)

    # "." names no instrument and is dropped rather than fetched as "".
    result = peer_comparison("GG.", peers=["aa.", "BBB.L", "GG.", "."], fetch=fetch)

    assert result["ticker"] == "GG.L"
    assert result["peers"] == ["AA.L", "BBB.L"]
    assert not {"GG.", "AA.", ""} & set(seen)


def _fetch_with_eee(ticker):
    return Fundamentals(ticker=ticker, pe_ratio=20.0) if ticker == "EEE.L" else _fetch(ticker)


def test_peer_comparison_without_sector_or_peers_raises(tracked):
    with pytest.raises(ValueError, match="No sector recorded for FFF.L"):
        peer_comparison("FFF.L", fetch=_fetch)


def test_peer_comparison_with_no_sector_peers_raises(tracked, monkeypatch):
    monkeypatch.setattr(peers_module, "list_instruments", lambda: [{"ticker": "EEE.L", "sector": "Energy"}])

    with pytest.raises(ValueError, match="No peers found for EEE.L"):
        peer_comparison("EEE.L", fetch=_fetch)


def test_peer_comparison_refuses_more_explicit_peers_than_it_compares(tracked):
    too_many = [f"P{i}.L" for i in range(peers_module.MAX_PEERS + 1)]

    with pytest.raises(ValueError, match=f"at most {peers_module.MAX_PEERS} peers"):
        peer_comparison("EEE.L", peers=too_many, fetch=_fetch_with_eee)


def test_peer_comparison_does_not_count_the_ticker_itself_against_the_cap(tracked):
    peers = [f"P{i}.L" for i in range(peers_module.MAX_PEERS)] + ["EEE.L"]

    result = peer_comparison("EEE.L", peers=peers, fetch=lambda t: Fundamentals(ticker=t, pe_ratio=10.0))

    assert len(result["peers"]) == peers_module.MAX_PEERS
