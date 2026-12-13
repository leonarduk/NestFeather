import anyio
import pytest
import requests
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import web_search as ws

KEY = "brave_super_secret_key"
ENV = {ws.KEY_ENV: KEY}

WEB_PAYLOAD = {
    "web": {
        "results": [
            {
                "title": "Scottish Mortgage <strong>shares</strong> jump",
                "url": "https://news.example.com/smt",
                "description": "Shares rose 8% after the trust&#x27;s <strong>results</strong>.",
                "age": "2 days ago",
                "page_age": "2026-10-02T08:00:00",
                "profile": {"name": "Example News"},
                "meta_url": {"hostname": "news.example.com"},
            },
            {"title": "No url", "description": "dropped"},
            {"title": "Bad scheme", "url": "javascript:alert(1)"},
            {"url": "https://other.example.org/x", "meta_url": {"hostname": "other.example.org"}},
        ]
    }
}


class FakeResponse:
    def __init__(self, status=200, payload=None, text="", raises_on_json=False):
        self.status_code = status
        self._payload = payload
        self.text = text
        self._raises = raises_on_json

    def json(self):
        if self._raises:
            raise ValueError("not json")
        return self._payload


class Recorder:
    def __init__(self, response=None, exc=None):
        self.response = response or FakeResponse(payload=WEB_PAYLOAD)
        self.exc = exc
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc:
            raise self.exc
        return self.response


def _search(get, **kwargs):
    kwargs.setdefault("query", "Scottish Mortgage share price")
    return ws.search(KEY, get=get, **kwargs)


def test_web_search_sends_query_and_key_and_returns_clean_results():
    get = Recorder()

    result = _search(get, query="  Scottish   Mortgage  results ", max_results=3, freshness="week")

    ((url, kwargs),) = get.calls
    assert url == "https://api.search.brave.com/res/v1/web/search"
    assert kwargs["params"] == {"q": "Scottish Mortgage results", "count": 3, "freshness": "pw", "result_filter": "web"}
    assert kwargs["headers"]["X-Subscription-Token"] == KEY
    assert kwargs["timeout"] == ws.TIMEOUT
    assert result == {
        "query": "Scottish Mortgage results",
        "kind": "web",
        "freshness": "week",
        "source": "brave",
        "returned": 2,
        "results": [
            {
                "title": "Scottish Mortgage shares jump",
                "url": "https://news.example.com/smt",
                "snippet": "Shares rose 8% after the trust's results.",
                "site": "Example News",
                "age": "2 days ago",
                "published": "2026-10-02T08:00:00",
            },
            {"url": "https://other.example.org/x", "site": "other.example.org"},
        ],
    }


def test_news_search_uses_the_news_endpoint_and_top_level_results():
    get = Recorder(FakeResponse(payload={"results": [{"title": "Dividend", "url": "https://n.example/d"}]}))

    result = _search(get, news=True, freshness="day")

    ((url, kwargs),) = get.calls
    assert kwargs["params"]["freshness"] == "pd"
    assert url == "https://api.search.brave.com/res/v1/news/search"
    assert "result_filter" not in kwargs["params"]
    assert result["kind"] == "news"
    assert result["results"] == [{"title": "Dividend", "url": "https://n.example/d"}]


def test_results_are_capped_at_max_results_and_snippets_truncated():
    items = [{"url": f"https://e.example/{i}", "description": "x" * 2000} for i in range(10)]
    get = Recorder(FakeResponse(payload={"web": {"results": items}}))

    result = _search(get, max_results=4)

    assert result["returned"] == 4
    assert len(result["results"][0]["snippet"]) == ws.MAX_SNIPPET_CHARS + 3


def test_missing_max_results_uses_the_default():
    get = Recorder()

    _search(get, max_results=None)

    assert get.calls[0][1]["params"]["count"] == ws.DEFAULT_RESULTS


def test_no_web_block_means_no_results():
    get = Recorder(FakeResponse(payload={"type": "search"}))

    assert _search(get)["results"] == []


@pytest.mark.parametrize(
    "url", ["https://e.example/a b", "https://e.example/\x00", "https://e.example/\n", "https://e.example/\x7f"]
)
def test_urls_with_whitespace_or_control_characters_are_dropped(url):
    get = Recorder(FakeResponse(payload={"web": {"results": [{"url": url}, {"url": "https://ok.example/"}]}}))

    assert _search(get)["results"] == [{"url": "https://ok.example/"}]


def test_blank_freshness_is_treated_as_unset():
    get = Recorder()

    result = _search(get, freshness="")

    assert "freshness" not in get.calls[0][1]["params"]
    assert result["freshness"] is None


def test_malformed_meta_url_and_profile_still_keep_the_result():
    item = {"url": "https://e.example/a", "title": "A", "meta_url": "e.example", "profile": ["x"]}
    get = Recorder(FakeResponse(payload={"web": {"results": [item]}}))

    assert _search(get)["results"] == [{"title": "A", "url": "https://e.example/a"}]


