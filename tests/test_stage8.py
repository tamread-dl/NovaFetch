"""Stage 8: packaging assets, disk-error regression, startup hygiene.

The heavy proofs (PyInstaller bundle smoke, 1 GiB soak, 50-download
stress) live in scripts/smoke_bundle.py and scripts/soak_test.py;
these tests pin the invariants that must not regress in CI.
"""

from __future__ import annotations

import asyncio
import json
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest

from novafetch import __version__
from novafetch.engine.downloader import Downloader
from novafetch.engine.models import DownloadSpec, DownloadState

ROOT = Path(__file__).resolve().parent.parent


def test_disk_error_is_failed_result_not_exception(
    http_server, store, tmp_path
):
    """ENOSPC-style write failure -> FAILED result, never a raise.

    Regression: the Stage 8 1 GiB soak on a 512 MiB tmpfs leaked a
    raw OSError out of Downloader.run(), breaking its contract
    (results for failures, raises only for validation).
    """
    resource = pytest.importorskip("resource")
    import signal

    data = b"x" * (4 * 1024 * 1024)
    url = http_server.add_file("/diskfull.bin", data)
    dest = tmp_path / "dest"
    dest.mkdir()

    # Cap file size at 1 MiB: writes past it fail with EFBIG,
    # exactly like ENOSPC from the engine's point of view.
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    old_handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(
        resource.RLIMIT_FSIZE, (1024 * 1024, hard)
    )
    try:
        result = asyncio.run(
            Downloader(store=store).run(
                DownloadSpec(
                    url=url, dest_dir=dest,
                    filename="diskfull.bin", connections=2,
                )
            )
        )
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, old_handler)
    assert result.state is DownloadState.FAILED
    assert result.error and "Disk" in result.error


def test_cli_import_does_not_load_qt():
    """CLI/host startup stays Qt-free (lazy gui import)."""
    code = (
        "import sys; import novafetch.cli; "
        "import novafetch.integration.native_host; "
        "print('PySide6' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, cwd=ROOT, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


def test_version_single_source():
    """Extension manifests carry the same version as the app."""
    for name in ("manifest.json", "manifest.firefox.json"):
        manifest = json.loads(
            (ROOT / "extension" / name).read_text(encoding="utf-8")
        )
        assert manifest["version"] == __version__, name
    iss = (ROOT / "packaging" / "installer.iss").read_text(
        encoding="utf-8"
    )
    assert f'#define MyAppVersion "{__version__}"' in iss


def test_packaging_assets_exist_and_spec_compiles(tmp_path):
    for relative in (
        "packaging/novafetch.spec",
        "packaging/installer.iss",
        "packaging/entry_gui.py",
        "packaging/entry_cli.py",
        "packaging/entry_host.py",
        "packaging/icons/novafetch.ico",
        "build-windows.bat",
        "build-linux.sh",
        ".github/workflows/build-windows.yml",
        "scripts/make_icon.py",
        "scripts/make_portable.py",
        "scripts/smoke_bundle.py",
        "scripts/soak_test.py",
    ):
        assert (ROOT / relative).is_file(), relative
    # The spec is Python; at minimum it must parse.
    py_compile.compile(
        str(ROOT / "packaging" / "novafetch.spec"),
        cfile=str(tmp_path / "spec.pyc"),
        doraise=True,
    )
    for entry in ("entry_gui.py", "entry_cli.py", "entry_host.py"):
        py_compile.compile(
            str(ROOT / "packaging" / entry),
            cfile=str(tmp_path / f"{entry}.pyc"),
            doraise=True,
        )


def test_icon_ico_has_all_sizes():
    ico = (ROOT / "packaging" / "icons" / "novafetch.ico").read_bytes()
    assert ico[:4] == b"\x00\x00\x01\x00"  # ICO magic
    count = int.from_bytes(ico[4:6], "little")
    sizes = set()
    for index in range(count):
        entry = ico[6 + index * 16 : 6 + (index + 1) * 16]
        sizes.add(entry[0] or 256)
    assert sizes == {16, 24, 32, 48, 64, 128, 256}
    for size in (16, 32, 48, 64, 128, 256, 512):
        png = ROOT / "packaging" / "icons" / f"novafetch-{size}.png"
        assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_extension_dir_frozen_layout(tmp_path, monkeypatch):
    """Frozen build: extension/ next to the exe wins."""
    pytest.importorskip("PySide6")
    from novafetch.ui.dialogs import extension_dir

    exe_dir = tmp_path / "NovaFetch"
    (exe_dir / "extension").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        sys, "executable", str(exe_dir / "NovaFetch.exe")
    )
    assert extension_dir() == exe_dir / "extension"

    # Fallback: _internal/extension when no sibling folder exists.
    (exe_dir / "extension").rmdir()
    (exe_dir / "_internal" / "extension").mkdir(parents=True)
    assert extension_dir() == exe_dir / "_internal" / "extension"


def test_native_host_installer_points_at_bundled_exe(
    tmp_path, monkeypatch
):
    """--host-exe: manifest path is the exe, no launcher written."""
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import install_native_host as installer
    finally:
        sys.path.pop(0)

    host_exe = tmp_path / "novafetch-host.exe"
    host_exe.write_bytes(b"MZ")
    home = tmp_path / "home"
    written = installer.install(
        ["chrome"], host_exe=host_exe, home=home
    )
    assert written
    for manifest_path in written:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert Path(data["path"]) == host_exe.resolve()
        assert not (manifest_path.parent / "novafetch-host.bat").exists()
        assert not (manifest_path.parent / "novafetch-host.sh").exists()
