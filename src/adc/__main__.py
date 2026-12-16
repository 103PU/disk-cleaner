"""Entry point. ``python -m adc``, and what the frozen launcher calls.

Logging is configured on the first line of :func:`main`, before argument parsing
and before anything imports the shell. That ordering is the point of this module:
a crash during startup -- a missing WebView2 runtime, an unwritable profile
directory, a broken ``sys.path`` in the frozen bundle -- happens in exactly the
window where there is no UI to show it in, so the log has to already exist.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from collections.abc import Sequence

from adc import __version__
from adc.engine import audit


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="disk-cleanup",
        description="Disk CleanUp -- reclaim disk space on Windows.",
    )
    parser.add_argument("--version", action="version", version=f"Disk CleanUp {__version__}")

    parser.add_argument(
        "--self-check",
        action="store_true",
        help="report renderer, WebView2 runtime, elevation and instance state, then exit",
    )
    parser.add_argument(
        "--relaunched",
        action="store_true",
        help=(
            "set by the elevation handoff: wait briefly for the previous instance's "
            "single-instance mutex instead of treating it as an app already running"
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="open WebView2 devtools",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="run automated cleanup in headless mode without UI (SPEC 6.5)",
    )
    parser.add_argument(
        "--preset",
        default="safe",
        help="preset to clean in headless mode (defaults to 'safe', only safe allowed)",
    )
    parser.add_argument(
        "--threshold-pct",
        type=int,
        default=None,
        help="skip cleanup if all fixed volumes have free space above this percentage",
    )
    parser.add_argument(
        "--targets",
        default=None,
        help="comma-separated list of target ids to clean (must all be SAFE tier)",
    )
    parser.add_argument(
        "--guard-once",
        action="store_true",
        help="evaluate low-disk guard thresholds once and run SAFE emergency clean if critical",
    )
    parser.add_argument(
        "--guard-dry-run",
        action="store_true",
        help="simulate anti-0MB disk guard emergency reclaim without deleting files",
    )
    parser.add_argument(
        "--guard-daemon",
        action="store_true",
        help="run persistent low-overhead anti-0MB disk guard background loop",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="override ADC_DATA_DIR for portable config, cache, logs, and guard state",
    )
    return parser


def _apply_data_dir_arg(argv: Sequence[str] | None) -> None:
    """Apply ``--data-dir`` before audit.setup() so logs and state stay on the requested root."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    for idx, arg in enumerate(raw_args):
        if arg == "--data-dir" and idx + 1 < len(raw_args):
            val = raw_args[idx + 1].strip()
            if val:
                os.environ["ADC_DATA_DIR"] = os.path.abspath(val)
            return
        if arg.startswith("--data-dir="):
            val = arg.split("=", 1)[1].strip()
            if val:
                os.environ["ADC_DATA_DIR"] = os.path.abspath(val)
            return


def _attach_console_if_needed() -> None:
    if sys.platform != "win32":
        return
    import ctypes

    with contextlib.suppress(OSError, AttributeError):
        if ctypes.windll.kernel32.AttachConsole(-1):
            try:
                if sys.stdout is None or getattr(sys.stdout, "closed", False):
                    sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")  # noqa: SIM115
                if sys.stderr is None or getattr(sys.stderr, "closed", False):
                    sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")  # noqa: SIM115
            except OSError:
                pass


def main(argv: Sequence[str] | None = None) -> int:
    _attach_console_if_needed()
    _apply_data_dir_arg(argv)
    log_path = audit.setup()
    audit.install_excepthooks()
    args = _parser().parse_args(argv)
    log = audit.get(__name__)
    log.info(
        "adc %s starting: self_check=%s relaunched=%s headless=%s "
        "guard_once=%s guard_dry_run=%s guard_daemon=%s",
        __version__,
        args.self_check,
        args.relaunched,
        args.headless,
        args.guard_once,
        args.guard_dry_run,
        args.guard_daemon,
    )

    if args.guard_daemon:
        from adc.engine import automation

        try:
            return automation.run_guard_daemon_cli()
        except Exception:
            log.exception("disk guard daemon failed")
            return 1

    if args.guard_once or args.guard_dry_run:
        from adc.engine import automation
        try:
            return automation.run_guard_cli(dry_run=bool(args.guard_dry_run))
        except Exception:
            log.exception("disk guard cli run failed")
            return 1

    if args.headless:
        from adc.engine import schedule
        target_ids = (
            [t.strip() for t in args.targets.split(",") if t.strip()]
            if args.targets
            else None
        )
        try:
            return schedule.run_headless(
                preset=args.preset,
                threshold_pct=args.threshold_pct,
                target_ids=target_ids,
            )
        except Exception:
            log.exception("headless run failed")
            return 1

    # Imported here, not at module scope: --version and --self-check must not
    # depend on pythonnet loading, and a frozen build should fail with a readable
    # message rather than an import traceback before argv is even parsed.
    from adc.shell import window

    if args.self_check:
        for key, value in window.self_check().items():
            print(f"{key}={value}")
        print(f"log={log_path}")
        return 0

    try:
        return window.run(relaunched=args.relaunched, debug=args.debug)
    except Exception:
        log.exception("startup failed")
        raise


if __name__ == "__main__":
    sys.exit(main())
