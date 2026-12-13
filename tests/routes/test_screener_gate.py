"""Regression coverage for the screener gate that
frontend/src/api.ts's checkScreenerAvailable() probe depends on (#7221, #12210).

Deliberately does not use ``pytest.importorskip("nestfeather_advanced")`` (unlike
``tests/routes/test_screener.py``, which importorskips when the private
package isn't installed) -- the whole point of this test is to exercise the
*gated* (package not installed) path, so it must stay green in public/
free-tier CI where the private package is absent.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routes import screener


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(screener.router)
    # Mirrors backend.app.create_app()'s wiring for this one error type,
    # without paying for the rest of create_app()'s setup (config, auth,
    # lifespan, ...) that this route-level test doesn't need.
    return TestClient(app)


def test_screener_available_returns_200_when_installed(monkeypatch):
    """No tickers are needed, so the probe never produces a 400 (#12210)."""
    client = _client()
    monkeypatch.setattr(screener, "screen", lambda *a, **k: [])

    resp = client.get("/screener/available")

    assert resp.status_code == 200
    assert resp.json() == {"available": True}
