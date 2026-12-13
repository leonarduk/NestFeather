import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routes.screener import RankedFundamentals, router

# Fields declared on RankedFundamentals that are route-only (not present on
# nestfeather_advanced.screener.Fundamentals) and are therefore allowed to exist
# only on this side of the comparison in
# test_ranked_fundamentals_matches_nestfeather_advanced_fundamentals below. This is
# an explicit allowlist, not a subset comparison, per nestfeather#6833
# acceptance criterion 4: a field missing from RankedFundamentals must fail,
# but a RankedFundamentals-only field is tolerated only if named here.
_ROUTE_ONLY_FIELDS = {"rank", "instrument_type", "sector"}


def test_screener_openapi_schema_matches_model_fields():
    """The OpenAPI schema for RankedFundamentals reflects the model's own
    fields exactly -- a genuine schema-generation check, not a hand-typed
    duplicate of the field list (nestfeather#6833)."""
    app = FastAPI()
    app.include_router(router)

    schema = app.openapi()["components"]["schemas"]["RankedFundamentals"]

    assert set(schema["properties"]) == set(RankedFundamentals.model_fields)
    assert set(schema["required"]) == {"ticker", "rank"}


def test_response_model_keeps_fundamentals_provenance():
    """source/as_of survive response_model filtering on a free-tier install,
    where the drift test below is skipped (nestfeather#9490)."""
    app = FastAPI()

    @app.get("/rows", response_model=list[RankedFundamentals])
    def rows():
        return [{"ticker": "AAA.L", "rank": 1, "source": "yahoo", "as_of": "2026-10-03"}]

    row = TestClient(app).get("/rows").json()[0]

    assert row["source"] == "yahoo"
    assert row["as_of"] == "2026-10-03"


def test_ranked_fundamentals_matches_nestfeather_advanced_fundamentals():
    """Detect drift between RankedFundamentals and nestfeather_advanced.screener.Fundamentals.

    RankedFundamentals (backend/routes/screener.py) is a fixed BaseModel that
    hand-lists every field of the private nestfeather_advanced.screener.Fundamentals
    model, because FastAPI's response_model filtering silently drops any
    field a route returns that isn't declared on the response model. If
    Fundamentals ever gains a field without RankedFundamentals being updated
    to match, paid-tier /screener API responses would silently stop
    including it -- worse than a merely cosmetic schema bug, because nothing
    would fail anywhere to reveal it.

    This test compares the two field-name sets by introspection on both
    sides (RankedFundamentals.model_fields vs Fundamentals.model_fields) --
    no new hand-typed field list. It fails loudly wherever nestfeather_advanced is
    importable, and skips cleanly (green build) where it is not, so fork PRs
    and free-tier public CI are unaffected (nestfeather#6833).
    """
    pytest.importorskip("nestfeather_advanced")
    from nestfeather_advanced.screener import Fundamentals

    advanced_fields = set(Fundamentals.model_fields)
    route_fields = set(RankedFundamentals.model_fields) - _ROUTE_ONLY_FIELDS

    # A field present in Fundamentals but missing from RankedFundamentals is
    # the silent-data-loss case and must fail.
    missing_from_route = advanced_fields - route_fields
    assert not missing_from_route, (
        "nestfeather_advanced.screener.Fundamentals has fields not declared on "
        f"RankedFundamentals: {sorted(missing_from_route)}. FastAPI's "
        "response_model filtering will silently drop them from every "
        "/screener API response -- add them to RankedFundamentals in "
        "backend/routes/screener.py."
    )

    # A field present only on RankedFundamentals is tolerated only if it is
    # an explicit, named exception (route-only fields like `rank`), never an
    # accident of using a one-directional subset comparison.
    route_only_extras = route_fields - advanced_fields
    assert not route_only_extras, (
        "RankedFundamentals has fields not present on "
        f"nestfeather_advanced.screener.Fundamentals and not in _ROUTE_ONLY_FIELDS: "
        f"{sorted(route_only_extras)}. Either remove them or add them to "
        "_ROUTE_ONLY_FIELDS in this test if intentional."
    )
