"""Install the NovaFetch native-messaging host manifest for browsers.

Canonical implementation shared by ``scripts/install_native_host.py``
(source installs) and ``novafetch-cli install-browser-host``
(packaged/portable installs, no Python needed). The Inno Setup
installer writes the same manifests + registry keys itself.

Writes ``com.novafetch.host.json`` where each browser looks for it:

- Windows: manifest in %LOCALAPPDATA%\\NovaFetch\\native-host\\, plus
  HKCU registry keys for Chrome/Edge/Firefox pointing at it.
- macOS: ~/Library/Application Support/<Browser>/NativeMessagingHosts/
- Linux: ~/.config/<browser>/NativeMessagingHosts/ (Firefox:
  ~/.mozilla/native-messaging-hosts/)

With a bundled ``novafetch-host`` executable (PyInstaller build)
the manifest points straight at it; otherwise a small launcher
script running ``python -m novafetch native-host`` is written.
A bundled host exe next to the running interpreter / project root
/ cwd is auto-detected.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

HOST_NAME = "com.novafetch.host"
FIREFOX_EXTENSION_ID = "novafetch@novafetch.local"
#: ID derived from the pinned "key" in extension/manifest.json.
DEFAULT_CHROME_EXTENSION_ID = "jbmnjmmjahnfelflafncfecgmiiebpdf"

BROWSERS = ("chrome", "edge", "firefox")


def host_manifest(
    launcher_path: Path, browser: str, extension_id: str
) -> dict:
    manifest: dict = {
        "name": HOST_NAME,
        "description": "NovaFetch download manager native host",
        "path": str(launcher_path),
        "type": "stdio",
    }
    if browser == "firefox":
        manifest["allowed_extensions"] = [FIREFOX_EXTENSION_ID]
    else:
        manifest["allowed_origins"] = [
            f"chrome-extension://{extension_id}/"
        ]
    return manifest


def launcher_content(python: str) -> tuple[str, str]:
    """(filename, content) for the host launcher on this platform."""
    if sys.platform == "win32":
        # Chrome launches the .bat; @echo off keeps stdout clean for
        # the protocol. %* forwards the origin argument Chrome passes.
        return (
            "novafetch-host.bat",
            f'@echo off\r\n"{python}" -m novafetch native-host %*\r\n',
        )
    return (
        "novafetch-host.sh",
        f'#!/bin/sh\nexec "{python}" -m novafetch native-host "$@"\n',
    )


def manifest_dirs(browser: str, home: Path | None = None) -> list[Path]:
    """Directories the browser reads host manifests from (this OS).

    An explicit ``home`` is an override (tests, portable layouts):
    everything stays under it and the registry is left alone.
    """
    if sys.platform == "win32":
        # Windows reads the manifest path from the registry; the file
        # itself can live in our app-data dir. One subdir per browser:
        # Chrome/Edge (allowed_origins) and Firefox
        # (allowed_extensions) manifests differ, so sharing one file
        # would let the last browser installed overwrite the others.
        if home is not None:
            local = home / "AppData" / "Local"
        else:
            local = Path(
                os.environ.get(
                    "LOCALAPPDATA",
                    Path.home() / "AppData" / "Local",
                )
            )
        return [local / "NovaFetch" / "native-host" / browser]
    home = home or Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        return {
            "chrome": [base / "Google/Chrome/NativeMessagingHosts"],
            "edge": [base / "Microsoft Edge/NativeMessagingHosts"],
            "firefox": [base / "Mozilla/NativeMessagingHosts"],
        }[browser]
    # Linux
    return {
        "chrome": [
            home / ".config/google-chrome/NativeMessagingHosts",
            home / ".config/chromium/NativeMessagingHosts",
        ],
        "edge": [home / ".config/microsoft-edge/NativeMessagingHosts"],
        "firefox": [home / ".mozilla/native-messaging-hosts"],
    }[browser]


def registry_key(browser: str) -> str | None:
    """Windows HKCU key whose default value is the manifest path."""
    return {
        "chrome": rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
        "edge": rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}",
        "firefox": rf"Software\Mozilla\NativeMessagingHosts\{HOST_NAME}",
    }.get(browser)


def _write_registry(browser: str, manifest_path: Path) -> None:
    import winreg  # Windows only; guarded by caller

    key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_key(browser))
    try:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(manifest_path))
    finally:
        winreg.CloseKey(key)


def _delete_registry(browser: str) -> None:
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, registry_key(browser))
    except OSError:
        pass


def detect_bundled_host() -> Path | None:
    """The PyInstaller ``novafetch-host`` exe, if this is a bundle.

    Checked next to the running interpreter (frozen layout), the
    project root above this script (portable layout), and the cwd.
    """
    name = (
        "novafetch-host.exe" if sys.platform == "win32"
        else "novafetch-host"
    )
    candidates = [
        Path(sys.executable).resolve().parent / name,
        Path(__file__).resolve().parents[2] / name,
        Path.cwd() / name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def install(
    browsers: list[str],
    *,
    extension_id: str = DEFAULT_CHROME_EXTENSION_ID,
    python: str | None = None,
    host_exe: Path | str | None = None,
    home: Path | None = None,
    dry_run: bool = False,
) -> list[Path]:
    """Write launcher (or point at host exe) + manifests.

    Returns manifest paths written. With ``host_exe`` the manifest
    ``path`` is that executable directly — the packaged layout,
    where no Python launcher exists.
    """
    python = python or sys.executable
    host_exe = Path(host_exe).resolve() if host_exe else None
    written: list[Path] = []
    for browser in browsers:
        for directory in manifest_dirs(browser, home):
            launcher_name, content = launcher_content(python)
            launcher = host_exe or directory / launcher_name
            manifest_path = directory / f"{HOST_NAME}.json"
            print(f"[{browser}] {manifest_path}")
            print(f"[{browser}] host: {launcher}")
            if dry_run:
                continue
            directory.mkdir(parents=True, exist_ok=True)
            if host_exe is None:
                launcher.write_text(content, encoding="utf-8")
                if sys.platform != "win32":
                    launcher.chmod(
                        launcher.stat().st_mode
                        | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                    )
            manifest_path.write_text(
                json.dumps(
                    host_manifest(launcher, browser, extension_id),
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            written.append(manifest_path)
            if sys.platform == "win32" and home is None:
                _write_registry(browser, manifest_path)
                print(f"[{browser}] registry: HKCU\\{registry_key(browser)}")
    return written


def uninstall(
    browsers: list[str], *, home: Path | None = None, dry_run: bool = False
) -> list[Path]:
    removed: list[Path] = []
    for browser in browsers:
        for directory in manifest_dirs(browser, home):
            for name in (
                f"{HOST_NAME}.json",
                "novafetch-host.bat",
                "novafetch-host.sh",
            ):
                path = directory / name
                if path.exists():
                    print(f"[{browser}] remove {path}")
                    if not dry_run:
                        path.unlink()
                    removed.append(path)
        if sys.platform == "win32" and home is None and not dry_run:
            _delete_registry(browser)
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--browser", choices=[*BROWSERS, "all"], default="all"
    )
    parser.add_argument(
        "--extension-id",
        default=DEFAULT_CHROME_EXTENSION_ID,
        help="Chrome/Edge extension ID for allowed_origins "
        f"(default: pinned-key ID {DEFAULT_CHROME_EXTENSION_ID})",
    )
    parser.add_argument(
        "--python",
        help="Python interpreter for the launcher (default: current)",
    )
    parser.add_argument(
        "--host-exe",
        help="Bundled novafetch-host executable; manifest points at "
        "it directly (auto-detected in the packaged/portable layout)",
    )
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    browsers = list(BROWSERS) if args.browser == "all" else [args.browser]
    if args.uninstall:
        uninstall(browsers, dry_run=args.dry_run)
    else:
        host_exe = args.host_exe or detect_bundled_host()
        if host_exe:
            print(f"Using bundled host executable: {host_exe}")
        install(
            browsers,
            extension_id=args.extension_id,
            python=args.python,
            host_exe=host_exe,
            dry_run=args.dry_run,
        )
        if sys.platform != "win32":
            print(
                "\nNote: on Windows this also writes HKCU registry keys; "
                "here the manifest files alone are what the browser reads."
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
