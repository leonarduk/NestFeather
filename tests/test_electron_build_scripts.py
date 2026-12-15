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


def _load_seed_data():
    spec = importlib.util.spec_from_file_location("seed_data", ELECTRON / "seed_data.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_data(root: Path) -> Path:
    for rel in (
        "accounts/demo/isa.json",
        "accounts/alice/brokerage.json",
        "queries/demo-slug.json",
        "instruments/L/LSE/X.json",
        "reference/cash_rates.json",
        "events.json",
    ):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("{}")
    return root


def test_seed_data_excludes_accounts_by_default(tmp_path):
    seed = _load_seed_data()
    data = _make_data(tmp_path / "data")
    dests = {(Path(s).name, d) for s, d in seed.seed_data_files(data)}
    assert ("X.json", "data/instruments/L/LSE") in dests
    assert ("cash_rates.json", "data/reference") in dests
    assert ("events.json", "data") in dests
    assert not any(d.startswith(("data/accounts", "data/queries")) for _, d in dests)


def test_seed_data_includes_demo_on_opt_in(tmp_path):
    seed = _load_seed_data()
    data = _make_data(tmp_path / "data")
    dests = {d for _, d in seed.seed_data_files(data, include_demo=True)}
    assert "data/accounts/demo" in dests and "data/accounts/alice" in dests


def test_demo_data_requested_reads_env_flag():
    seed = _load_seed_data()
    assert not seed.demo_data_requested({})
    assert not seed.demo_data_requested({seed.DEMO_ENV_VAR: "0"})
    assert seed.demo_data_requested({seed.DEMO_ENV_VAR: "1"})


def test_forbidden_seed_entries_flags_accounts_but_allows_empty_placeholder(tmp_path):
    seed = _load_seed_data()
    bundled = tmp_path / "data"
    (bundled / "accounts").mkdir(parents=True)
    (bundled / "accounts" / ".gitkeep").write_text("")
    assert seed.forbidden_seed_entries(bundled) == []
    (bundled / "accounts" / "demo").mkdir()
    assert seed.forbidden_seed_entries(bundled) == []  # empty owner folder holds nothing
    (bundled / "accounts" / "demo" / "isa.json").write_text("{}")
    (bundled / "queries").mkdir()
    (bundled / "queries" / "demo-slug.json").write_text("{}")
    found = seed.forbidden_seed_entries(bundled)
    assert "accounts/demo/isa.json" in found and "queries/demo-slug.json" in found
    assert seed.forbidden_seed_entries(bundled, include_demo=True) == []


def test_real_repo_seed_has_no_accounts_by_default():
    seed = _load_seed_data()
    data = Path(__file__).resolve().parents[1] / "data"
    files = seed.seed_data_files(data)
    assert files, "expected reference data to be bundled"
    assert not [d for _, d in files if d.startswith(("data/accounts", "data/queries"))]
