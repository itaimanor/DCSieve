"""Compatibility entry point for dcsieve filter."""

import sys
from dcsieve.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["filter", *sys.argv[1:]]))
