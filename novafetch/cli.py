"""Headless CLI over the download engine (testing / scripting / power users).

    python -m novafetch download <url> [-o DIR] [-c CONNECTIONS]
                                       [--rate-limit KBPS] [--db PATH]
    python -m novafetch resume <id> [--rate-limit KBPS] [--db PATH]
    python -m novafetch pause <id> [--db PATH]
    python -m novafetch cancel <id> [--db PATH]
    python -m novafetch list [--db PATH]
    python -m novafetch scheduler [--db PATH]  # headless queue+scheduler
    python -m novafetch gui [--db PATH]     # PySide6 dashboard

Ctrl+C pauses cleanly: segment state is persisted and re-running the same
command (or ``resume <id>``) continues where it left off. Downloads left
``downloading`` by a dead process are recovered as ``interrupted`` by
``list``/``resume``/``pause``/``cancel``. ``pause``/``cancel`` only update
stored state — they cannot stop a download running in another process.
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from pathlib import Path

from .engine.downloader import Downloader
from .engine.models import (
    DownloadSpec,
    DownloadState,
    Priority,
    ProgressSnapshot,
)
from .storage.db import DownloadStore


def _human_bytes(count: float | None) -> str:
    if count is None:
        return "?"
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TiB"  # pragma: no cover


def _human_eta(seconds: float | None) -> str:
    if seconds is None:
        return "--:--"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class _ProgressPrinter:
    """Single-line, in-place progress display."""

    def __init__(self) -> None:
        self._last_length = 0

    def __call__(self, snapshot: ProgressSnapshot) -> None:
        percent = (
            f"{snapshot.percent:5.1f}%"
            if snapshot.percent is not None
            else "  ?.?%"
        )
        line = (
            f"\r{percent}  "
            f"{_human_bytes(snapshot.downloaded_bytes)} / "
            f"{_human_bytes(snapshot.total_bytes)}  "
            f"{_human_bytes(snapshot.speed_bps)}/s  "
            f"ETA {_human_eta(snapshot.eta_seconds)}  "
            f"[{snapshot.active_connections} conn]"
        )
        padding = " " * max(0, self._last_length - len(line))
        sys.stdout.write(line + padding)
        sys.stdout.flush()
        self._last_length = len(line)

    def finish(self) -> None:
        sys.stdout.write("\n")
        sys.stdout.flush()


async def _run_spec(
    store: DownloadStore,
    spec: DownloadSpec,
    *,
    record_id: int | None = None,
    persist_interval: float = 2.0,
) -> int:
    downloader = Downloader(store, persist_interval=persist_interval)
    printer = _ProgressPrinter()

    # Unix: SIGINT pauses gracefully. Windows has no loop signal handlers;
    # there Ctrl+C raises KeyboardInterrupt, the run task is cancelled, and
    # the engine persists paused state before propagating (see main()).
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, downloader.pause)
    except (NotImplementedError, RuntimeError):
        pass

    print(f"Downloading {spec.url} -> {spec.dest_dir}")
    try:
        result = await downloader.run(
            spec, on_progress=printer, record_id=record_id
        )
    finally:
        printer.finish()

    if result.state is DownloadState.COMPLETED:
        print(f"Done: {result.final_path} ({_human_bytes(result.total_bytes)})")
        return 0
    if result.state is DownloadState.PAUSED:
        print("Paused. Re-run the same command to resume.")
        return 130
    if result.state is DownloadState.CANCELLED:
        print("Cancelled. Partial file kept; re-run to resume.")
        return 130
    print(f"Failed: {result.error}", file=sys.stderr)
    return 1


async def _download(args: argparse.Namespace) -> int:
    dest_dir = Path(args.output_dir) if args.output_dir else _default_dest_dir()
    store = DownloadStore(args.db) if args.db else DownloadStore()
    spec = DownloadSpec(
        url=args.url,
        dest_dir=dest_dir,
        filename=args.name,
        connections=args.connections,
        rate_limit_bps=int(args.rate_limit * 1024) if args.rate_limit else None,
        max_connections_per_host=args.max_per_host,
        auto_tune=not args.no_auto_tune,
        connect_timeout=args.connect_timeout,
        stall_timeout=args.stall_timeout,
    )
    try:
        return await _run_spec(
            store, spec, persist_interval=args.persist_interval
        )
    finally:
        store.close()


async def _resume(args: argparse.Namespace) -> int:
    store = DownloadStore(args.db) if args.db else DownloadStore()
    try:
        store.recover_interrupted()
        record = store.get_download(args.id)
        if record is None:
            print(f"Error: no download with id {args.id}", file=sys.stderr)
            return 1
        if record.state is DownloadState.COMPLETED:
            print(f"#{record.id} already completed: {record.final_path}")
            return 0
        spec = DownloadSpec(
            url=record.url,
            dest_dir=Path(record.dest_dir),
            filename=record.filename,
            connections=args.connections or record.connections,
            rate_limit_bps=(
                int(args.rate_limit * 1024)
                if args.rate_limit
                else record.rate_limit_bps
            ),
            max_connections_per_host=args.max_per_host,
            auto_tune=not args.no_auto_tune,
            connect_timeout=args.connect_timeout,
            stall_timeout=args.stall_timeout,
        )
        return await _run_spec(
            store,
            spec,
            record_id=record.id,
            persist_interval=args.persist_interval,
        )
    finally:
        store.close()


def _set_state(args: argparse.Namespace, state: DownloadState) -> int:
    """pause/cancel a non-running download by updating stored state."""
    store = DownloadStore(args.db) if args.db else DownloadStore()
    try:
        store.recover_interrupted()
        record = store.get_download(args.id)
        if record is None:
            print(f"Error: no download with id {args.id}", file=sys.stderr)
            return 1
        if record.state is DownloadState.COMPLETED:
            print(
                f"Error: #{record.id} is already completed",
                file=sys.stderr,
            )
            return 1
        store.update_download(record.id, state=state)
        print(f"#{record.id} {record.filename}: {state.value}")
        return 0
    finally:
        store.close()


def _default_dest_dir() -> Path:
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else Path.cwd()


def _list(args: argparse.Namespace) -> int:
    store = DownloadStore(args.db) if args.db else DownloadStore()
    try:
        # Startup recovery: a download still marked 'downloading' whose
        # process is gone shows as 'interrupted', not stuck forever.
        store.recover_interrupted()
        records = store.list_downloads()
    finally:
        store.close()
    if not records:
        print("No downloads recorded yet.")
        return 0
    for record in records:
        percent = (
            f"{record.downloaded_bytes * 100.0 / record.total_size:5.1f}%"
            if record.total_size
            else "  ?.?%"
        )
        badge = {Priority.HIGH: "▲ ", Priority.LOW: "▽ "}.get(
            record.priority, ""
        )
        scheduled = (
            f"  [starts {record.scheduled_at:%Y-%m-%d %H:%M}]"
            if record.scheduled_at is not None
            else ""
        )
        print(
            f"#{record.id:<4} {record.state.value:<11} {percent}  "
            f"{_human_bytes(record.downloaded_bytes):>10} / "
            f"{_human_bytes(record.total_size):>10}  "
            f"{badge}{record.filename}{scheduled}  <- {record.url}"
        )
    return 0


async def _scheduler(args: argparse.Namespace) -> int:
    """Run queue + scheduler headless until Ctrl+C (overnight mode)."""
    from .engine.ratelimit import TokenBucket
    from .services.manager import DownloadManager
    from .services.scheduler import PostCompletionWatcher, Scheduler
    from .storage.settings import SettingsStore

    store = DownloadStore(args.db) if args.db else DownloadStore()
    settings = SettingsStore().load()
    limiter = TokenBucket(settings.rate_limit_bps)
    manager = DownloadManager(
        store,
        max_parallel=settings.max_parallel,
        shared_rate_limiter=limiter,
    )
    scheduler = Scheduler(
        manager,
        store,
        rate_limiter=limiter,
        base_rate_limit_bps=lambda: settings.rate_limit_bps,
        base_max_parallel=lambda: settings.max_parallel,
    )
    PostCompletionWatcher(
        manager,
        lambda: (
            settings.on_all_complete,
            settings.on_all_complete_command,
        ),
        notify=lambda: print("All downloads complete."),
    )
    manager.restore()
    await manager.start()
    await scheduler.start()
    schedules = scheduler.list_schedules()
    print(
        f"NovaFetch scheduler running ({len(schedules)} schedule(s), "
        f"{len(manager.list())} download(s) in queue). Ctrl+C to stop."
    )
    try:
        await asyncio.Event().wait()  # until cancelled (Ctrl+C)
    except asyncio.CancelledError:
        pass
    finally:
        await scheduler.stop()
        await manager.shutdown()
        store.close()
    print("Stopped. Queue state saved.")
    return 0


def _add_engine_options(
    parser: argparse.ArgumentParser, *, connections_default: int | None
) -> None:
    parser.add_argument(
        "-c", "--connections", type=int, default=connections_default,
        help="Maximum parallel connections, 1-32 (default 8); "
        "auto-tuning starts lower and scales up only if it helps",
    )
    parser.add_argument(
        "--max-per-host", type=int, metavar="N",
        help="Cap concurrent connections to one host across downloads "
        "(default 16)",
    )
    parser.add_argument(
        "--no-auto-tune", action="store_true",
        help="Use exactly --connections connections from the start",
    )
    parser.add_argument(
        "--connect-timeout", type=float, default=15.0, metavar="SECONDS",
        help="Connection establishment timeout (default 15)",
    )
    parser.add_argument(
        "--stall-timeout", type=float, default=30.0, metavar="SECONDS",
        help="Abort and retry a connection delivering no data for this "
        "long (default 30)",
    )
    parser.add_argument(
        "--rate-limit", type=float, metavar="KBPS",
        help="Bandwidth cap in KiB/s",
    )
    parser.add_argument(
        "--persist-interval", type=float, default=2.0, metavar="SECONDS",
        help="How often download state is flushed to disk; a crash "
        "loses at most this much progress (default 2)",
    )
    parser.add_argument("--db", help="SQLite state database path")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="novafetch", description="NovaFetch download manager CLI"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    download = subparsers.add_parser("download", help="Download a URL")
    download.add_argument("url")
    download.add_argument("-o", "--output-dir", help="Destination directory")
    download.add_argument("-n", "--name", help="Save under this filename")
    _add_engine_options(download, connections_default=8)

    resume = subparsers.add_parser(
        "resume", help="Resume a recorded download by id (see list)"
    )
    resume.add_argument("id", type=int)
    _add_engine_options(resume, connections_default=None)

    for name, help_text in (
        ("pause", "Mark a non-running download paused"),
        ("cancel", "Mark a non-running download cancelled (resumable)"),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("id", type=int)
        sub.add_argument("--db", help="SQLite state database path")

    listing = subparsers.add_parser("list", help="List recorded downloads")
    listing.add_argument("--db", help="SQLite state database path")

    scheduler = subparsers.add_parser(
        "scheduler",
        help="Run the queue + scheduler headless until Ctrl+C",
    )
    scheduler.add_argument("--db", help="SQLite state database path")

    gui = subparsers.add_parser("gui", help="Launch the dashboard UI")
    gui.add_argument(
        "url", nargs="?",
        help="Optional download URL to hand to the (running) GUI",
    )
    gui.add_argument("--db", help="SQLite state database path")

    subparsers.add_parser(
        "native-host",
        help="Browser native-messaging host (launched by the browser; "
        "speaks length-prefixed JSON on stdio)",
    )

    install_host = subparsers.add_parser(
        "install-browser-host",
        help="Register the native-messaging host with Chrome/Edge/"
        "Firefox (portable installs; the Setup installer does this)",
    )
    install_host.add_argument(
        "--browser", choices=["chrome", "edge", "firefox", "all"],
        default="all",
    )
    install_host.add_argument("--extension-id")
    install_host.add_argument(
        "--host-exe",
        help="Bundled novafetch-host executable (auto-detected)",
    )
    install_host.add_argument("--uninstall", action="store_true")
    install_host.add_argument("--dry-run", action="store_true")
    return parser


def _gui(args: argparse.Namespace) -> int:
    # Single instance: a live GUI gets the URL (or a show request)
    # and this process exits, IDM-style.
    from .integration.local_api import forward_to_running_instance

    if forward_to_running_instance(url=args.url):
        return 0
    try:
        from .ui.app import run_gui
    except ImportError:
        print(
            "Error: the GUI needs PySide6. Install it with:\n"
            "    pip install 'novafetch[gui]'",
            file=sys.stderr,
        )
        return 2
    return run_gui(db_path=args.db, initial_url=args.url)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "native-host":
        from .integration.native_host import main as native_host_main

        return native_host_main()
    if args.command == "install-browser-host":
        from .integration import host_install

        browsers = (
            list(host_install.BROWSERS)
            if args.browser == "all"
            else [args.browser]
        )
        if args.uninstall:
            host_install.uninstall(browsers, dry_run=args.dry_run)
            return 0
        host_exe = args.host_exe or host_install.detect_bundled_host()
        if host_exe:
            print(f"Using bundled host executable: {host_exe}")
        host_install.install(
            browsers,
            extension_id=(
                args.extension_id
                or host_install.DEFAULT_CHROME_EXTENSION_ID
            ),
            host_exe=host_exe,
            dry_run=args.dry_run,
        )
        print(
            "Done. Now load the extension folder in your browser "
            "(see extension/README.md)."
        )
        return 0
    if args.command == "gui":
        return _gui(args)
    if args.command == "list":
        return _list(args)
    if args.command == "pause":
        return _set_state(args, DownloadState.PAUSED)
    if args.command == "cancel":
        return _set_state(args, DownloadState.CANCELLED)
    try:
        if args.command == "scheduler":
            return asyncio.run(_scheduler(args))
        if args.command == "resume":
            return asyncio.run(_resume(args))
        return asyncio.run(_download(args))
    except KeyboardInterrupt:
        # Engine already persisted paused state on cancellation.
        print("\nPaused. Re-run the same command to resume.")
        return 130
    except (ValueError, NotImplementedError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
