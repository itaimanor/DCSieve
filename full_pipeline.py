"""Compatibility entry point for dcsieve run."""

import sys
from dcsieve.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["run", *sys.argv[1:]]))
