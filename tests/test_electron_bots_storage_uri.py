"""Guards the BOTS_STORAGE_URI form electron/backend_paths.js passes the backend.

The desktop app points bot storage at <userData>/bots as ``file://`` followed by
the native path, the same form backend/bots/store.py builds for its own
default. These run that URI through the backend's real parser
(backend.common.storage.get_storage), with Windows path handling swapped in,
so a change on either side that breaks it on Windows fails here. Windows
builds are release-only.
"""

import ntpath
import os
from types import SimpleNamespace

import pytest

from backend.common import storage

WIN_BOTS_DIR = r"C:\Users\Jo Bloggs\AppData\Roaming\nestfeather-desktop\bots"


@pytest.fixture
def windows_paths(monkeypatch):
    """Make get_storage resolve paths as it does on Windows."""

    monkeypatch.setattr(storage, "os", SimpleNamespace(path=ntpath, getcwd=lambda: r"C:\cwd"))


def _resolved(uri: str) -> str:
    return str(storage.get_storage(f"{uri}/runs/price-refresh.json").path)


def test_native_windows_path_resolves_under_the_bots_folder(windows_paths):
    resolved = _resolved(f"file://{WIN_BOTS_DIR}")
    assert ntpath.normpath(resolved) == ntpath.join(WIN_BOTS_DIR, "runs", "price-refresh.json")


def test_rfc_file_url_does_not_resolve_on_windows(windows_paths):
    # Node's pathToFileURL() form. The parser neither drops the slash before
    # the drive nor decodes %20, so backend_paths.js must not switch to it.
    resolved = _resolved("file:///C:/Users/Jo%20Bloggs/AppData/Roaming/nestfeather-desktop/bots")
    assert ntpath.normpath(resolved) != ntpath.join(WIN_BOTS_DIR, "runs", "price-refresh.json")


def test_native_path_resolves_under_the_bots_folder(tmp_path):
    bots_dir = tmp_path / "Application Support" / "bots"
    resolved = _resolved(f"file://{bots_dir}")
    assert os.path.normpath(resolved) == str(bots_dir / "runs" / "price-refresh.json")
