"""Tests for the desktop build helpers that need neither Electron nor PyInstaller."""

import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest

ELECTRON = Path(__file__).resolve().parents[1] / "electron"


def _load_check_bundle():
    spec = importlib.util.spec_from_file_location("check_bundle", ELECTRON / "check_bundle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_check_bundle_imports_without_pyinstaller_and_names_the_private_api(monkeypatch):
    # None in sys.modules makes `from PyInstaller... import` raise ImportError.
    monkeypatch.setitem(sys.modules, "PyInstaller", None)
    monkeypatch.setitem(sys.modules, "PyInstaller.archive", None)
    monkeypatch.setitem(sys.modules, "PyInstaller.archive.readers", None)
    check_bundle = _load_check_bundle()

    with pytest.raises(SystemExit) as exc:
        check_bundle.bundled_modules(Path("nestfeather-backend"))

    message = str(exc.value)
    assert "PyInstaller.archive.readers.CArchiveReader" in message
    assert "Pin PyInstaller" in message


def test_check_bundle_reports_a_reader_class_that_was_removed(monkeypatch):
    readers = types.ModuleType("PyInstaller.archive.readers")  # no CArchiveReader
    monkeypatch.setitem(sys.modules, "PyInstaller", types.ModuleType("PyInstaller"))
    monkeypatch.setitem(sys.modules, "PyInstaller.archive", types.ModuleType("PyInstaller.archive"))
    monkeypatch.setitem(sys.modules, "PyInstaller.archive.readers", readers)
    check_bundle = _load_check_bundle()

    with pytest.raises(SystemExit, match="private"):
        check_bundle.bundled_modules(Path("nestfeather-backend"))


def _run_probe(tmp_path: Path, price_refresh_source: str) -> subprocess.CompletedProcess:
    """Run run_backend.py --check-imports against a stub `backend` package."""

    pkg = tmp_path / "stub" / "backend" / "bots" / "jobs"
    pkg.mkdir(parents=True)
    (tmp_path / "stub" / "backend" / "__init__.py").write_text("")
    (tmp_path / "stub" / "backend" / "bots" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "price_refresh.py").write_text(price_refresh_source)
    return subprocess.run(
        [sys.executable, str(ELECTRON / "run_backend.py"), "--check-imports"],
        cwd=tmp_path,
        env={"PYTHONPATH": str(tmp_path / "stub")},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_import_probe_passes_and_leaves_no_files(tmp_path):
    result = _run_probe(tmp_path, "VALUE = 1\n")
    assert result.returncode == 0, result.stderr
    assert "backend.bots.jobs.price_refresh" in result.stdout
    # The probe must exit before run_backend.py's makedirs("logs").
    assert not (tmp_path / "logs").exists()


def test_import_probe_fails_with_the_traceback(tmp_path):
    result = _run_probe(tmp_path, "import not_a_real_dependency_xyz\n")
    assert result.returncode != 0
    assert "not_a_real_dependency_xyz" in result.stderr
