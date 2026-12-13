import datetime as dt

import pytest

from backend.bots.jobs import pension_report as lam


def _portfolio(owner="alice", dob="1990-01-01", email="alice@example.com", pot=10000.0):
    return {
        "owner": owner,
        "person": {"dob": dob, "email": email, "full_name": owner.title()},
        "accounts": [{"account_type": "sipp", "value_estimate_gbp": pot}],
    }


@pytest.fixture
def stub_environment(monkeypatch):
    monkeypatch.setattr(lam, "get_previous_snapshot", lambda owner: None)
    monkeypatch.setattr(lam, "ytd_baseline_pot_gbp", lambda previous, pot, today: pot)
    monkeypatch.setattr(lam, "previous_period_pot_gbp", lambda previous, pot: pot)
    monkeypatch.setattr(lam, "record_snapshot", lambda owner, *, pot_gbp, as_of: None)

    sent_emails = []
    monkeypatch.setattr(lam, "send_pension_report_email", lambda email, report: sent_emails.append((email, report)))

    return {"sent_emails": sent_emails}


def test_run_report_sends_report_for_each_portfolio(monkeypatch, stub_environment):
    monkeypatch.setattr(lam, "list_portfolios", lambda: [_portfolio()])

    result = lam._run_report()

    assert result == {"sent": 1, "errors": []}
    assert len(stub_environment["sent_emails"]) == 1
    email, report = stub_environment["sent_emails"][0]
    assert email == "alice@example.com"
    assert report.owner_name == "Alice"
    assert "Current pot value" in report.stats
    assert len(report.scenarios) == 3


def test_run_report_skips_owner_missing_email(monkeypatch, stub_environment):
    monkeypatch.setattr(lam, "list_portfolios", lambda: [_portfolio(email=None)])

    result = lam._run_report()

    assert result == {"sent": 0, "errors": []}
    assert stub_environment["sent_emails"] == []


def test_run_report_continues_after_per_owner_failure(monkeypatch, stub_environment):
    monkeypatch.setattr(
        lam,
        "list_portfolios",
        lambda: [_portfolio(owner="alice"), _portfolio(owner="bob", email="bob@example.com")],
    )

    def failing_send(email, report):
        if email == "alice@example.com":
            raise RuntimeError("SMTP outage")
        stub_environment["sent_emails"].append((email, report))

    monkeypatch.setattr(lam, "send_pension_report_email", failing_send)

    result = lam._run_report()

    assert result["sent"] == 1
    assert len(result["errors"]) == 1
    assert "alice" in result["errors"][0]


def test_run_report_returns_error_when_listing_portfolios_fails(monkeypatch, stub_environment):
    def raise_error():
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(lam, "list_portfolios", raise_error)

    result = lam._run_report()

    assert result["sent"] == 0
    assert "storage unavailable" in result["errors"][0]


def test_build_report_flags_large_drawdown(monkeypatch, stub_environment):
    monkeypatch.setattr(lam, "previous_period_pot_gbp", lambda previous, pot: 20000.0)
    monkeypatch.setattr(lam, "list_portfolios", lambda: [_portfolio(pot=15000.0)])

    lam._run_report()

    email, report = stub_environment["sent_emails"][0]
    assert any("dropped" in alert for alert in report.alerts)


def test_build_report_flags_shortfall_when_desired_income_configured(monkeypatch, stub_environment):
    monkeypatch.setenv("PENSION_REPORT_DESIRED_INCOME_ANNUAL", "8000")
    monkeypatch.setattr(lam, "list_portfolios", lambda: [_portfolio(pot=1000.0)])

    lam._run_report()

    email, report = stub_environment["sent_emails"][0]
    assert any("short of the" in alert for alert in report.alerts)


def test_build_report_for_owner_sanitises_owner_when_missing_dob_or_email(caplog):
    """Regression for issue #5261: the missing-dob/email skip warning must
    strip embedded newlines from the (user-supplied) owner name."""
    person = {"dob": None, "email": "alice@example.com"}
    with caplog.at_level("WARNING", logger=lam.logger.name):
        result = lam._build_report_for_owner("alice\nFAKE INJECTED LOG LINE", person, [], dt.date(2026, 1, 1))

    assert result is None
    warnings = [r for r in caplog.records if "missing dob or email" in r.message]
    assert len(warnings) == 1
    assert "\n" not in warnings[0].message
    assert "FAKE INJECTED LOG LINE" in warnings[0].message


def test_build_report_for_owner_sanitises_owner_when_invalid_dob(caplog):
    """Regression for issue #5261: the invalid-dob skip warning must strip
    embedded newlines from the (user-supplied) owner name."""
    person = {"dob": "not-a-date", "email": "alice@example.com"}
    with caplog.at_level("WARNING", logger=lam.logger.name):
        result = lam._build_report_for_owner("alice\nFAKE INJECTED LOG LINE", person, [], dt.date(2026, 1, 1))

    assert result is None
    warnings = [r for r in caplog.records if "invalid dob" in r.message]
    assert len(warnings) == 1
    assert "\n" not in warnings[0].message
    assert "FAKE INJECTED LOG LINE" in warnings[0].message


def test_run_report_sanitises_owner_on_per_owner_failure(monkeypatch, stub_environment, caplog):
    """Regression for issue #5261: the per-owner failure error log must strip
    embedded newlines from the (user-supplied) owner name."""

    def boom(owner, person, accounts, today):
        raise ValueError("boom")

    monkeypatch.setattr(lam, "_build_report_for_owner", boom)
    monkeypatch.setattr(lam, "list_portfolios", lambda: [_portfolio(owner="alice\nFAKE INJECTED LOG LINE")])

    with caplog.at_level("ERROR", logger=lam.logger.name):
        lam._run_report()

    errors = [r for r in caplog.records if "Pension report failed for owner" in r.message]
    assert len(errors) == 1
    assert "\n" not in errors[0].message
    assert "FAKE INJECTED LOG LINE" in errors[0].message
