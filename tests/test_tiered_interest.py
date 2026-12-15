"""Tiered interest: a rate that depends on the balance, alongside the simple rate."""

import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import config
from backend.interest import accrual
from backend.interest.accrual import (
    TIER_BASIS_BANDED,
    TIER_BASIS_WHOLE,
    InterestSettingsError,
    InterestTier,
    compute_tiered_interest_minor,
    interest_settings,
    parse_tiers,
)

OWNER = "alice"
ACCOUNT = "isa"
TIERS = [{"up_to": 5000, "rate": 1.5}, {"up_to": 20000, "rate": 3}, {"up_to": None, "rate": 4.5}]
YEAR = 365


def _write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _seed(owner_dir, deposit_minor, **settings):
    _write(
        owner_dir / f"{ACCOUNT}.json",
        {"owner": OWNER, "account_type": "ISA", "currency": "GBP", "holdings": [], **settings},
    )
    _write(
        owner_dir / f"{ACCOUNT}_transactions.json",
        {
            "owner": OWNER,
            "account_type": "ISA",
            "transactions": [
                {
                    "type": "DEPOSIT",
                    "date": (date.today() - timedelta(days=60)).isoformat(),
                    "amount_minor": deposit_minor,
                    "currency": "GBP",
                }
            ],
        },
    )


@pytest.fixture
def owner_dir(tmp_path):
    root = tmp_path / OWNER
    _write(root / "person.json", {"owner": OWNER, "holdings": [], "viewers": []})
    return root


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "accounts_root", tmp_path)
    monkeypatch.setattr(config, "disable_auth", True)
    return TestClient(create_app())


def _tiers():
    return parse_tiers(TIERS)


# ─────────────────────────── the calculation ───────────────────────────


def test_banded_pays_each_slice_at_its_own_rate():
    # 1,000,000p over a year = £10,000: £5,000 at 1.5% + £5,000 at 3%.
    assert compute_tiered_interest_minor(1_000_000, _tiers(), TIER_BASIS_BANDED, YEAR) == 22_500


def test_whole_pays_the_whole_balance_at_the_tier_it_reaches():
    assert compute_tiered_interest_minor(1_000_000, _tiers(), TIER_BASIS_WHOLE, YEAR) == 30_000


def test_a_balance_on_a_boundary_stays_in_the_lower_tier():
    assert compute_tiered_interest_minor(500_000, _tiers(), TIER_BASIS_WHOLE, YEAR) == 7_500


def test_the_open_ended_tier_takes_everything_above():
    # £30,000: 5,000@1.5 + 15,000@3 + 10,000@4.5 = 75 + 450 + 450
    assert compute_tiered_interest_minor(3_000_000, _tiers(), TIER_BASIS_BANDED, YEAR) == 97_500


def test_nothing_is_earned_on_no_balance_or_no_days():
    assert compute_tiered_interest_minor(0, _tiers(), TIER_BASIS_BANDED, YEAR) == 0
    assert compute_tiered_interest_minor(1_000_000, _tiers(), TIER_BASIS_BANDED, 0) == 0


def test_effective_rate_is_the_overall_rate_on_the_balance():
    settings = interest_settings({"interest_tiers": json.dumps(TIERS)})
    assert settings.effective_rate_pct(1_000_000) == 2.25
    assert settings.effective_rate_pct(0) == 1.5


# ─────────────────────────── validation ───────────────────────────


@pytest.mark.parametrize(
    "tiers",
    [
        [{"up_to": None, "rate": 3}],  # one tier is just a simple rate
        [{"up_to": 5000, "rate": 1}, {"up_to": 5000, "rate": 2}, {"up_to": None, "rate": 3}],  # not rising
        [{"up_to": 5000, "rate": 1}, {"up_to": 9000, "rate": 2}],  # last tier is capped
        [{"up_to": None, "rate": 1}, {"up_to": None, "rate": 2}],  # open-ended before the end
        [{"up_to": 5000, "rate": 0}, {"up_to": None, "rate": 2}],  # rate out of range
        [{"up_to": 5000, "rate": 30}, {"up_to": None, "rate": 2}],
        "not json",
    ],
)
def test_unusable_tiers_are_rejected(tiers):
    with pytest.raises(InterestSettingsError):
        parse_tiers(tiers)


def test_unusable_stored_tiers_read_as_untiered():
    assert not interest_settings({"interest_tiers": "garbage", "interest_rate": "2"}).is_tiered
    assert interest_settings({"interest_tiers": "garbage", "interest_rate": "2"}).rate_pct == 2.0


def test_tiers_replace_a_stored_single_rate():
    settings = interest_settings({"interest_tiers": json.dumps(TIERS), "interest_rate": "9"})
    assert settings.is_tiered and settings.rate_pct is None and settings.can_generate


def test_tiers_may_be_hand_written_as_a_list():
    assert interest_settings({"interest_tiers": TIERS}).tiers == _tiers()


# ─────────────────────────── account settings route ───────────────────────────


def test_setting_tiers_replaces_the_single_rate(client, owner_dir):
    _seed(owner_dir, 100_000, interest_rate="4.25")

    resp = client.patch(f"/accounts/{OWNER}/{ACCOUNT}", json={"interest_tiers": TIERS, "interest_tier_basis": "whole"})

    assert resp.status_code == 200
    stored = _read(owner_dir / f"{ACCOUNT}.json")
    assert "interest_rate" not in stored
    assert json.loads(stored["interest_tiers"]) == TIERS
    assert stored["interest_tier_basis"] == "whole"
    assert resp.json()["interest_tier_basis"] == "whole"


