"""Which files of the repo's ``data/`` folder the desktop backend bundles.

Shared by ``backend.spec`` (what to bundle) and ``electron/check_bundle.py``
(what the built bundle may contain), so the two cannot drift apart.

``electron/main.js`` copies the bundled ``data/`` into a fresh install's user
data folder on first run, so whatever is bundled here is what every new user
sees. A release must start with an EMPTY portfolio: no ``accounts/`` entries
and no demo saved queries. Demo data stays available through an explicit
opt-in: set ``NESTFEATHER_BUNDLE_DEMO_DATA=1`` when running
``pyinstaller backend.spec`` (or ``node electron/build.mjs``).
"""

from __future__ import annotations

import os
from pathlib import Path

DEMO_ENV_VAR = "NESTFEATHER_BUNDLE_DEMO_DATA"

# Top-level entries of data/ that hold demo/user portfolios, not reference data.
DEMO_ONLY_DIRS = ("accounts", "queries")


def demo_data_requested(env=None) -> bool:
    value = (os.environ if env is None else env).get(DEMO_ENV_VAR, "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def seed_data_files(data_dir, include_demo: bool = False) -> list[tuple[str, str]]:
    """PyInstaller ``datas`` tuples ``(source_file, dest_dir)`` for data/.

    Destinations are relative to the bundle root, e.g. ``data/instruments``.
    """

    data_dir = Path(data_dir)
    entries: list[tuple[str, str]] = []
    for path in sorted(data_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(data_dir)
        if not include_demo and rel.parts[0] in DEMO_ONLY_DIRS:
            continue
        dest = Path("data", *rel.parts[:-1])
        entries.append((str(path), dest.as_posix()))
    return entries


def forbidden_seed_entries(seed_dir, include_demo: bool = False) -> list[str]:
    """Paths under a bundled data/ folder that a release must not ship."""

    if include_demo:
        return []
    seed_dir = Path(seed_dir)
    found: list[str] = []
    for name in DEMO_ONLY_DIRS:
        root = seed_dir / name
        if not root.exists():
            continue
        # An empty folder (or only dot-file placeholders) is fine.
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.name.startswith("."):
                continue
            if path.is_dir() and not any(
                p.is_file() and not p.name.startswith(".") for p in path.rglob("*")
            ):
                continue
            found.append(path.relative_to(seed_dir).as_posix())
    return found
