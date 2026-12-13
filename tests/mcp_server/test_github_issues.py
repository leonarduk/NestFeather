import threading

import anyio
import pytest
import requests
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import github_issues as gi

REPO = "octo/tracker"
TOKEN = "ghp_super_secret_token"
CONFIG = gi.IssueConfig(repo=REPO, token=TOKEN)
ENV = {gi.TOKEN_ENV: TOKEN}


def _register(server, env=ENV, repo=REPO):
    gi.register_issue_tool(server, env, lambda: repo)


class FakeResponse:
    def __init__(self, status=201, payload=None, text="", raises_on_json=False):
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
        self.response = response or FakeResponse(payload={"number": 42, "html_url": "https://github.com/x/y/issues/42"})
        self.exc = exc
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc:
            raise self.exc
        return self.response


def _create(post, **kwargs):
    kwargs.setdefault("title", "A title")
    kwargs.setdefault("confirm", True)
    return gi.create_issue(CONFIG, post=post, **kwargs)


def test_posts_the_issue_to_the_configured_repo_and_returns_number_and_url():
    post = Recorder()

    result = _create(post, title=" Add X ", body="Because Y", labels=[" enhancement "])

    assert result == {"repo": REPO, "number": 42, "url": "https://github.com/x/y/issues/42", "duplicate": False}
    ((url, kwargs),) = post.calls
    assert url == "https://api.github.com/repos/octo/tracker/issues"
    assert kwargs["json"] == {"title": "Add X", "body": "Because Y" + gi.FOOTER, "labels": ["enhancement"]}
    assert kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert kwargs["headers"]["X-GitHub-Api-Version"] == gi.API_VERSION
    assert kwargs["timeout"] == gi.TIMEOUT


def test_title_only_issue_still_carries_the_provenance_footer_and_omits_labels():
    post = Recorder()

    _create(post, title="Just a title")

    assert post.calls[0][1]["json"] == {"title": "Just a title", "body": gi.FOOTER.lstrip()}


@pytest.mark.parametrize("confirm", [False, None, "true", 1, "yes"])
def test_refuses_without_real_confirmation_and_never_calls_github(confirm):
    post = Recorder()

    with pytest.raises(ValueError, match="requires confirm=true"):
        gi.create_issue(CONFIG, "t", confirm=confirm, post=post)
    assert post.calls == []


def test_missing_token_is_reported_without_calling_github():
    post = Recorder()

    with pytest.raises(ValueError, match=gi.TOKEN_ENV) as exc:
        gi.create_issue(gi.IssueConfig(REPO, ""), "t", confirm=True, post=post)
    assert REPO in str(exc.value)
    assert post.calls == []


@pytest.mark.parametrize("title", [None, "", "   "])
def test_rejects_missing_or_blank_titles(title):
    post = Recorder()

    with pytest.raises(ValueError, match="title is required"):
        _create(post, title=title)
    assert post.calls == []


def test_rejects_oversized_title_and_body():
    post = Recorder()

    with pytest.raises(ValueError, match="title must be at most 256"):
        _create(post, title="x" * (gi.MAX_TITLE_CHARS + 1))
    with pytest.raises(ValueError, match="body must be at most 20000"):
        _create(post, body="x" * (gi.MAX_BODY_CHARS + 1))
    assert post.calls == []


@pytest.mark.parametrize(
    "labels",
    ["enhancement", ["a", "b", "c", "d", "e", "f"], [""], [7], ["x" * 51]],
)
def test_rejects_invalid_labels(labels):
    post = Recorder()

    with pytest.raises(ValueError, match="label"):
        _create(post, labels=labels)
    assert post.calls == []


def test_401_is_actionable_and_does_not_echo_the_response_body():
    post = Recorder(FakeResponse(401, text="secret-ish body"))

    with pytest.raises(ValueError) as exc:
        _create(post)
    assert "rejected the token" in str(exc.value)
    assert gi.TOKEN_ENV in str(exc.value)
    assert "secret-ish" not in str(exc.value)


def test_403_and_404_mention_the_repo_and_403_includes_detail():
    with pytest.raises(ValueError, match=r"403.*octo/tracker.*nope"):
        _create(Recorder(FakeResponse(403, text="nope")))
    with pytest.raises(ValueError, match=r"404.*octo/tracker"):
        _create(Recorder(FakeResponse(404)))


