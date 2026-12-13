import pytest

from backend.chat import common
from tests.chat.fakes import FakeCallToolResult


def test_tool_result_to_content_joins_text_blocks():
    result = FakeCallToolResult("hello")
    assert common.tool_result_to_content(result) == [{"text": "hello"}]


def test_tool_result_to_content_preserves_non_text_block():
    class FakeStructuredBlock:
        def model_dump_json(self):
            return '{"type": "structured", "value": 1}'

    class FakeResult:
        content = [FakeStructuredBlock()]
        is_error = False

    content = common.tool_result_to_content(FakeResult())
    assert content == [{"text": '{"type": "structured", "value": 1}'}]


def test_validate_message_alternation_rejects_consecutive_same_role():
    messages = [
        {"role": "user", "content": [{"text": "a"}]},
        {"role": "user", "content": [{"text": "b"}]},
    ]
    with pytest.raises(ValueError, match="must alternate"):
        common.validate_message_alternation(messages)


def test_validate_message_alternation_accepts_proper_alternation():
    messages = [
        {"role": "user", "content": [{"text": "a"}]},
        {"role": "assistant", "content": [{"text": "b"}]},
        {"role": "user", "content": [{"text": "c"}]},
    ]
    common.validate_message_alternation(messages)  # must not raise


def test_validate_message_alternation_rejects_assistant_first_message():
    messages = [
        {"role": "assistant", "content": [{"text": "hi"}]},
        {"role": "user", "content": [{"text": "b"}]},
    ]
    with pytest.raises(ValueError, match="must start with a 'user' message"):
        common.validate_message_alternation(messages)


def test_iteration_cap_reply_raises_when_limits_ask_for_it():
    # A structured-output caller (the plan brief) keeps the old error at the cap.
    from backend.chat.turn_limits import TurnLimits

    with pytest.raises(RuntimeError, match="did not converge after 6 iterations"):
        common.iteration_cap_reply(6, [("get_market_rates", "{}")], TurnLimits(raise_at_cap=True))
    assert "get_market_rates:\n{}" in common.iteration_cap_reply(6, [("get_market_rates", "{}")], TurnLimits())


def test_iteration_cap_reply_includes_refusal_text():
    reply = common.iteration_cap_reply(2, [("get_market_rates", "REFUSED: cannot do that")])

    assert "get_market_rates:\nREFUSED: cannot do that" in reply


def test_iteration_cap_reply_bounds_results():
    long_text = "x" * (common.CAP_REPLY_MAX_CHARS_PER_RESULT + 50)
    results = [(f"tool_{i}", long_text) for i in range(common.CAP_REPLY_MAX_RESULTS + 2)]

    reply = common.iteration_cap_reply(3, results)

    assert "(3 steps)" in reply
    assert reply.count("... (truncated)") == common.CAP_REPLY_MAX_RESULTS
    assert "x" * (common.CAP_REPLY_MAX_CHARS_PER_RESULT + 1) not in reply
    assert f"tool_{common.CAP_REPLY_MAX_RESULTS}:" not in reply
    assert "(and 2 more tool results not shown)" in reply