def test_missing_key_is_reported_without_calling_the_provider():
    get = Recorder()

    with pytest.raises(ValueError, match=ws.KEY_ENV):
        ws.search("", "anything", get=get)
    assert get.calls == []


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"query": "   "}, "query is required"),
        ({"query": None}, "query is required"),
        ({"query": "x" * 401}, "at most 400 characters"),
        ({"query": " ".join(["w"] * 51)}, "at most 50 words"),
        ({"max_results": 0}, "from 1 to 20"),
        ({"max_results": 21}, "from 1 to 20"),
        ({"max_results": True}, "integer"),
        ({"max_results": "5"}, "integer"),
        ({"freshness": "hour"}, "freshness must be one of"),
        ({"news": "yes"}, "news must be true or false"),
    ],
)
def test_bad_arguments_are_refused_before_any_request(kwargs, message):
    get = Recorder()

    with pytest.raises(ValueError, match=message):
        _search(get, **kwargs)
    assert get.calls == []


@pytest.mark.parametrize(
    "status, message",
    [
        (401, "rejected the API key"),
        (403, "rejected the API key"),
        (429, "rate limit"),
        (422, "rejected the request"),
        (500, "returned 500"),
    ],
)
def test_http_errors_are_explained_without_the_key(status, message):
    get = Recorder(FakeResponse(status=status, text="detail"))

    with pytest.raises(ValueError, match=message) as excinfo:
        _search(get)
    assert KEY not in str(excinfo.value)


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({"Retry-After": "30"}, "try again in 30 seconds"),
        ({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, "try again later"),
        ({}, "try again later"),
    ],
)
def test_429_surfaces_a_numeric_retry_after(headers, expected):
    response = FakeResponse(status=429)
    response.headers = headers

    with pytest.raises(ValueError, match=expected):
        _search(Recorder(response))


def test_network_error_is_reported():
    get = Recorder(exc=requests.ConnectionError("boom"))

    with pytest.raises(ValueError, match="Unable to reach the search provider"):
        _search(get)


@pytest.mark.parametrize(
    "response",
    [FakeResponse(raises_on_json=True), FakeResponse(payload=[]), FakeResponse(payload={"web": {"results": "x"}})],
)
def test_unexpected_payload_is_an_error(response):
    with pytest.raises(ValueError, match="unexpected response"):
        _search(Recorder(response))


def _call(server, **arguments):
    return anyio.run(server.call_tool, "search_web", arguments)


def test_registered_tool_reports_missing_key_as_tool_error():
    server = MCPServer("t")
    ws.register_web_search_tool(server, env={})

    with pytest.raises(ToolError, match="not configured"):
        _call(server, query="BP dividend")


def test_registered_tool_searches_with_the_env_key(monkeypatch):
    get = Recorder()
    monkeypatch.setattr(ws.requests, "get", get)
    server = MCPServer("t")
    ws.register_web_search_tool(server, env={ws.KEY_ENV: f"  {KEY} "})

    _call(server, query="BP dividend", max_results=2)

    assert get.calls[0][1]["headers"]["X-Subscription-Token"] == KEY
    assert get.calls[0][1]["params"]["count"] == 2


def test_key_and_query_are_never_logged(monkeypatch, caplog):
    monkeypatch.setattr(ws.requests, "get", Recorder())
    caplog.set_level("DEBUG", logger=ws.__name__)

    ws.search(KEY, "private holding query")

    assert KEY not in caplog.text
    assert "private holding query" not in caplog.text


def test_not_configured_reason_names_the_variable_only_when_the_key_is_missing():
    assert ws.not_configured_reason({}) == f"Web search is not configured: set {ws.KEY_ENV} to a Brave Search API key."
    assert ws.not_configured_reason({ws.KEY_ENV: "   "}) is not None
    assert ws.not_configured_reason({ws.KEY_ENV: KEY}) is None


def _listed_meta(server):
    from nestfeather_advanced.mcp_server.tool_switches import NOT_CONFIGURED_META_KEY

    (tool,) = anyio.run(server.list_tools)
    return (tool.meta or {}).get(NOT_CONFIGURED_META_KEY)


def test_listing_marks_search_web_not_configured_without_a_key(monkeypatch):
    from nestfeather_advanced.mcp_server import tool_switches as ts

    monkeypatch.setattr(ts, "_current_switches", lambda: ({}, {}))
    env = {}
    server = ts.SwitchableMCPServer("t")
    ws.register_web_search_tool(server, env=env)

    assert _listed_meta(server) == ws.not_configured_reason({})

    env[ws.KEY_ENV] = KEY  # read on each listing: no re-registration needed
    assert _listed_meta(server) is None


def test_registering_on_a_plain_server_needs_no_configuration_check():
    server = MCPServer("t")
    ws.register_web_search_tool(server, env={})

    (tool,) = anyio.run(server.list_tools)
    assert tool.name == "search_web"


@pytest.mark.parametrize("key", ["", None])
def test_search_without_a_key_raises_value_error(key):
    with pytest.raises(ValueError, match="not configured"):
        ws.search(key, "BP dividend")