def test_other_errors_include_truncated_detail():
    with pytest.raises(ValueError) as exc:
        _create(Recorder(FakeResponse(422, text="x" * 2000)))

    assert str(exc.value).startswith("GitHub returned 422: xxx")
    assert len(str(exc.value)) < 600


def test_network_failure_is_a_clean_error_that_never_contains_the_token():
    with pytest.raises(ValueError, match="Unable to reach GitHub") as exc:
        _create(Recorder(exc=requests.ConnectTimeout("timed out")))
    assert TOKEN not in str(exc.value)


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(201, payload={}),
        FakeResponse(201, payload={"number": 1}),
        FakeResponse(201, payload={"html_url": "https://github.com/x/y/issues/1"}),
        FakeResponse(201, payload=["not", "a", "dict"]),
        FakeResponse(201, raises_on_json=True),
    ],
)
def test_an_unexpected_2xx_is_not_reported_as_success(response):
    with pytest.raises(ValueError, match="unexpected response") as exc:
        _create(Recorder(response))
    assert REPO in str(exc.value)


@pytest.mark.parametrize("repo", ["octo/tracker", " octo/my.repo_1-x ", "a/b"])
def test_load_config_accepts_owner_slash_repo(repo):
    assert gi.load_config(repo, {gi.TOKEN_ENV: " tok "}) == gi.IssueConfig(repo.strip(), "tok")


@pytest.mark.parametrize(
    "repo", [None, "", "octo", "octo/", "/tracker", "a/b/c", "octo/a b", "../x", "octo/..", "./x", "octo/.", "..."]
)
def test_load_config_rejects_missing_or_malformed_repo(repo):
    with pytest.raises(ValueError, match=gi.REPO_CONFIG_KEY):
        gi.load_config(repo, {})


def test_load_config_allows_a_missing_token():
    assert gi.load_config(REPO, {}).token == ""


def test_register_adds_the_tool_with_its_schema():
    server = MCPServer("t")
    _register(server)

    async def scenario():
        tools = {t.name: t for t in await server.list_tools()}
        return tools["create_github_issue"]

    tool = anyio.run(scenario)
    assert "admin config" in tool.description
    assert "confirm=true" in tool.description
    assert set(tool.input_schema["properties"]) == {
        "title",
        "body",
        "labels",
        "confirm",
        "category",
        "priority",
        "page",
        "references",
    }
    assert tool.input_schema["required"] == ["title"]


@pytest.mark.parametrize("repo", [None, "not-a-repo"])
def test_call_without_a_configured_repo_is_reported_and_never_calls_github(monkeypatch, repo):
    server = MCPServer("t")
    _register(server, repo=repo)
    post = Recorder()
    monkeypatch.setattr(gi.requests, "post", post)

    async def scenario():
        return await server.call_tool("create_github_issue", {"title": "t", "confirm": True})

    with pytest.raises(ToolError, match="set mcp_github_repo to owner/repo in the admin config"):
        anyio.run(scenario)
    assert post.calls == []


def test_repo_is_read_on_each_call(monkeypatch):
    server = MCPServer("t")
    repos = iter(["octo/first", "octo/second"])
    gi.register_issue_tool(server, ENV, lambda: next(repos))
    post = Recorder()
    monkeypatch.setattr(gi.requests, "post", post)

    async def scenario(title):
        return await server.call_tool("create_github_issue", {"title": title, "confirm": True})

    anyio.run(scenario, "one")
    anyio.run(scenario, "two")

    assert [url for url, _ in post.calls] == [
        "https://api.github.com/repos/octo/first/issues",
        "https://api.github.com/repos/octo/second/issues",
    ]


def test_registered_tool_refuses_unconfirmed_calls_end_to_end(monkeypatch):
    server = MCPServer("t")
    _register(server)
    post = Recorder()
    monkeypatch.setattr(gi.requests, "post", post)

    async def scenario():
        return await server.call_tool("create_github_issue", {"title": "t"})

    with pytest.raises(ToolError, match="requires confirm=true"):
        anyio.run(scenario)
    assert post.calls == []


def test_registered_tool_creates_the_issue_end_to_end(monkeypatch):
    server = MCPServer("t")
    _register(server)
    post = Recorder()
    monkeypatch.setattr(gi.requests, "post", post)

    async def scenario():
        return await server.call_tool("create_github_issue", {"title": "t", "confirm": True})

    result = anyio.run(scenario)

    assert post.calls[0][0] == "https://api.github.com/repos/octo/tracker/issues"
    assert "https://github.com/x/y/issues/42" in str(result)


