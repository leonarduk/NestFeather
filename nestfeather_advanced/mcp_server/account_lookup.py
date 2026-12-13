"""Case-insensitive account-name lookup shared by the account-level MCP tools."""

from __future__ import annotations

from backend.common.data_loader import list_plots


def resolve_account_name(owner: str, account: str) -> str:
    """The stored account name matching ``account`` regardless of case; FileNotFoundError listing the valid ones."""
    names = next((list(p.accounts) for p in list_plots() if p.owner == owner), None)
    if names is None:
        raise FileNotFoundError(f"unknown owner {owner!r}; list_owners gives the valid owners")
    matches = [name for name in names if name.casefold() == str(account).casefold()]
    if len(matches) != 1:
        problem = "is ambiguous" if matches else "does not exist"
        raise FileNotFoundError(
            f"account {account!r} {problem} for {owner}; valid accounts: {', '.join(sorted(names))}"
        )
    return matches[0]
