"""Guards the desktop installer's app icon (nestfeather-advanced#75).

electron-builder only warns when ``icon`` points at a missing or bad file, then
falls back to the default Electron icon, so a broken icon never fails a build.
Windows builds are release-only, so this runs in the regular unit tests.
"""

import struct
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
import yaml

ELECTRON_DIR = Path(__file__).resolve().parents[1] / "electron"
CONFIG = ELECTRON_DIR / "electron-builder.yml"
ICON = ELECTRON_DIR / "build" / "icon.ico"
STANDARD_SIZES = {16, 32, 48, 256}


def _ico_sizes(data: bytes) -> set[int]:
    """Widths of the images in an ICO, checking each entry's payload lies inside the file."""
    assert len(data) >= 6, "too short to be an ICO"
    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    assert (reserved, kind) == (0, 1), "not an ICO file"
    assert count > 0, "ICO has no images"
    assert len(data) >= 6 + 16 * count, "ICO directory is truncated"
    sizes = set()
    for i in range(count):
        entry = 6 + 16 * i
        width = data[entry] or 256  # 0 means 256 in the ICO directory
        bytes_in_res, offset = struct.unpack_from("<II", data, entry + 8)
        assert bytes_in_res > 0 and offset + bytes_in_res <= len(data), f"{width}px image data is truncated"
        sizes.add(width)
    return sizes


def _assert_standard_sizes(sizes: set[int]) -> None:
    assert STANDARD_SIZES <= sizes, f"icon.ico lacks standard sizes: {sorted(STANDARD_SIZES - sizes)}"


def _build_ico(widths: list[int], payload: bytes = b"\x00" * 16) -> bytes:
    """A well-formed ICO with one image per width, laid out as header, directory, payloads."""
    payload_start = 6 + 16 * len(widths)
    header = struct.pack("<HHH", 0, 1, len(widths))
    directory = b""
    payloads = b""
    for width in widths:
        assert 0 < width <= 256, f"ICO widths are 1..256, got {width}"
        offset = payload_start + len(payloads)
        # `width % 256`: the ICO directory stores 256 as 0 (see _ico_sizes), so this is not a typo.
        # width byte, height byte, colour count, reserved, planes, bit count, bytes in res, image offset
        directory += struct.pack("<BBBBHHII", width % 256, width % 256, 0, 0, 1, 32, len(payload), offset)
        payloads += payload
    return header + directory + payloads


def test_icon_exists_and_is_a_valid_multi_size_ico():
    assert ICON.is_file(), f"{ICON} is missing (is it gitignored?)"
    data = ICON.read_bytes()
    assert len(data) > 0, "icon.ico is empty"
    sizes = _ico_sizes(data)
    _assert_standard_sizes(sizes)


def test_builder_config_references_existing_icons():
    config = yaml.safe_load(CONFIG.read_text())
    referenced = {
        "win.icon": config["win"]["icon"],
        "nsis.installerIcon": config["nsis"]["installerIcon"],
        "nsis.uninstallerIcon": config["nsis"]["uninstallerIcon"],
    }
    for key, rel in referenced.items():
        # Path.__truediv__ discards ELECTRON_DIR for an absolute rel, so check the raw value.
        # Check Windows syntax too: electron-builder runs on Windows, where "C:\\x" is absolute.
        assert not (
            PurePosixPath(rel).is_absolute() or PureWindowsPath(rel).is_absolute()
        ), f"{key} = {rel!r} in {CONFIG.name} must be a path relative to the config file"
        # electron-builder resolves these relative to the config file.
        assert (ELECTRON_DIR / rel).is_file(), f"{key} = {rel!r} in {CONFIG.name} does not exist"


def test_ico_check_rejects_a_truncated_icon():
    data = _build_ico([16, 32])
    # Header claims 2 entries (38 bytes of header+directory); cut one byte short of that.
    with pytest.raises(AssertionError, match="ICO directory is truncated"):
        _ico_sizes(data[:37])
    # Directory is intact but the last payload is one byte short.
    with pytest.raises(AssertionError, match="32px image data is truncated"):
        _ico_sizes(data[:-1])
    with pytest.raises(AssertionError, match="not an ICO"):
        _ico_sizes(b"\x89PNG\r\n\x1a\n" + bytes(20))


def test_ico_check_rejects_input_shorter_than_the_header():
    with pytest.raises(AssertionError, match="too short to be an ICO"):
        _ico_sizes(b"\x00\x00\x01\x00")


def test_ico_check_rejects_an_ico_with_no_images():
    with pytest.raises(AssertionError, match="ICO has no images"):
        _ico_sizes(struct.pack("<HHH", 0, 1, 0))


def test_ico_missing_a_standard_size_fails_the_standard_sizes_check():
    sizes = _ico_sizes(_build_ico([16, 32, 48]))
    with pytest.raises(AssertionError, match=r"lacks standard sizes: \[256\]"):
        _assert_standard_sizes(sizes)
