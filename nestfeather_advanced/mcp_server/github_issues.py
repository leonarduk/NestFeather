"""MCP tool that files a GitHub issue (``create_github_issue``).

An outward-facing write to a third party, so it refuses to act unless
``confirm=True`` and can only target the repository set in the admin config
(``mcp_github_repo``); the repository is deliberately not a tool argument, so a
model cannot redirect issues elsewhere. Like every tool it is on by default and can
be switched off in the admin config (see ``tool_switches``). The token
(``NESTFEATHER_MCP_GITHUB_TOKEN``) is a credential, so it stays a secret rather than a
config value; it is only ever placed in the request's ``Authorization`` header and
is never logged or put in an error.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional

import requests
from mcp.server.mcpserver.exceptions import ToolError

REPO_CONFIG_KEY = "mcp_github_repo"
TOKEN_ENV = "NESTFEATHER_MCP_GITHUB_TOKEN"

API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
TIMEOUT = (5, 15)  # connect, read (seconds)

MAX_TITLE_CHARS = 256
MAX_BODY_CHARS = 20_000
MAX_LABELS = 5
MAX_LABEL_CHARS = 50
MAX_ERROR_BODY_CHARS = 500
FOOTER = "\n\n---\n_Filed via nestfeather-advanced_"

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

CATEGORIES = ("bug", "feature_request", "data_quality", "question")
PRIORITIES = ("low", "medium", "high")
MAX_PAGE_CHARS = 500
MAX_REFERENCES = 20
MAX_REFERENCE_CHARS = 100
DUPLICATE_WINDOW_SECONDS = 600

logger = logging.getLogger(__name__)

Post = Callable[..., Any]
# fingerprint -> (monotonic created_at, result); one per registered tool, so servers and tests don't share state.
RecentIssues = Dict[str, Any]

# Held across the duplicate check, the POST and the store write, so two concurrent
# identical calls cannot both miss the store and both file (tool calls may run on
# worker threads). It only serialises issue creation, which is rare and user-confirmed.
_RECENT_LOCK = threading.Lock()


class IssueConfig(NamedTuple):
    repo: str
    token: str


def valid_repo(repo: str) -> bool:
    """True for ``owner/repo`` made of GitHub-legal characters.

    Segments made only of dots (``.``, ``..``) are rejected: they would be resolved
    as path traversal in the request URL rather than as names.
    """
    if not _REPO_RE.fullmatch(repo):
        return False
    return not any(set(segment) == {"."} for segment in repo.split("/", 1))


def load_config(repo: Optional[str], env: Mapping[str, str]) -> IssueConfig:
    """Validate the configured repo and read the token. Raises ValueError for a missing/bad repo.

    Called per request, so a repo set in the admin config takes effect without a restart.
    """
    repo = (repo or "").strip()
    if not valid_repo(repo):
        raise ValueError(
            f"GitHub issue creation is not configured: set {REPO_CONFIG_KEY} to owner/repo in the admin config."
        )
    return IssueConfig(repo=repo, token=env.get(TOKEN_ENV, "").strip())


def _configured_repo() -> Optional[str]:
    from nestfeather_advanced.mcp_server.tool_switches import tool_switches

    tool_switches()  # picks up an admin config change before reading the repo
    from backend import config_module

    return getattr(config_module.config, REPO_CONFIG_KEY, None)


def _clean_labels(labels: Optional[List[str]]) -> List[str]:
    if labels is None:
        return []
    if not isinstance(labels, list):
        raise ValueError("labels must be an array of strings")
    if len(labels) > MAX_LABELS:
        raise ValueError(f"labels must contain at most {MAX_LABELS} entries")
    cleaned: List[str] = []
    for item in labels:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("labels must be an array of non-blank strings")
        label = item.strip()
        if len(label) > MAX_LABEL_CHARS:
            raise ValueError(f"each label must be at most {MAX_LABEL_CHARS} characters")
        cleaned.append(label)
    return cleaned


def _clean_choice(value: Optional[str], allowed: tuple[str, ...], name: str) -> Optional[str]:
    if value is None or value == "":
        return None
    if value not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
    return value


def _clean_references(references: Optional[List[str]]) -> List[str]:
    if references is None:
        return []
    if not isinstance(references, list) or len(references) > MAX_REFERENCES:
        raise ValueError(f"references must be an array of at most {MAX_REFERENCES} strings")
    cleaned: List[str] = []
    for item in references:
        if (
            not isinstance(item, str)
            or not item.strip()
            or len(item.strip()) > MAX_REFERENCE_CHARS
            or len(item.splitlines()) > 1
        ):
            raise ValueError(
                f"each reference must be a single-line, non-blank string of at most {MAX_REFERENCE_CHARS} characters"
            )
        cleaned.append(item.strip())
    return cleaned


def _context_block(category: Optional[str], priority: Optional[str], page: str, references: List[str]) -> str:
    lines = []
    if category:
        lines.append(f"- **Category:** {category}")
    if priority:
        lines.append(f"- **Priority:** {priority}")
    if page:
        lines.append(f"- **Page:** {page}")
    if references:
        lines.append("- **References:** " + ", ".join(references))
    return "\n".join(lines)


def _error_for_status(status: int, repo: str, detail: str) -> str:
    detail = detail if len(detail) <= MAX_ERROR_BODY_CHARS else detail[:MAX_ERROR_BODY_CHARS] + "..."
    if status == 401:
        return f"GitHub rejected the token (401). Check {TOKEN_ENV}."
    if status == 403:
        return (
            f"GitHub refused the request (403): the token lacks Issues write access to {repo} "
            f"or a rate limit was hit. {detail}"
        )
    if status == 404:
        return f"GitHub returned 404: repository {repo} was not found or the token has no access to it."
    return f"GitHub returned {status}: {detail}"


def create_issue(
    config: IssueConfig,
    title: Optional[str],
    body: Optional[str] = None,
    labels: Optional[List[str]] = None,
    confirm: bool = False,
    category: Optional[str] = None,
    priority: Optional[str] = None,
    page: Optional[str] = None,
    references: Optional[List[str]] = None,
    *,
    post: Optional[Post] = None,
    recent: Optional[RecentIssues] = None,
) -> Dict[str, Any]:
    """Validate, then file the issue. Raises ValueError with a message safe to show."""
    if confirm is not True:
        raise ValueError("create_github_issue requires confirm=true; never silently publish.")
    if not config.token:
        raise ValueError(
            f"GitHub issue creation is not configured: set {TOKEN_ENV} to a fine-grained token "
            f"with Issues write access to {config.repo}."
        )

    title = (title or "").strip()
    if not title:
        raise ValueError("title is required")
    if len(title) > MAX_TITLE_CHARS:
        raise ValueError(f"title must be at most {MAX_TITLE_CHARS} characters")
    body = (body or "").strip() or None
    if body is not None and len(body) > MAX_BODY_CHARS:
        raise ValueError(f"body must be at most {MAX_BODY_CHARS} characters")
    label_list = _clean_labels(labels)
    category = _clean_choice(category, CATEGORIES, "category")
    priority = _clean_choice(priority, PRIORITIES, "priority")
    page = (page or "").strip()
    if len(page.splitlines()) > 1:
        raise ValueError("page must be a single line")
    if len(page) > MAX_PAGE_CHARS:
        raise ValueError(f"page must be at most {MAX_PAGE_CHARS} characters")
    reference_list = _clean_references(references)

    # Duplicate guard: an identical request inside the window returns the issue
    # already created instead of filing a second one. Label and reference order
    # carries no meaning, so it does not change the fingerprint.
    fingerprint = hashlib.sha256(
        repr(
            (config.repo, title, body, sorted(set(label_list)), category, priority, page, sorted(set(reference_list)))
        ).encode()
    ).hexdigest()
    if recent is None:
        return _file_issue(config, title, body, label_list, category, priority, page, reference_list, post)
    with _RECENT_LOCK:
        now = time.monotonic()
        for key in [k for k, (at, _) in recent.items() if now - at > DUPLICATE_WINDOW_SECONDS]:
            del recent[key]
        if fingerprint in recent:
            return {**recent[fingerprint][1], "duplicate": True}
        result = _file_issue(config, title, body, label_list, category, priority, page, reference_list, post)
        recent[fingerprint] = (now, result)
        return result


def _file_issue(
    config: IssueConfig,
    title: str,
    body: Optional[str],
    label_list: List[str],
    category: Optional[str],
    priority: Optional[str],
    page: str,
    reference_list: List[str],
    post: Optional[Post],
) -> Dict[str, Any]:
    """POST the validated issue and return ``{repo, number, url, duplicate: False}``."""
    context = _context_block(category, priority, page, reference_list)
    parts = [part for part in (body, context) if part]
    payload: Dict[str, Any] = {"title": title, "body": ("\n\n".join(parts) + FOOTER) if parts else FOOTER.lstrip()}
    if label_list:
        payload["labels"] = label_list

    try:
        response = (post or requests.post)(
            f"{API_URL}/repos/{config.repo}/issues",
            json=payload,
            headers={
                "Authorization": f"Bearer {config.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "nestfeather-advanced",
            },
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        # requests' messages name the URL, never the Authorization header.
        raise ValueError(f"Unable to reach GitHub: {exc}") from exc

    if response.status_code >= 400:
        raise ValueError(_error_for_status(response.status_code, config.repo, response.text or ""))

    try:
        created = response.json()
    except ValueError:
        created = None
    number = created.get("number") if isinstance(created, dict) else None
    url = created.get("html_url") if isinstance(created, dict) else None
    if number is None or not isinstance(url, str):
        raise ValueError(
            "GitHub returned an unexpected response, so it is unclear whether the issue was "
            f"created. Check {config.repo} before retrying, to avoid a duplicate."
        )
    result = {"repo": config.repo, "number": number, "url": url, "duplicate": False}
    # Audit trail: what was created and when (log timestamp). The caller is not known here;
    # the issue is authored by the token's GitHub account.
    logger.info(
        "issue created repo=%s number=%s category=%s priority=%s",
        config.repo,
        number,
        category,
        priority,
    )
    return result


def register_issue_tool(
    server: Any,
    env: Mapping[str, str] = os.environ,
    repo_source: Callable[[], Optional[str]] = _configured_repo,
) -> None:
    """Register ``create_github_issue`` on ``server``.

    Always registered; it is switched off like any tool, in the admin config. The
    repository and token are read on each call, so a missing one is reported then.
    """
    recent: RecentIssues = {}

    @server.tool(
        name="create_github_issue",
        description=(
            "Files a new GitHub issue (bug, feature request, data problem) in the repository set in "
            "the admin config; use it only when the user wants something reported. "
            "Requires confirm=true, otherwise nothing is filed. It publishes text to GitHub, so "
            "check the title and body with the user first, and never include secrets or private "
            "portfolio data. An identical request repeated within ten minutes returns the existing "
            "issue with duplicate=true instead of filing another. Optional category (bug, "
            "feature_request, data_quality, question), priority (low, medium, high), page (the app "
            "page concerned) and references (tickers, series) are added to the body; labels are "
            "applied as GitHub labels. Returns {repo, number, url, duplicate}."
        ),
    )
    def create_github_issue(
        title: str,
        body: Optional[str] = None,
        labels: Optional[List[str]] = None,
        confirm: bool = False,
        category: Optional[str] = None,
        priority: Optional[str] = None,
        page: Optional[str] = None,
        references: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        # Only a ToolError's message reaches the client under mcp 2.x (any other
        # exception is reduced to a generic "Error executing tool"), and the
        # messages here are written to be shown.
        try:
            config = load_config(repo_source(), env)
            return create_issue(
                config, title, body, labels, confirm, category, priority, page, references, recent=recent
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
