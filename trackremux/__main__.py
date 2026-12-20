import argparse
import os
import sys
from importlib.metadata import metadata
from typing import Optional, Sequence

from .cli import CLI_EPILOG, CLI_SUBCOMMANDS, build_cli_parser, run_cleanup, run_cli
from .tui.app import start_tui


def get_metadata():
    """Get package metadata from pyproject.toml via importlib.metadata."""
    try:
        return metadata("trackremux")
    except Exception:
        return None


def get_version_info() -> str:
    """Format version info for --version flag."""
    meta = get_metadata()
    if meta:
        return f"{meta['Name']} v{meta['Version']}\n{meta['Summary']}"
    return "trackremux (version unknown)"


def is_interactive_terminal() -> bool:
    """Return True when both stdin and stdout are attached to a TTY."""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def do_cleanup(root: str, *, dry_run: bool = False, assume_yes: bool = False) -> int:
    """Remove .trackremux_trash/empty .trackremux_staging dirs (confirmation-gated)."""
    return run_cleanup(root, as_json=False, dry_run=dry_run, assume_yes=assume_yes)


def main(argv: Optional[Sequence[str]] = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    meta = get_metadata()
    prog = meta["Name"] if meta else "trackremux"

    if raw_argv and raw_argv[0] in CLI_SUBCOMMANDS:
        raise SystemExit(run_cli(raw_argv, prog=prog))

    # Allow --verbose / --debug before a CLI subcommand (keep -v as --version at root).
    lead_verbose = False
    lead_debug = False
    idx = 0
    while idx < len(raw_argv) and raw_argv[idx] in ("--verbose", "--debug"):
        if raw_argv[idx] == "--verbose":
            lead_verbose = True
        else:
            lead_debug = True
        idx += 1
    if idx > 0 and idx < len(raw_argv) and raw_argv[idx] in CLI_SUBCOMMANDS:
        raise SystemExit(
            run_cli(raw_argv[idx:], prog=prog, verbose=lead_verbose, debug=lead_debug)
        )

    parser = argparse.ArgumentParser(
        prog=prog,
        description=meta["Summary"] if meta else "TrackRemux TUI",
        epilog=CLI_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("path", nargs="?", default=".", help="Path to a file or directory")
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=get_version_info(),
        help="Show version and exit (after a subcommand, -v enables verbose logs)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable live progress logs to stderr when placed before a CLI subcommand",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug timings/tracebacks to stderr when placed before a CLI subcommand",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Find and delete leftover .trackremux_trash and .trackremux_staging directories under PATH",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --cleanup: list directories that would be removed, delete nothing",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="With --cleanup: delete without confirmation",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Show non-interactive CLI subcommand help without launching the TUI",
    )
    args = parser.parse_args(raw_argv)

    if args.cli:
        build_cli_parser(prog=prog).print_help()
        return

    if args.cleanup:
        cleanup_path = os.path.abspath(args.path)
        if not os.path.isdir(cleanup_path):
            print(f"Error: '{cleanup_path}' is not a directory.")
            sys.exit(1)
        sys.exit(do_cleanup(cleanup_path, dry_run=args.dry_run, assume_yes=args.yes))

    if not is_interactive_terminal():
        print(
            "Warning: non-interactive terminal detected (the curses TUI requires a TTY).\n"
            "Switch to a CLI subcommand instead (e.g. 'trackremux scan <path> --json', "
            "'trackremux inspect <file> --json', or 'trackremux skill').",
            file=sys.stderr,
        )
        build_cli_parser(prog=prog).print_help()
        sys.exit(2)

    path = os.path.abspath(args.path)

    if os.path.isdir(path):
        start_tui(path)
    elif os.path.isfile(path):
        start_tui(path, single_file=True)
    else:
        print(f"Error: Path '{path}' not found.")
        sys.exit(1)


if __name__ == "__main__":
    main()
