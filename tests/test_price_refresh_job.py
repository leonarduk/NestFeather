import importlib
import sys
from types import SimpleNamespace

import backend.common.prices as prices


def _import_job(monkeypatch, env_value):
    sentinel = object()
    monkeypatch.setattr(prices, "refresh_prices", lambda: sentinel)
    monkeypatch.setenv("NESTFEATHER_ENABLE_TRADING_AGENT", env_value)

    sys.modules.pop("backend.bots.jobs.price_refresh", None)
    mod = importlib.import_module("backend.bots.jobs.price_refresh")

    agent_state = SimpleNamespace(called=False)

    def fake_run():
        agent_state.called = True

    monkeypatch.setattr(mod, "trading_agent", SimpleNamespace(run=fake_run))

    return mod, agent_state, sentinel


def test_run_called_when_enabled(monkeypatch):
    mod, agent, sentinel = _import_job(monkeypatch, "true")
    result = mod._run_refresh()
    assert agent.called is True
    assert result is sentinel


def test_run_not_called_when_disabled(monkeypatch):
    mod, agent, sentinel = _import_job(monkeypatch, "false")
    result = mod._run_refresh()
    assert agent.called is False
    assert result is sentinel


# ---------------------------------------------------------------------------
# refresh failure path
# ---------------------------------------------------------------------------


def _import_job_raising(monkeypatch, trading_agent_env="false"):
    def _raise():
        raise RuntimeError("quota exceeded")

    monkeypatch.setattr(prices, "refresh_prices", _raise)
    monkeypatch.setenv("NESTFEATHER_ENABLE_TRADING_AGENT", trading_agent_env)

    sys.modules.pop("backend.bots.jobs.price_refresh", None)
    return importlib.import_module("backend.bots.jobs.price_refresh")


def test_refresh_exception_returns_error_shape(monkeypatch):
    mod = _import_job_raising(monkeypatch)

    result = mod._run_refresh()

    assert result["error"] == "quota exceeded"
    assert result["tickers"] == []
    assert result["snapshot"] == {}
    assert "timestamp" in result


def test_trading_agent_not_called_when_refresh_fails(monkeypatch):
    mod = _import_job_raising(monkeypatch, trading_agent_env="true")

    agent_called = []
    monkeypatch.setattr(mod, "trading_agent", SimpleNamespace(run=lambda: agent_called.append(True)))

    mod._run_refresh()

    assert not agent_called, "trading agent must not run when refresh_prices() raises"
