import json

import httpx
import pytest

from backend.chat import anthropic_messages as am
from backend.chat import openai_compat_agent, providers
from backend.chat.providers import AiUnavailable
from backend.config import Config


def _tool_spec(name="get_thing"):
    return {"type": "function", "function": {"name": name, "description": "d", "parameters": {"type": "object"}}}


def test_request_merges_tool_results_and_reminder_into_one_user_turn():
    messages = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "get_thing", "arguments": '{"a": 1}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "Tool call failed: boom"},
        {"role": "user", "content": "reminder"},
    ]

    body = am.to_request("claude-sonnet-5-5", messages, [_tool_spec()], max_tokens=50)

    assert body["system"] == "be brief"
    assert body["max_tokens"] == 50
    assert body["tools"] == [{"name": "get_thing", "description": "d", "input_schema": {"type": "object"}}]
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert body["messages"][1]["content"] == [{"type": "tool_use", "id": "t1", "name": "get_thing", "input": {"a": 1}}]
    assert [b["type"] for b in body["messages"][2]["content"]] == ["tool_result", "text"]


def test_request_defaults_max_tokens_and_omits_empty_tools():
    body = am.to_request("m", [{"role": "user", "content": "hi"}], [])
    assert body["max_tokens"] == am.DEFAULT_MAX_TOKENS
    assert "tools" not in body and "system" not in body


def test_response_becomes_openai_shaped_message():
    message, tokens_in, tokens_out = am.from_response(
        {
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "id": "t9", "name": "get_thing", "input": {"x": 2}},
            ],
            "usage": {"input_tokens": 7, "output_tokens": 3},
        }
    )
    assert message["content"] == "ok"
    assert message["tool_calls"][0]["id"] == "t9"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"x": 2}
    assert (tokens_in, tokens_out) == (7, 3)


def test_headers_use_x_api_key_not_bearer():
    assert am.headers("k") == {"anthropic-version": am.ANTHROPIC_VERSION, "x-api-key": "k"}


async def test_complete_posts_to_messages_endpoint():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        message, _, _ = await am.complete(
            client,
            base_url="https://api.anthropic.com/v1/",
            model="m",
            messages=[{"role": "user", "content": "x"}],
            tools=[],
        )

    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert message["content"] == "hello"


def test_defaults_for_new_providers():
    cfg = Config(chat_provider="anthropic")
    choice = providers.ai_for_provider(cfg, "anthropic")
    assert (choice.base_url, choice.model) == (am.ANTHROPIC_BASE_URL, "claude-sonnet-5-5")
    assert providers.ai_for_provider(cfg, "openai").base_url == "https://api.openai.com/v1"


@pytest.mark.parametrize("provider,env", [("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY")])
def test_hosted_providers_require_their_key(monkeypatch, provider, env):
    monkeypatch.delenv(env, raising=False)
    with pytest.raises(RuntimeError, match=env):
        providers.require_api_key(provider)
    monkeypatch.setenv(env, "k")
    assert providers.require_api_key(provider) == "k"
    assert providers.require_api_key("ollama") is None


async def test_chat_turn_forwards_anthropic_style(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    captured = {}

    async def fake(message, history, **kwargs):
        captured.update(kwargs)
        return "r"

    monkeypatch.setattr(providers.openai_compat_agent, "run_chat_turn", fake)
    reply = await providers.run_configured_chat_turn(
        "hi", [], cfg=Config(chat_provider="anthropic"), mcp_server_url="http://x/mcp"
    )
    assert reply == "r"
    assert captured["api_style"] == "anthropic"
    assert captured["api_key"] == "sk-ant"
    assert captured["model"] == "claude-sonnet-5-5"


async def test_openai_uses_max_completion_tokens():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})

    class Limits:
        max_tokens = 99

        def add_usage(self, *_):
            pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await openai_compat_agent._complete(
            client,
            base_url="https://proxy.example/v1",
            model="gpt-5",
            messages=[],
            tools=[],
            limits=Limits(),
            api_style="openai",
        )
    assert seen["max_completion_tokens"] == 99 and "max_tokens" not in seen


async def test_extraction_uses_anthropic_messages(monkeypatch):
    from backend.reconciliation import extract

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers["x-api-key"]
        return httpx.Response(200, json={"content": [{"type": "text", "text": "{}"}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(extract.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    out = await extract._complete_openai_compat("p", Config(chat_provider="anthropic"))
    assert out == "{}" and seen == {"url": "https://api.anthropic.com/v1/messages", "key": "sk-ant"}

    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(AiUnavailable, match="ANTHROPIC_API_KEY"):
        await extract._complete_openai_compat("p", Config(chat_provider="anthropic"))


def test_fund_upkeep_step_needs_a_key_except_ollama(monkeypatch):
    from backend.fund_upkeep import charges_agent

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert charges_agent.openai_compat_step(Config(chat_provider="anthropic")) is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert charges_agent.openai_compat_step(Config(chat_provider="anthropic")) is not None
    assert charges_agent.openai_compat_step(Config(chat_provider="ollama")) is not None
