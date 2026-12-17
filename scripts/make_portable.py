#!/usr/bin/env python3
"""Assemble the portable zip from a built bundle.

    python scripts/make_portable.py [dist/NovaFetch]

Produces dist-release/NovaFetch-<version>-portable.zip containing
the one-folder bundle (executables, _internal, extension/) plus
README/START-HERE-AR/LICENSE at the bundle root. Unzip anywhere
and run NovaFetch.exe — no installer, no Python. (Browser capture
still needs the one-time native-host registration; see
START-HERE-AR.md / extension/README.md.)
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from novafetch import __version__  # noqa: E402

EXTRA_FILES = ("README.md", "START-HERE-AR.md", "LICENSE", "CHANGELOG.md")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "bundle", nargs="?", type=Path, default=ROOT / "dist" / "NovaFetch"
    )
    parser.add_argument(
        "--out-dir", type=Path, default=ROOT / "dist-release"
    )
    args = parser.parse_args(argv)

    bundle: Path = args.bundle
    exe = bundle / ("NovaFetch.exe" if sys.platform == "win32"
                    else "NovaFetch")
    if not exe.is_file():
        print(
            f"ERROR: {exe} not found — build first "
            "(build-windows.bat / build-linux.sh).",
            file=sys.stderr,
        )
        return 1
    if not (bundle / "extension").is_dir():
        print(
            "ERROR: extension/ missing next to the executables — "
            "the build scripts copy it; re-run the build.",
            file=sys.stderr,
        )
        return 1

    args.out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = (
        args.out_dir / f"NovaFetch-{__version__}-portable.zip"
    )
    count = 0
    with zipfile.ZipFile(
        zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6
    ) as archive:
        for path in sorted(bundle.rglob("*")):
            if path.is_file():
                archive.write(
                    path, Path("NovaFetch") / path.relative_to(bundle)
                )
                count += 1
        for name in EXTRA_FILES:
            source = ROOT / name
            if source.is_file():
                archive.write(source, Path("NovaFetch") / name)
                count += 1
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"Wrote {zip_path} ({count} files, {size_mb:.1f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
