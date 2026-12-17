"""Command-line entry point for DCSieve."""

import argparse
import sys

from . import __version__


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="dcsieve",
        description="Rank and filter discovered denial constraints.")
    parser.add_argument("--version", action="version", version=f"DCSieve {__version__}")
    parser.add_argument("command", choices=("rank", "filter", "run"), nargs="?",
                        help="rank: score DCs; filter: filter ranked CSV; run: both")
    parser.add_argument("args", nargs=argparse.REMAINDER, metavar="...")
    options = parser.parse_args(argv)
    if options.command is None:
        parser.print_help()
        return 0
    from . import rank_only, filter_only, full_pipeline
    command = {"rank": rank_only.main, "filter": filter_only.main,
               "run": full_pipeline.main}[options.command]
    try:
        return command(options.args, prog=f"dcsieve {options.command}")
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
