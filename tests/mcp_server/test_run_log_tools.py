"""get_run_log (#223), against the backend's real run-record store in a temp directory."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend import logging_setup
from backend.bots import registry, runs
from backend.utils import telegram_utils
from nestfeather_advanced.mcp_server import run_log_tools
from nestfeather_advanced.mcp_server.run_log_tools import error_line, get_run_log

T0 = datetime(2026, 9, 29, 6, 0, tzinfo=timezone.utc)
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/app/backend/bots/runner.py", line 300, in execute\n'
    "    result = bot.run(context, settings)\n"
    '  File "/app/backend/bots/adapters/prices.py", line 12, in run\n'
    "    fetch(token=abc123)\n"
    "RuntimeError: upstream 503 api_key=SUPERSECRET for AAPL\n"
)


def _record(bot_id, run_id, started, **kw):
    fields = dict(
        id=run_id,
        bot_id=bot_id,
        trigger="schedule",
        status="ok",
        started_at=started,
        finished_at=started + timedelta(seconds=5),
        duration_seconds=5.0,
    )
    return runs.RunRecord(**{**fields, **kw})


@pytest.fixture(autouse=True)
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("BOTS_STORAGE_URI", f"file://{tmp_path}")
    monkeypatch.setattr(
        registry, "list_bots", lambda: [SimpleNamespace(id="price-refresh"), SimpleNamespace(id="dividends")]
    )
    runs.save_run(
        _record(
            "price-refresh",
            "ok1",
            T0,
            summary="Updated 12 series",
            report={"updated": 12, "skipped": 0, "digest_items": [{"owner": "steve"}], "ok": True},
        )
    )
    runs.save_run(
        _record(
            "price-refresh", "bad1", T0 + timedelta(days=1), status="failed", summary="Failed: boom", error=TRACEBACK
        )
    )
    runs.save_run(_record("dividends", "div1", T0 + timedelta(hours=1), status="skipped", summary="Not due"))


def test_successful_run():
    run = next(r for r in get_run_log(job="price-refresh")["runs"] if r["run_id"] == "ok1")

    assert run == {
        "job": "price-refresh",
        "run_id": "ok1",
        "trigger": "schedule",
        "status": "ok",
        "started_at": "2026-09-29T06:00:00+00:00",
        "finished_at": "2026-09-29T06:00:05+00:00",
        "duration_seconds": 5.0,
        "summary": "Updated 12 series",
        "counts": {"updated": 12, "skipped": 0},
        "error": None,
    }


def test_failed_run_returns_final_error_line_only_with_secret_masked():
    result = get_run_log(job="price-refresh", limit=1)

    (run,) = result["runs"]
    assert run["status"] == "failed"
    assert run["error"] == "RuntimeError: upstream 503 api_key=***"
    text = str(result)
    assert "Traceback" not in text and "File " not in text and "SUPERSECRET" not in text


def test_filter_by_job_and_newest_first_across_jobs():
    only = get_run_log(job="dividends")
    assert [r["run_id"] for r in only["runs"]] == ["div1"]

    everything = get_run_log()
    assert [r["run_id"] for r in everything["runs"]] == ["bad1", "div1", "ok1"]
    assert everything["count"] == 3 and everything["unreadable"] == []


def test_since_and_limit():
    assert [r["run_id"] for r in get_run_log(since="2026-09-29T06:30:00")["runs"]] == ["bad1", "div1"]
    assert [r["run_id"] for r in get_run_log(since="2026-09-30")["runs"]] == ["bad1"]
    assert [r["run_id"] for r in get_run_log(limit=2)["runs"]] == ["bad1", "div1"]


@pytest.mark.parametrize(
    "kwargs", [{"limit": 0}, {"limit": 101}, {"limit": True}, {"since": "yesterday"}, {"job": "nope"}]
)
def test_bad_arguments_raise_tool_error(kwargs):
    with pytest.raises(ToolError):
        get_run_log(**kwargs)


def test_unreadable_job_is_reported_not_fatal(monkeypatch):
    real = runs.list_runs

    def flaky(bot_id, limit=None):
        if bot_id == "dividends":
            raise OSError("disk token=hunter2")
        return real(bot_id, limit)

    monkeypatch.setattr(runs, "list_runs", flaky)
    result = get_run_log()

    assert {r["job"] for r in result["runs"]} == {"price-refresh"}
    assert result["unreadable"] == [{"job": "dividends", "error": "OSError: disk token=***"}]


def test_registry_failure_is_tool_error(monkeypatch):
    def broken():
        raise RuntimeError("registry down")

    monkeypatch.setattr(registry, "list_bots", broken)
    with pytest.raises(ToolError, match="get_run_log failed: RuntimeError: registry down"):
        get_run_log()


def test_configured_telegram_token_is_redacted(monkeypatch):
    # mask_secrets resolves redact_token at call time, so patching its home module reaches it.
    monkeypatch.setattr(telegram_utils, "redact_token", lambda t: t.replace("1234:ABCD", "***"))
    runs.save_run(
        _record(
            "dividends",
            "tg",
            T0 + timedelta(days=2),
            status="failed",
            summary="Failed: bot1234:ABCD",
            error="Boom 1234:ABCD",
        )
    )

    (run,) = get_run_log(job="dividends", limit=1)["runs"]
    assert run["summary"] == "Failed: bot***" and run["error"] == "Boom ***"


def test_error_line_handling():
    assert error_line(None) is None and error_line("  \n") is None
    assert error_line("Bot timed out after 15 minutes") == "Bot timed out after 15 minutes"
    assert (
        error_line('Traceback (most recent call last):\n  File "x.py", line 1, in f\n    boom()')
        == run_log_tools.UNPARSEABLE
    )
    long = error_line("E: " + "x" * 1000)
    assert long is not None and len(long) == run_log_tools.MAX_TEXT_CHARS


@pytest.mark.parametrize(
    "raw, expected",
    [
        ('ValueError: bad {"token": "abc123"}', 'ValueError: bad {"token": "***"}'),
        ("ValueError: Authorization: Bearer abc.def", "ValueError: Authorization: Bearer ***"),
        ("RuntimeError: bad api_key='my secret value' end", "RuntimeError: bad api_key='***' end"),
        ("RuntimeError: api_key=my secret value", "RuntimeError: api_key=***"),
        ("Auth failed: password=hunter2 and more, retry", "Auth failed: password=***, retry"),
        ("Traceback (most recent call last):\n\tboom()", run_log_tools.UNPARSEABLE),
    ],
)
def test_error_line_masks_json_style_secrets_and_tab_indented_frames(raw, expected):
    line = error_line(raw)
    assert line == expected and "abc" not in line


def test_non_finite_counts_are_dropped():
    assert run_log_tools._counts({"a": 1, "b": float("inf"), "c": float("nan"), "d": True, "e": 2.5}) == {
        "a": 1,
        "e": 2.5,
    }


def test_chained_traceback_returns_the_final_exception_line_and_unterminated_quote_is_masked():
    chained = (
        'Traceback (most recent call last):\n  File "a.py", line 1, in f\n    x()\nKeyError: first\n\n'
        "During handling of the above exception, another exception occurred:\n\n"
        'Traceback (most recent call last):\n  File "a.py", line 3, in g\n    raise ValueError("second") from None\n'
        "ValueError: second"
    )
    assert error_line(chained) == "ValueError: second"
    assert error_line("RuntimeError: api_key='abc") == "RuntimeError: api_key='***"


@pytest.mark.parametrize(
    "text",
    [
        "RuntimeError: token bucket exhausted",
        "Please complete the password reset flow",
        "token refresh failed",
        "secret rotation scheduled",
        "RuntimeError: tokenizer=bert failed",
        "secretary=bob rejected the request",
        "passwordless=true is not supported",
        "authorization header missing",
    ],
)
def test_benign_text_is_not_masked(text):
    assert run_log_tools._clean(text) == text


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("api_key='abc", "api_key='***"),  # unterminated quote
        ("api_key='my secret value' end", "api_key='***' end"),
        ("GET /prices?token=abc123 failed", "GET /prices?token=*** failed"),
        ("https://x.test/c?a=1&access_token=abc&b=2 (timeout)", "https://x.test/c?a=1&access_token=***&b=2 (timeout)"),
        ("password: hunter2", "password: ***"),
        ("password='hunter2' x", "password='***' x"),
        ("Authorization: Basic dXNlcjpwYXNz rejected", "Authorization: Basic *** rejected"),
        ("Authorization: Bearer abc.def rejected", "Authorization: Bearer *** rejected"),
        ('{"Authorization": "Bearer abc.def"}', '{"Authorization": "Bearer ***"}'),
        ("aws_secret_access_key=abc", "aws_secret_access_key=***"),
        ("access_token=abc", "access_token=***"),
        ("authorization_code=abc", "authorization_code=***"),
        # A generic unquoted value may contain spaces, so it is masked to the next delimiter.
        ("api_key=abc123 failed to connect", "api_key=***"),
    ],
)
def test_secret_masking_table(raw, expected):
    assert run_log_tools._clean(raw) == expected


def test_running_run_has_null_finished_at_and_duration():
    started = T0 + timedelta(days=3)
    runs.save_run(_record("dividends", "run1", started, status="running", finished_at=None, duration_seconds=None))

    (run,) = get_run_log(job="dividends", limit=1)["runs"]
    assert run["status"] == "running" and run["finished_at"] is None and run["duration_seconds"] is None


def test_non_finite_duration_is_null():
    assert run_log_tools._duration(float("nan")) is None and run_log_tools._duration(0.0) == 0.0


def test_counts_keep_only_numeric_top_level_entries():
    report = {"updated": 12, "ok": True, "digest_items": [{"owner": "steve"}], "status": "ok", "nested": {"n": 1}}
    assert run_log_tools._counts(report) == {"updated": 12}
    assert run_log_tools._counts(None) == {}


def test_all_jobs_unreadable_returns_empty_runs(monkeypatch):
    def broken(bot_id, limit=None):
        raise OSError(f"{bot_id} unreadable password=hunter2")

    monkeypatch.setattr(runs, "list_runs", broken)
    result = get_run_log()

    assert result["count"] == 0 and result["runs"] == []
    assert result["unreadable"] == [
        {"job": "price-refresh", "error": "OSError: price-refresh unreadable password=***"},
        {"job": "dividends", "error": "OSError: dividends unreadable password=***"},
    ]


def test_run_record_coerces_naive_started_at_to_utc_on_load():
    # RunRecord coerces naive datetimes to UTC (backend.bots.runs). This pins that coercion, not
    # get_run_log's own _utc(); the model_construct test below covers that.
    naive = datetime(2026, 10, 1, 12, 0)
    runs.save_run(_record("dividends", "naive", naive, finished_at=None))

    result = get_run_log(job="dividends", since="2026-10-01T00:00:00")
    assert [r["run_id"] for r in result["runs"]] == ["naive"]
    assert result["runs"][0]["started_at"] == "2026-10-01T12:00:00+00:00"
    assert get_run_log(job="dividends", since="2026-10-02")["runs"] == []


def test_multi_line_plain_message_returns_last_line():
    assert error_line("Bot timed out\nretrying later") == "retrying later"


def test_multi_line_exception_message_keeps_the_exception_line():
    tb = 'Traceback (most recent call last):\n  File "a.py", line 3, in g\n    y()\nValueError: multi\nline two'
    assert error_line(tb) == "ValueError: multi"


def test_syntax_error_traceback():
    tb = (
        'Traceback (most recent call last):\n  File "a.py", line 1, in f\n    compile(src)\n'
        '  File "<string>", line 1\n    foo bar\n        ^\nSyntaxError: invalid syntax'
    )
    assert error_line(tb) == "SyntaxError: invalid syntax"


def test_truncated_chain_does_not_return_the_banner_or_an_earlier_exception():
    chained = (
        'Traceback (most recent call last):\n  File "a.py", line 1, in f\n    x()\nKeyError: first\n\n'
        "During handling of the above exception, another exception occurred:\n\n"
        'Traceback (most recent call last):\n  File "a.py", line 3, in g\n    y()'
    )
    assert error_line(chained) == run_log_tools.UNPARSEABLE


def test_tab_indented_lines_are_not_error_lines():
    assert error_line('Traceback (most recent call last):\n\tFile "a.py"\n\tboom()\nKeyError: k') == "KeyError: k"


def test_naive_started_at_that_bypasses_the_record_validator_is_treated_as_utc(monkeypatch):
    naive = runs.RunRecord.model_construct(
        id="n",
        bot_id="dividends",
        trigger="schedule",
        status="ok",
        started_at=datetime(2026, 10, 1, 12, 0),
        finished_at=None,
        duration_seconds=None,
        summary=None,
        report=None,
        error=None,
    )
    aware = _record("dividends", "a", datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(runs, "list_runs", lambda bot_id, limit=None: [naive, aware] if bot_id == "dividends" else [])

    result = get_run_log(job="dividends", since="2026-10-01T12:00:00")

    assert [r["run_id"] for r in result["runs"]] == ["a", "n"]
    assert result["runs"][1]["started_at"] == "2026-10-01T12:00:00+00:00"
    assert [r["run_id"] for r in get_run_log(job="dividends", since="2026-10-01T12:30:00")["runs"]] == ["a"]


def test_an_nestfeather_without_mask_secrets_refuses_rather_than_leak(monkeypatch):
    monkeypatch.delattr(logging_setup, "mask_secrets")  # looked up at call time, so the backend module is patched
    with pytest.raises(ToolError, match="mask_secrets"):
        get_run_log()
    with pytest.raises(ToolError, match="limit must be"):  # bad arguments are still reported first
        get_run_log(limit=0)
    with pytest.raises(ToolError, match="mask_secrets"):  # the public helper fails closed too
        error_line("RuntimeError: api_key=abc")