def test_registered_tool_surfaces_its_message_to_a_real_client():
    """Over the real transport only a ToolError's message reaches the client."""
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    server = MCPServer("t")
    _register(server, env={})
    app = server.streamable_http_app(stateless_http=True)

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as http:
                async with streamable_http_client("http://127.0.0.1:8001/mcp", http_client=http) as (r, w):
                    async with ClientSession(r, w) as session:
                        await session.initialize()
                        return await session.call_tool("create_github_issue", {"title": "t", "confirm": True})

    result = anyio.run(scenario)

    assert result.is_error
    assert gi.TOKEN_ENV in result.content[0].text


def test_context_fields_are_written_into_the_body():
    post = Recorder()

    _create(post, body="Text", category="bug", priority="high", page="/holdings", references=["VOD.L", " AAPL "])

    ((_, kwargs),) = post.calls
    assert kwargs["json"]["body"] == (
        "Text\n\n- **Category:** bug\n- **Priority:** high\n- **Page:** /holdings\n"
        "- **References:** VOD.L, AAPL" + gi.FOOTER
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"category": "nope"},
        {"priority": "urgent"},
        {"page": "x" * 501},
        {"references": ["a"] * 21},
        {"references": [" "]},
        {"page": "x\n- **Priority:** high"},
        {"references": ["a\nb"]},
    ],
)
def test_rejects_invalid_context_fields(kwargs):
    post = Recorder()
    with pytest.raises(ValueError):
        _create(post, **kwargs)
    assert post.calls == []


def test_identical_request_is_deduplicated_when_a_recent_store_is_given():
    post = Recorder()
    recent = {}

    first = _create(post, recent=recent)
    second = _create(post, recent=recent)

    assert len(post.calls) == 1
    assert first["duplicate"] is False
    assert second == {**first, "duplicate": True}
    _create(post, title="Different", recent=recent)
    assert len(post.calls) == 2


def test_failed_creation_is_not_remembered_as_a_duplicate():
    recent = {}
    with pytest.raises(ValueError):
        _create(Recorder(FakeResponse(status=500, text="boom")), recent=recent)
    assert recent == {}
    assert _create(Recorder(), recent=recent)["number"] == 42


def test_creation_is_logged_for_audit(caplog):
    with caplog.at_level("INFO", logger=gi.logger.name):
        _create(Recorder(), category="feature_request")
    assert "number=42" in caplog.text and "category=feature_request" in caplog.text
    assert TOKEN not in caplog.text


def test_duplicate_window_expires(monkeypatch):
    post = Recorder()
    recent = {}
    clock = iter([0.0, gi.DUPLICATE_WINDOW_SECONDS + 1])
    monkeypatch.setattr(gi.time, "monotonic", lambda: next(clock))

    _create(post, recent=recent)
    second = _create(post, recent=recent)

    assert len(post.calls) == 2
    assert second["duplicate"] is False


def test_reordered_references_and_labels_are_still_a_duplicate():
    post = Recorder()
    recent = {}

    _create(post, references=["AAPL", "VOD.L"], labels=["bug", "data"], recent=recent)
    second = _create(post, references=["VOD.L", "AAPL"], labels=["data", "bug"], recent=recent)

    assert len(post.calls) == 1
    assert second["duplicate"] is True


def test_repeated_references_fingerprint_like_a_single_one():
    post = Recorder()
    recent = {}

    _create(post, references=["AAPL", "AAPL"], recent=recent)
    second = _create(post, references=["AAPL"], recent=recent)

    assert len(post.calls) == 1
    assert second["duplicate"] is True


def test_a_different_reference_set_files_separately():
    post = Recorder()
    recent = {}

    _create(post, references=["AAPL"], recent=recent)
    second = _create(post, references=["AAPL", "VOD.L"], recent=recent)

    assert len(post.calls) == 2
    assert second["duplicate"] is False


def test_concurrent_identical_requests_file_once():
    started = threading.Event()
    release = threading.Event()

    class SlowRecorder(Recorder):
        def __call__(self, url, **kwargs):
            started.set()
            release.wait(5)
            return super().__call__(url, **kwargs)

    post = SlowRecorder()
    recent = {}
    results = []
    threads = [threading.Thread(target=lambda: results.append(_create(post, recent=recent))) for _ in range(2)]
    threads[0].start()
    assert started.wait(5)
    threads[1].start()
    release.set()
    for thread in threads:
        thread.join(5)

    assert len(post.calls) == 1
    assert sorted(r["duplicate"] for r in results) == [False, True]