def test_setting_a_single_rate_replaces_the_tiers(client, owner_dir):
    _seed(owner_dir, 100_000, interest_tiers=json.dumps(TIERS), interest_tier_basis="whole")

    resp = client.patch(f"/accounts/{OWNER}/{ACCOUNT}", json={"interest_rate": 3.5})

    assert resp.status_code == 200
    stored = _read(owner_dir / f"{ACCOUNT}.json")
    assert stored["interest_rate"] == "3.5"
    assert "interest_tiers" not in stored and "interest_tier_basis" not in stored


def test_null_tiers_clear_them(client, owner_dir):
    _seed(owner_dir, 100_000, interest_tiers=json.dumps(TIERS), interest_tier_basis="banded")

    assert client.patch(f"/accounts/{OWNER}/{ACCOUNT}", json={"interest_tiers": None}).status_code == 200

    stored = _read(owner_dir / f"{ACCOUNT}.json")
    assert "interest_tiers" not in stored and "interest_tier_basis" not in stored


def test_tiers_survive_an_unrelated_edit(client, owner_dir):
    _seed(owner_dir, 100_000, interest_tiers=json.dumps(TIERS), interest_tier_basis="whole")

    client.patch(f"/accounts/{OWNER}/{ACCOUNT}", json={"display_name": "Rainy day"})

    stored = _read(owner_dir / f"{ACCOUNT}.json")
    assert json.loads(stored["interest_tiers"]) == TIERS and stored["interest_tier_basis"] == "whole"


def test_the_basis_can_change_on_its_own(client, owner_dir):
    _seed(owner_dir, 100_000, interest_tiers=json.dumps(TIERS), interest_tier_basis="banded")

    client.patch(f"/accounts/{OWNER}/{ACCOUNT}", json={"interest_tier_basis": "whole"})

    assert _read(owner_dir / f"{ACCOUNT}.json")["interest_tier_basis"] == "whole"


def test_a_rate_and_tiers_together_are_refused(client, owner_dir):
    _seed(owner_dir, 100_000)

    resp = client.patch(f"/accounts/{OWNER}/{ACCOUNT}", json={"interest_rate": 3, "interest_tiers": TIERS})

    assert resp.status_code == 400


@pytest.mark.parametrize(
    "tiers",
    [
        [{"up_to": None, "rate": 3}],
        [{"up_to": 9000, "rate": 1}, {"up_to": 5000, "rate": 2}, {"up_to": None, "rate": 3}],
        [{"up_to": 5000, "rate": 1}, {"up_to": 9000, "rate": 2}],
        [{"up_to": 5000, "rate": 99}, {"up_to": None, "rate": 2}],
    ],
)
def test_bad_tiers_are_rejected_and_nothing_is_stored(client, owner_dir, tiers):
    _seed(owner_dir, 100_000, interest_rate="4")

    resp = client.patch(f"/accounts/{OWNER}/{ACCOUNT}", json={"interest_tiers": tiers})

    assert resp.status_code in (400, 422)
    assert _read(owner_dir / f"{ACCOUNT}.json")["interest_rate"] == "4"


def test_a_new_account_can_be_created_tiered(client, owner_dir):
    resp = client.post(
        "/accounts",
        json={"owner": OWNER, "account_type": "savings", "interest_tiers": TIERS, "interest_tier_basis": "banded"},
    )

    assert resp.status_code == 201
    stored = _read(owner_dir / "savings.json")
    assert json.loads(stored["interest_tiers"]) == TIERS
    assert "interest_rate" not in stored


# ─────────────────────────── generated interest ───────────────────────────


def test_generation_books_tiered_interest_with_its_overall_rate(client, owner_dir):
    _seed(owner_dir, 1_000_000, interest_tiers=json.dumps(TIERS), interest_tier_basis="banded", interest_day=5)

    resp = client.post(f"/accounts/{OWNER}/{ACCOUNT}/interest/generate", json={"as_of": date.today().isoformat()})
    body = resp.json()

    assert resp.status_code == 200, body
    assert body["status"] == "booked"
    assert body["amount_minor"] == round(22_500 * body["days"] / YEAR)
    assert body["rate_pct"] == 2.25
    row = _read(owner_dir / f"{ACCOUNT}_transactions.json")["transactions"][-1]
    assert row["generated_interest_rate"] == 2.25
    assert "Tiered" in row["reason"]


def test_an_explicit_rate_overrides_the_tiers_for_one_booking(client, owner_dir):
    _seed(owner_dir, 1_000_000, interest_tiers=json.dumps(TIERS), interest_day=5)

    body = client.post(f"/accounts/{OWNER}/{ACCOUNT}/interest/generate", json={"rate": 5, "dry_run": True}).json()

    assert body["rate_pct"] == 5
    assert body["amount_minor"] == round(1_000_000 * 5 / 100 * body["days"] / YEAR)


def test_a_tiered_account_needs_no_separate_rate_to_generate():
    assert accrual.InterestSettings(tiers=(InterestTier(2.0, 100.0), InterestTier(3.0))).can_generate
